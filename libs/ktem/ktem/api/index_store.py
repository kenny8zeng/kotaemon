"""Read-only view of the stores behind a Grove knowledge base.

The API never writes: a knowledge base is a ``ktem__index`` row plus the legs
its index type owns, and the descriptor is a *projection* of those, not a second
source of truth. So everything here opens the SQLite database read-only and
measures the legs live rather than trusting anything cached in the config.

What lives where (verified against the running deployment, see
知识库即服务-契约设计与验证.md §2):

    name / config / index type            ``ktem__index`` row
    vectors                               Semantica faiss store dir per
                                          collection, or a Qdrant collection
    graph nodes                           FalkorDB graph named after the
                                          collection, label ``GroveChunk``
    ontology                              ``config["obie_ontology"]`` (JSON text)

``INDEX_TABLE_PATH`` is resolved from ``flowsettings`` so the service reads the
same database the app writes; ``GROVE_INDEX_DB`` overrides it for a deployment
that keeps its data elsewhere.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .config import GroveApiSettings
from .errors import GroveError

__all__ = [
    "SEMANTICA_INDEX_TYPE",
    "GRAPH_NODE_LABEL",
    "GRAPH_SCHEMA_VERSION",
    "IndexRow",
    "index_db_path",
    "load_index_row",
    "list_index_rows",
    "write_index_config",
    "stored_ontology",
    "VectorLegFacts",
    "faiss_store_facts",
    "qdrant_collection_facts",
    "graph_facts",
    "semantica_collection_name",
]

#: The index type whose collection naming and legs this module understands.
SEMANTICA_INDEX_TYPE = "ktem.index.file.semantica.SemanticaFileIndex"

#: Chunk nodes of the graph leg (mirrors ``pipelines.SEMANTICA_GRAPH_LABEL``).
GRAPH_NODE_LABEL = "GroveChunk"

#: Shape version of the graph's ``GroveChunk`` label, published to callers so a
#: change to the node/relationship shape is visible as a descriptor change.
GRAPH_SCHEMA_VERSION = "grove-chunk-1"

#: Operator-supplied config keys this API reads. They belong to the index row
#: because the API has no write path of its own; the indexing tool and the
#: operator set them (see README.grove.md, "API 服务").
CONFIG_REBUILDING = "grove_rebuilding"
CONFIG_REBUILDING_REASON = "grove_rebuilding_reason"
CONFIG_REBUILDING_RETRY_AFTER = "grove_rebuilding_retry_after"
CONFIG_CREATED_AT = "grove_created_at"
CONFIG_UPDATED_AT = "grove_updated_at"
CONFIG_KB_VERSION = "grove_kb_version"
CONFIG_EMBEDDING = "grove_embedding"
CONFIG_ONTOLOGY_UPDATED_AT = "obie_ontology_updated_at"
CONFIG_ONTOLOGY = "obie_ontology"
CONFIG_BUSINESS_SCENARIO = "obie_business_scenario"
CONFIG_DESCRIPTION = "grove_description"


def index_db_path() -> Path:
    """The app database holding ``ktem__index``."""
    override = os.environ.get("GROVE_INDEX_DB", "").strip()
    if override:
        return Path(override)
    try:
        from theflow.settings import settings as flowsettings
    except Exception:  # noqa: BLE001 - outside the app there is no settings module
        flowsettings = None
    database = getattr(flowsettings, "KH_DATABASE", "") or ""
    if database.startswith("sqlite:///"):
        return Path(database[len("sqlite:///") :])
    user_data_dir = getattr(flowsettings, "KH_USER_DATA_DIR", None)
    if user_data_dir:
        return Path(user_data_dir) / "sql.db"
    return Path("ktem_app_data") / "user_data" / "sql.db"


@dataclass(frozen=True)
class IndexRow:
    """One ``ktem__index`` row plus its parsed config."""

    kb_id: str
    name: str
    index_type: str
    config: dict[str, Any]

    @property
    def is_semantica(self) -> bool:
        return self.index_type == SEMANTICA_INDEX_TYPE


def _connect() -> sqlite3.Connection:
    path = index_db_path()
    if not path.is_file():
        raise GroveError(
            "internal",
            f"index database not found at {path}",
        )
    # Read-only URI: a reporting service must not be able to lock or mutate the
    # app database, and a missing table is a 500 rather than a crash.
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _row_from_tuple(row: tuple) -> IndexRow:
    raw_config = row[3]
    if isinstance(raw_config, (bytes, bytearray)):
        raw_config = raw_config.decode("utf-8", errors="replace")
    try:
        config = json.loads(raw_config or "{}")
    except (TypeError, ValueError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    return IndexRow(
        kb_id=str(row[0]), name=row[1] or "", index_type=row[2] or "", config=config
    )


def list_index_rows() -> list[IndexRow]:
    """Every knowledge base in the deployment, ordered by id."""
    connection = _connect()
    try:
        rows = connection.execute(
            "SELECT id, name, index_type, config FROM ktem__index ORDER BY id"
        ).fetchall()
    except sqlite3.Error as exc:
        raise GroveError("internal", f"cannot read ktem__index: {exc}") from exc
    finally:
        connection.close()
    return [_row_from_tuple(row) for row in rows]


def load_index_row(kb_id: str) -> Optional[IndexRow]:
    """One knowledge base, or ``None`` when it does not exist."""
    connection = _connect()
    try:
        row = connection.execute(
            "SELECT id, name, index_type, config FROM ktem__index WHERE id = ?",
            (_as_index_id(kb_id),),
        ).fetchone()
    except sqlite3.Error as exc:
        raise GroveError("internal", f"cannot read ktem__index: {exc}") from exc
    finally:
        connection.close()
    return _row_from_tuple(row) if row else None


def write_index_config(kb_id: str, config: dict[str, Any]) -> None:
    """Merge ``config`` into one index row's config, atomically.

    The API has no data of its own, so the two facts it must persist (the
    knowledge-base version counter and the digest it was issued for) live on the
    index row. The write is a read-merge-write inside ``BEGIN IMMEDIATE`` so it
    cannot interleave with the app's own config writes and cannot drop keys the
    app owns. Only the ``grove_*`` keys are ever passed in by callers.

    Raises :class:`GroveError` when the database cannot be written (a read-only
    replica is a supported deployment; the caller degrades and logs).
    """
    path = index_db_path()
    if not path.is_file():
        raise GroveError("internal", f"index database not found at {path}")
    connection = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            row = connection.execute(
                "SELECT id, config FROM ktem__index WHERE id = ?",
                (_as_index_id(kb_id),),
            ).fetchone()
            if row is None:
                connection.execute("ROLLBACK")
                raise GroveError("not_found", f"knowledge base {kb_id} not found")
            current = row[1]
            if isinstance(current, (bytes, bytearray)):
                current = current.decode("utf-8", errors="replace")
            try:
                merged = json.loads(current or "{}")
            except ValueError:
                merged = {}
            if not isinstance(merged, dict):
                merged = {}
            merged.update(config)
            connection.execute(
                "UPDATE ktem__index SET config = ? WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False), row[0]),
            )
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    except GroveError:
        raise
    except sqlite3.Error as exc:
        raise GroveError(
            "internal", f"cannot write the knowledge-base version: {exc}"
        ) from exc
    finally:
        connection.close()


def _as_index_id(kb_id: str) -> Any:
    """kb_id as stored: integer ids are the norm, so compare numerically if able."""
    try:
        return int(kb_id)
    except (TypeError, ValueError):
        return kb_id


def semantica_collection_name(kb_id: str) -> str:
    """Physical collection name of a Semantica knowledge base.

    ``index.py`` fixes it to ``kh_index_{id}``. Callers must still read
    ``vectors.collection`` from the descriptor instead of deriving it: the
    standard File Collection type uses ``index_{id}`` and Grove does not
    promise the convention survives.
    """
    return f"kh_index_{kb_id}"


def stored_ontology(config: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The ontology document in ``config["obie_ontology"]``, or ``None``."""
    raw = config.get(CONFIG_ONTOLOGY)
    if not raw:
        return None
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return raw if isinstance(raw, dict) else None


# --- vector leg -----------------------------------------------------------


def graph_name_for(collection: str) -> str:
    """The FalkorDB graph backing a vector collection.

    The Semantica index type stores the graph as ``kh_index_{id}`` and the
    collection as ``kh_index_{id}`` plus an embedding suffix
    (``--api-<model>`` for the API provider, ``--local-<model>`` otherwise), so
    the graph name is the collection up to the first ``--``. A collection without
    a suffix is its own graph name.
    """
    return collection.split("--", 1)[0]


@dataclass(frozen=True)
class VectorLegFacts:
    """What the descriptor's ``vectors`` block reports."""

    backend: str
    endpoint: Optional[str]
    collection: str
    dimension: int
    distance: str
    point_count: int
    #: The FalkorDB graph holding this knowledge base's chunk nodes. Separate
    #: from ``collection`` on purpose: the collection carries an embedding
    #: suffix while the graph is always ``kh_index_{id}``. Deriving the graph
    #: name from the collection is how every knowledge base ended up reporting
    #: an empty graph leg.
    graph_name: str = ""


def faiss_store_facts(store_dir: Path) -> Optional[VectorLegFacts]:
    """Facts from the Semantica faiss store on disk, or ``None`` when absent.

    Read from the store's own sidecars -- ``store_data.json`` for the configured
    dimension and ``index.bin.meta.json`` for the stored ids -- rather than by
    loading faiss, which would pull the embedding model into the service just to
    count vectors. ``point_count`` is the number of stored ids, which is the same
    number ``VectorStore.count()`` reports.
    """
    if not store_dir.is_dir():
        return None
    data_path = store_dir / "store_data.json"
    meta_path = store_dir / "index.bin.meta.json"
    if not data_path.is_file():
        return None
    try:
        data = json.loads(data_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    dimension = data.get("dimension")
    if not isinstance(dimension, int) or dimension <= 0:
        return None
    point_count = 0
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            point_count = len(meta.get("vector_ids") or [])
        except (OSError, ValueError):
            point_count = 0
    # The faiss leg has no network coordinates: it is a local file inside the
    # Grove process, so a caller cannot reach it directly. That is why
    # `endpoint` is null and `granted_legs` must not claim `vector`.
    return VectorLegFacts(
        backend="faiss",
        endpoint=None,
        collection=store_dir.name,
        dimension=dimension,
        distance="cosine",
        point_count=point_count,
        graph_name=graph_name_for(store_dir.name),
    )


def qdrant_collection_facts(
    settings: GroveApiSettings, collection: str
) -> Optional[VectorLegFacts]:
    """Facts from a Qdrant collection, or ``None`` when Qdrant does not have it.

    Uses plain HTTP rather than the client library so the service does not need
    qdrant-client on its import path. Raises :class:`GroveError` when Qdrant is
    configured but unreachable: "the store is down" is not the same fact as
    "this collection does not exist".
    """
    import requests

    if not settings.qdrant_url:
        return None
    headers = {"api-key": settings.qdrant_api_key} if settings.qdrant_api_key else {}
    url = f"{settings.qdrant_url.rstrip('/')}/collections/{collection}"
    try:
        response = requests.get(url, timeout=10, headers=headers)
    except requests.RequestException as exc:
        raise GroveError(
            "upstream_unavailable",
            f"Qdrant unreachable at {settings.qdrant_url}: {exc}",
            retry_after_seconds=30,
        ) from exc
    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        raise GroveError(
            "upstream_unavailable",
            f"Qdrant answered HTTP {response.status_code} for {collection!r}",
            retry_after_seconds=30,
        )
    try:
        payload = response.json()["result"]
        vectors = payload["config"]["params"]["vectors"]
        return VectorLegFacts(
            backend="qdrant",
            endpoint=settings.qdrant_url,
            collection=collection,
            dimension=int(vectors["size"]),
            distance=str(vectors["distance"]).lower(),
            point_count=int(payload.get("points_count") or 0),
            graph_name=graph_name_for(collection),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise GroveError(
            "upstream_unavailable",
            f"Qdrant returned an unusable collection description: {exc}",
            retry_after_seconds=30,
        ) from exc


# --- graph leg ------------------------------------------------------------


def graph_facts(settings: GroveApiSettings, graph_name: str) -> int:
    """Number of ``GroveChunk`` nodes in ``graph_name``.

    Raises :class:`GroveError` (``upstream_unavailable``) when FalkorDB cannot be
    reached; a graph that simply does not hold this collection yet counts as 0
    nodes, which is a fact about the data, not about the connection.
    """
    try:
        from ktem.index.file.semantica.syspath import ensure_semantica_importable
    except Exception:  # noqa: BLE001 - the hook is optional outside the app
        ensure_semantica_importable = None
    if ensure_semantica_importable is not None:
        ensure_semantica_importable()
    # The driver lives in the Semantica sidecar venv (see syspath.py), so it is
    # resolved at runtime rather than bound at import time.
    import importlib

    falkordb_module = None
    try:
        falkordb_module = importlib.import_module("falkordb")
    except ImportError:
        falkordb_module = None
    if falkordb_module is None:
        raise GroveError(
            "internal",
            "falkordb is not importable; the graph leg cannot be measured",
        )
    FalkorDB = falkordb_module.FalkorDB

    if not settings.graph_host:
        raise GroveError("internal", "KH_SEMANTICA_GRAPH_HOST is empty")
    try:
        database = FalkorDB(
            host=settings.graph_host,
            port=settings.graph_port,
            password=settings.graph_password or None,
        )
        graphs = set(database.list_graphs())
        if graph_name not in graphs:
            return 0
        graph = database.select_graph(graph_name)
        rows = graph.query(
            f"MATCH (n:{GRAPH_NODE_LABEL}) WHERE n.collection=$c RETURN count(n)",
            {"c": graph_name},
        ).result_set
        return int(rows[0][0]) if rows else 0
    except Exception as exc:  # noqa: BLE001 - any driver failure is a down leg
        raise GroveError(
            "upstream_unavailable",
            f"FalkorDB unreachable at {settings.graph_host}:{settings.graph_port}: "
            f"{type(exc).__name__}: {exc}",
            retry_after_seconds=30,
        ) from exc
