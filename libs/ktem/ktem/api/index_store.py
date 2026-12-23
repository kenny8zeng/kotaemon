"""View of the stores behind a Grove knowledge base, plus the API's own tables.

The API never writes a knowledge base: a knowledge base is a ``ktem__index`` row
plus the legs its index type owns, and the descriptor is a *projection* of
those, not a second source of truth. So everything about a knowledge base opens
the SQLite database read-only and measures the legs live rather than trusting
anything cached in the config. The one table the API owns is
``grove__api_tokens`` (managed bearer tokens), whose write path opens the same
database read-write inside ``BEGIN IMMEDIATE``.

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

import contextlib
import hashlib
import json
import logging
import os
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from . import ontology as ontology_serializer
from .config import GroveApiSettings
from .errors import GroveError

logger = logging.getLogger(__name__)

__all__ = [
    "SEMANTICA_INDEX_TYPE",
    "GRAPH_NODE_LABEL",
    "GRAPH_SCHEMA_VERSION",
    "GRAPH_SCHEMA_VERSION_WITH_ENTITIES",
    "IndexRow",
    "TokenRecord",
    "FileRecord",
    "index_db_path",
    "load_index_row",
    "list_index_rows",
    "write_index_config",
    "create_index_row",
    "update_index_metadata",
    "mark_kb_deleting",
    "finish_provisioning",
    "delete_index_row",
    "doc_count",
    "OntologyVersionRecord",
    "stored_ontology",
    "stored_ontology_versions",
    "legacy_ontology_version",
    "resolved_ontology_versions",
    "current_ontology_version",
    "append_ontology_version",
    "hash_token",
    "create_token_record",
    "list_token_records",
    "find_token_by_hash",
    "delete_token_record",
    "create_file_record",
    "list_file_records",
    "get_file_record",
    "delete_file_record",
    "purge_file_source_rows",
    "ensure_files_backfilled",
    "backfill_all_files",
    "recompute_ready_chunk_counts",
    "claim_pending_file",
    "finish_file_indexing",
    "fail_file_indexing",
    "list_pending_files",
    "recover_interrupted_files",
    "chunk_count_for_file",
    "now_iso",
    "VectorLegFacts",
    "faiss_store_facts",
    "qdrant_collection_facts",
    "graph_facts",
    "semantica_collection_name",
]

#: The index type whose collection naming and legs this module understands.
SEMANTICA_INDEX_TYPE = "ktem.index.file.semantica.SemanticaFileIndex"
#: The plain file collection index type (vectors only, no graph or ontology).
COLLECTION_INDEX_TYPE = "ktem.index.file.FileIndex"

#: Chunk nodes of the graph leg (mirrors ``pipelines.SEMANTICA_GRAPH_LABEL``).
GRAPH_NODE_LABEL = "GroveChunk"

#: Shape version of the graph's ``GroveChunk`` label, published to callers so a
#: change to the node/relationship shape is visible as a descriptor change.
GRAPH_SCHEMA_VERSION = "grove-chunk-1"

#: Shape version reported when the kb can hold OBIE entities/relations in
#: addition to the chunk mirror (``graph_retrieval_enabled`` or the legacy
#: ``obie_enabled`` alias, plus an ontology configured):
#: additive ``GroveEntity`` nodes, ``MENTION`` edges and ontology predicate
#: edges. Chunk-node-only graphs keep ``GRAPH_SCHEMA_VERSION``.
GRAPH_SCHEMA_VERSION_WITH_ENTITIES = "grove-graph-2"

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
#: Per-kb graph retrieval switch (admin setting); extraction also needs an
#: ontology. ``graph_retrieval_enabled`` wins; the legacy key is still read as
#: a backward-compatible alias via ``ktem.graph_retrieval``.
CONFIG_OBIE_ENABLED = "obie_enabled"
#: Ontology history added in v2: a JSON array of version records (oldest
#: first) plus the id of the version currently in force. ``obie_ontology``
#: keeps mirroring the current version so the console and extraction keep
#: working unchanged.
CONFIG_ONTOLOGY_VERSIONS = "grove_ontology_versions"
CONFIG_ONTOLOGY_CURRENT_VERSION_ID = "grove_ontology_current_version_id"
CONFIG_BUSINESS_SCENARIO = "obie_business_scenario"
CONFIG_DESCRIPTION = "grove_description"

#: Lifecycle markers written by the API's KB CRUD endpoints. ``grove_deleting``
#: wins over ``grove_provisioning``: a knowledge base accepted for teardown is
#: torn down by the worker even if provisioning never finished.
CONFIG_PROVISIONING = "grove_provisioning"
CONFIG_PROVISIONING_REASON = "grove_provisioning_reason"
CONFIG_PROVISIONING_RETRY_AFTER = "grove_provisioning_retry_after"
CONFIG_DELETING = "grove_deleting"
CONFIG_DELETING_SINCE = "grove_deleting_since"
#: The contract's ``index_type`` flavour (``semantica`` / ``collection``);
#: kept separate from the full dotted class path stored in ``ktem__index``.
CONFIG_INDEX_TYPE = "grove_index_type"

#: Managed bearer tokens live in the index database next to ``ktem__index`` so a
#: deployment has one file to back up and one lock to reason about. The
#: plaintext is never stored: only its SHA-256 hex digest is.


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


def _conflict_name_taken() -> GroveError:
    return GroveError(
        "conflict",
        "a knowledge base with this name already exists",
        details={"field": "name", "reason": "name_taken"},
    )


@contextlib.contextmanager
def _write_transaction():
    """One ``BEGIN IMMEDIATE`` transaction on the index database.

    All API-side row writes (create, metadata update, lifecycle flags, row
    removal) go through this so they cannot interleave with each other or with
    the app's own config writes, and so a failure leaves no partial row.
    """
    path = index_db_path()
    if not path.is_file():
        raise GroveError(
            "upstream_unavailable", f"index database unavailable at {path}"
        )
    connection = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                connection.execute("ROLLBACK")
            raise
    except GroveError:
        raise
    except sqlite3.Error as exc:
        raise GroveError(
            "upstream_unavailable", f"cannot write the index database: {exc}"
        ) from exc
    finally:
        connection.close()


def _parse_config(raw: Any) -> dict[str, Any]:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        parsed = {}
    return parsed if isinstance(parsed, dict) else {}


def create_index_row(*, name: str, index_type: str, config: dict[str, Any]) -> IndexRow:
    """Insert one ``ktem__index`` row; a taken name is the contract's 409."""
    with _write_transaction() as connection:
        try:
            existing = connection.execute(
                "SELECT id FROM ktem__index WHERE name = ?", (name,)
            ).fetchone()
        except sqlite3.Error as exc:
            raise GroveError(
                "upstream_unavailable", f"cannot read ktem__index: {exc}"
            ) from exc
        if existing is not None:
            raise _conflict_name_taken()
        try:
            cursor = connection.execute(
                "INSERT INTO ktem__index (name, index_type, config) "
                "VALUES (?, ?, ?)",
                (name, index_type, json.dumps(config, ensure_ascii=False)),
            )
        except sqlite3.IntegrityError as exc:
            raise _conflict_name_taken() from exc
        except sqlite3.Error as exc:
            raise GroveError(
                "upstream_unavailable", f"cannot insert ktem__index: {exc}"
            ) from exc
        kb_id = str(cursor.lastrowid)
    return IndexRow(kb_id=kb_id, name=name, index_type=index_type, config=config)


def update_index_metadata(
    kb_id: str,
    *,
    name: str | None = None,
    description_set: bool = False,
    description: str | None = None,
    updated_at: str,
) -> IndexRow:
    """Apply a ``PATCH`` to one row's name and/or description.

    Only the fields the caller set are touched; the rest of the config (version
    counters, ontology, lifecycle flags) is preserved. Renaming to a name held
    by any other row -- including a row still ``deleting`` -- is the contract's
    ``409 conflict``.
    """
    with _write_transaction() as connection:
        row = connection.execute(
            "SELECT id, name, index_type, config FROM ktem__index WHERE id = ?",
            (_as_index_id(kb_id),),
        ).fetchone()
        if row is None:
            raise GroveError("not_found", "knowledge base not found")
        config = _parse_config(row[3])
        if bool(config.get(CONFIG_DELETING)):
            raise GroveError("not_found", "knowledge base not found")
        current_name = row[1] or ""
        new_name = current_name if name is None else name
        if new_name != current_name:
            clash = connection.execute(
                "SELECT id FROM ktem__index WHERE name = ? AND id != ?",
                (new_name, row[0]),
            ).fetchone()
            if clash is not None:
                raise _conflict_name_taken()
        if description_set:
            config[CONFIG_DESCRIPTION] = description
        config[CONFIG_UPDATED_AT] = updated_at
        try:
            connection.execute(
                "UPDATE ktem__index SET name = ?, config = ? WHERE id = ?",
                (
                    new_name,
                    json.dumps(config, ensure_ascii=False),
                    row[0],
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _conflict_name_taken() from exc
        except sqlite3.Error as exc:
            raise GroveError(
                "upstream_unavailable", f"cannot update ktem__index: {exc}"
            ) from exc
        index_type = row[2] or ""
    return IndexRow(
        kb_id=str(row[0]),
        name=new_name,
        index_type=index_type,
        config=config,
    )


def mark_kb_deleting(kb_id: str, since: str) -> None:
    """Flag a row for teardown; idempotent when already flagged."""
    with _write_transaction() as connection:
        row = connection.execute(
            "SELECT id, config FROM ktem__index WHERE id = ?",
            (_as_index_id(kb_id),),
        ).fetchone()
        if row is None:
            raise GroveError("not_found", "knowledge base not found")
        config = _parse_config(row[1])
        if bool(config.get(CONFIG_DELETING)):
            return
        config[CONFIG_DELETING] = True
        config[CONFIG_DELETING_SINCE] = since
        # A teardown cancels a still-running provisioning: the worker treats
        # deleting as the higher-priority task and removes the row entirely.
        for key in (
            CONFIG_PROVISIONING,
            CONFIG_PROVISIONING_REASON,
            CONFIG_PROVISIONING_RETRY_AFTER,
        ):
            config.pop(key, None)
        config[CONFIG_UPDATED_AT] = since
        try:
            connection.execute(
                "UPDATE ktem__index SET config = ? WHERE id = ?",
                (json.dumps(config, ensure_ascii=False), row[0]),
            )
        except sqlite3.Error as exc:
            raise GroveError(
                "upstream_unavailable", f"cannot mark kb deleting: {exc}"
            ) from exc


def finish_provisioning(kb_id: str) -> bool:
    """Clear the provisioning markers once the worker finished allocation."""
    with _write_transaction() as connection:
        row = connection.execute(
            "SELECT id, config FROM ktem__index WHERE id = ?",
            (_as_index_id(kb_id),),
        ).fetchone()
        if row is None:
            return False
        config = _parse_config(row[1])
        changed = False
        for key in (
            CONFIG_PROVISIONING,
            CONFIG_PROVISIONING_REASON,
            CONFIG_PROVISIONING_RETRY_AFTER,
        ):
            if key in config:
                config.pop(key, None)
                changed = True
        if changed:
            try:
                connection.execute(
                    "UPDATE ktem__index SET config = ? WHERE id = ?",
                    (json.dumps(config, ensure_ascii=False), row[0]),
                )
            except sqlite3.Error as exc:
                raise GroveError(
                    "upstream_unavailable",
                    f"cannot finish provisioning: {exc}",
                ) from exc
    return True


def delete_index_row(kb_id: str) -> bool:
    """Remove the ``ktem__index`` row; ``False`` when it was already gone."""
    with _write_transaction() as connection:
        try:
            cursor = connection.execute(
                "DELETE FROM ktem__index WHERE id = ?", (_as_index_id(kb_id),)
            )
        except sqlite3.Error as exc:
            raise GroveError(
                "upstream_unavailable", f"cannot delete ktem__index row: {exc}"
            ) from exc
        return cursor.rowcount > 0


def doc_count(kb_id: str) -> int:
    """Number of documents attached to a knowledge base.

    The authoritative count is ``grove__files`` (all statuses included). Rows
    for documents indexed before the file table existed -- the seeded demo
    corpus, or anything the UI indexed -- are backfilled from the kb's
    ``index__{kb_id}__source`` table on first read, once and without
    duplicates. If the database is read-only and the table cannot be created,
    the source table remains a truthful fallback so the descriptor never lies
    about how many documents the kb holds.
    """
    if not kb_id.isalnum():
        return 0
    path = index_db_path()
    if not path.is_file():
        return 0
    try:
        ensure_files_backfilled(kb_id)
    except GroveError as exc:
        logger.warning("cannot backfill grove__files for kb %s: %s", kb_id, exc)
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        try:
            row = connection.execute(
                "SELECT COUNT(*) FROM grove__files WHERE kb_id = ?", (kb_id,)
            ).fetchone()
            return int(row[0] or 0) if row else 0
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                logger.warning("cannot count grove__files for kb %s: %s", kb_id, exc)
        except sqlite3.Error as exc:
            logger.warning("cannot count grove__files for kb %s: %s", kb_id, exc)
    finally:
        connection.close()
    return _source_doc_count(path, kb_id)


def _source_doc_count(path: Path, kb_id: str) -> int:
    """Legacy count from the kb's source table (read-only fallback only)."""
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        try:
            row = connection.execute(
                f"SELECT COUNT(*) FROM index__{kb_id}__source"  # noqa: S608
            ).fetchone()
        except sqlite3.Error:
            return 0
    finally:
        connection.close()
    return int(row[0]) if row else 0


# --- files ----------------------------------------------------------------

#: API-side file metadata and status machine (design §8.2). The original bytes
#: and chunks live in the existing source/index/docstore/vector/graph legs;
#: this table is the API's own view so the file endpoints never depend on UI
#: in-memory objects.
def _create_files_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS grove__files ("
        "file_id TEXT PRIMARY KEY, "
        "kb_id TEXT NOT NULL, "
        "file_name TEXT NOT NULL, "
        "content_type TEXT, "
        "size_bytes INTEGER NOT NULL DEFAULT 0, "
        "status TEXT NOT NULL, "
        "status_reason TEXT, "
        "chunk_count INTEGER NOT NULL DEFAULT 0, "
        "created_at TEXT NOT NULL, "
        "updated_at TEXT NOT NULL, "
        "indexed_at TEXT, "
        "sha256 TEXT)"
    )
    _ensure_sha256_column(connection)


def _ensure_sha256_column(connection: sqlite3.Connection) -> bool:
    """Idempotent migration: add ``sha256`` to an existing ``grove__files``."""
    if not _table_exists(connection, "grove__files"):
        return False
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(grove__files)")
    }
    if "sha256" in columns:
        return False
    connection.execute("ALTER TABLE grove__files ADD COLUMN sha256 TEXT")
    return True


_FILE_COLUMNS = (
    "file_id",
    "kb_id",
    "file_name",
    "content_type",
    "size_bytes",
    "status",
    "status_reason",
    "chunk_count",
    "created_at",
    "updated_at",
    "indexed_at",
)


def _select_file_columns(connection: sqlite3.Connection) -> str:
    """Column list for a ``FileRecord`` read, preferring the ``sha256`` column."""
    columns = ", ".join(_FILE_COLUMNS)
    if not _table_exists(connection, "grove__files"):
        return columns
    present = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(grove__files)")
    }
    return columns + (", sha256" if "sha256" in present else "")


@dataclass(frozen=True)
class FileRecord:
    """One ``grove__files`` row."""

    file_id: str
    kb_id: str
    file_name: str
    content_type: str | None
    size_bytes: int
    status: str
    status_reason: str | None
    chunk_count: int
    created_at: str
    updated_at: str
    indexed_at: str | None
    sha256: str | None = None


def now_iso() -> str:
    """Current timestamp as ISO-8601 with offset (``date-time`` format)."""
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def _file_record_from_row(row: tuple) -> FileRecord:
    return FileRecord(
        file_id=str(row[0]),
        kb_id=str(row[1]),
        file_name=str(row[2] or ""),
        content_type=None if row[3] is None else str(row[3]),
        size_bytes=int(row[4] or 0),
        status=str(row[5] or "pending"),
        status_reason=None if row[6] is None else str(row[6]),
        chunk_count=int(row[7] or 0),
        created_at=str(row[8] or ""),
        updated_at=str(row[9] or ""),
        indexed_at=None if row[10] is None else str(row[10]),
        sha256=str(row[11]) if len(row) > 11 and row[11] is not None else None,
    )


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _source_timestamp(raw: Any) -> str | None:
    """A ``date_created`` cell normalised to an offset ISO timestamp."""
    if raw in (None, ""):
        return None
    parsed: datetime | None
    if isinstance(raw, (int, float)):
        try:
            parsed = datetime.fromtimestamp(float(raw)).astimezone()
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(raw).strip()
        parsed = None
        try:
            parsed = datetime.fromtimestamp(float(text)).astimezone()
        except (ValueError, OverflowError, OSError):
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
    return parsed.isoformat(timespec="seconds")


def _file_chunk_count(connection: sqlite3.Connection, kb_id: str, file_id: str) -> int:
    """Number of chunks one file contributes to the kb, counted once each.

    Every chunk writes two ledger rows in ``index__{kb}__index`` -- a
    ``document`` row targeting its docstore id and a ``vector`` row targeting
    the vector id the search returns -- so counting both relations counts each
    chunk twice. The vector rows are the retrievable points and therefore the
    count; a chunk that never reached the vector store is still counted through
    its ``document`` row instead.
    """
    table = f"index__{kb_id}__index"
    if not _table_exists(connection, table):
        return 0
    for relation in ("vector", "document"):
        row = connection.execute(
            f"SELECT COUNT(DISTINCT target_id) FROM {table} "  # noqa: S608
            "WHERE source_id = ? AND target_id IS NOT NULL "
            "AND relation_type = ?",
            (file_id, relation),
        ).fetchone()
        count = int(row[0] or 0) if row else 0
        if count:
            return count
    return 0


def _files_backfill_needed(kb_id: str) -> bool:
    path = index_db_path()
    if not path.is_file():
        return False
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        has_files = _table_exists(connection, "grove__files")
        source = f"index__{kb_id}__source"
        if not _table_exists(connection, source):
            return False
        if not has_files:
            return True
        columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(grove__files)")
        }
        if "sha256" not in columns:
            return True
        row = connection.execute(
            f"SELECT COUNT(*) FROM {source} s WHERE NOT EXISTS "  # noqa: S608
            "(SELECT 1 FROM grove__files f WHERE f.file_id = s.id)"
        ).fetchone()
        return bool(row and int(row[0] or 0) > 0)
    except sqlite3.Error:
        return False
    finally:
        connection.close()


def _backfill_kb(connection: sqlite3.Connection, kb_id: str) -> int:
    """Insert missing ``grove__files`` rows from the kb's source table."""
    source = f"index__{kb_id}__source"
    if not _table_exists(connection, source):
        return 0
    rows = connection.execute(
        f"SELECT id, name, path, size, date_created FROM {source} "  # noqa: S608
        "ORDER BY id"
    ).fetchall()
    inserted = 0
    for source_id, name, source_path, size, date_created in rows:
        if source_id in (None, ""):
            continue
        file_id = str(source_id)
        exists = connection.execute(
            "SELECT 1 FROM grove__files WHERE file_id = ?", (file_id,)
        ).fetchone()
        if exists is not None:
            continue
        timestamp = _source_timestamp(date_created) or now_iso()
        connection.execute(
            "INSERT INTO grove__files (file_id, kb_id, file_name, "
            "content_type, size_bytes, status, status_reason, chunk_count, "
            "created_at, updated_at, indexed_at, sha256) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                file_id,
                kb_id,
                str(name or file_id),
                None,
                int(size or 0),
                "ready",
                None,
                _file_chunk_count(connection, kb_id, file_id),
                timestamp,
                timestamp,
                timestamp,
                None if source_path is None else str(source_path),
            ),
        )
        inserted += 1
    return inserted


def _backfill_sha256_kb(connection: sqlite3.Connection, kb_id: str) -> int:
    """Fill ``grove__files.sha256`` on legacy rows from ``source.path``."""
    source = f"index__{kb_id}__source"
    if not _table_exists(connection, source):
        return 0
    cursor = connection.execute(
        "UPDATE grove__files "  # noqa: S608
        f"SET sha256 = (SELECT s.path FROM {source} s "  # noqa: S608
        "WHERE s.id = grove__files.file_id) "
        "WHERE kb_id = ? AND (sha256 IS NULL OR sha256 = '') "
        "AND EXISTS (SELECT 1 FROM "
        f"{source} s WHERE s.id = grove__files.file_id "  # noqa: S608
        "AND s.path IS NOT NULL AND s.path != '')",
        (kb_id,),
    )
    return int(cursor.rowcount or 0)


def ensure_files_backfilled(kb_id: str) -> None:
    """Create/backfill ``grove__files`` for one kb when legacy rows are missing."""
    if not kb_id.isalnum():
        return
    if not _files_backfill_needed(kb_id):
        return
    with _write_transaction() as connection:
        _create_files_table(connection)
        _ensure_sha256_column(connection)
        _backfill_kb(connection, kb_id)
        _backfill_sha256_kb(connection, kb_id)


def backfill_all_files() -> int:
    """Create/backfill ``grove__files`` and backfill every kb (API startup)."""
    with _write_transaction() as connection:
        _create_files_table(connection)
        _ensure_sha256_column(connection)
        rows = connection.execute("SELECT id FROM ktem__index ORDER BY id").fetchall()
        total = 0
        for (raw_kb_id,) in rows:
            kb_id = str(raw_kb_id)
            if kb_id.isalnum():
                total += _backfill_kb(connection, kb_id)
                _backfill_sha256_kb(connection, kb_id)
        return total


def recompute_ready_chunk_counts() -> int:
    """Re-measure ``chunk_count`` of every ``ready`` row from its ledger.

    Called at API startup: rows written while :func:`_file_chunk_count` counted
    both ledger relations hold the doubled value. Only ``chunk_count`` is
    written, and only when it differs, so the pass is idempotent and leaves
    ``status``, ``status_reason`` and the timestamps alone. Returns how many
    rows changed.
    """
    path = index_db_path()
    if not path.is_file():
        return 0
    with _write_transaction() as connection:
        if not _table_exists(connection, "grove__files"):
            return 0
        rows = connection.execute(
            "SELECT file_id, kb_id, chunk_count FROM grove__files "
            "WHERE status = 'ready'"
        ).fetchall()
        updated = 0
        for file_id, raw_kb_id, recorded in rows:
            kb_id = str(raw_kb_id)
            if not kb_id.isalnum():
                continue
            measured = _file_chunk_count(connection, kb_id, str(file_id))
            if measured == int(recorded or 0):
                continue
            connection.execute(
                "UPDATE grove__files SET chunk_count = ? WHERE file_id = ?",
                (measured, str(file_id)),
            )
            updated += 1
        return updated


def create_file_record(
    *,
    file_id: str,
    kb_id: str,
    file_name: str,
    content_type: str | None,
    size_bytes: int,
    created_at: str,
    sha256: str | None = None,
) -> FileRecord:
    """Insert a pending file row (creating ``grove__files`` on first use)."""
    with _write_transaction() as connection:
        _create_files_table(connection)
        _ensure_sha256_column(connection)
        connection.execute(
            "INSERT INTO grove__files (file_id, kb_id, file_name, "
            "content_type, size_bytes, status, status_reason, chunk_count, "
            "created_at, updated_at, indexed_at, sha256) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                file_id,
                kb_id,
                file_name,
                content_type,
                int(size_bytes),
                "pending",
                None,
                0,
                created_at,
                created_at,
                None,
                sha256,
            ),
        )
    return FileRecord(
        file_id=file_id,
        kb_id=kb_id,
        file_name=file_name,
        content_type=content_type,
        size_bytes=int(size_bytes),
        status="pending",
        status_reason=None,
        chunk_count=0,
        created_at=created_at,
        updated_at=created_at,
        indexed_at=None,
        sha256=sha256,
    )


def list_file_records(kb_id: str, limit: int, offset: int) -> list[FileRecord]:
    """A page of file rows, oldest first (``created_at`` then ``file_id``)."""
    ensure_files_backfilled(kb_id)
    path = index_db_path()
    if not path.is_file():
        return []
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        try:
            columns = _select_file_columns(connection)
            rows = connection.execute(
                f"SELECT {columns} FROM grove__files WHERE kb_id = ? "  # noqa: S608
                "ORDER BY created_at ASC, file_id ASC LIMIT ? OFFSET ?",
                (kb_id, int(limit), int(offset)),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise GroveError(
                "internal", f"cannot list files for kb {kb_id}: {exc}"
            ) from exc
        except sqlite3.Error as exc:
            raise GroveError(
                "internal", f"cannot list files for kb {kb_id}: {exc}"
            ) from exc
    finally:
        connection.close()
    return [_file_record_from_row(row) for row in rows]


def get_file_record(kb_id: str, file_id: str) -> FileRecord | None:
    """One file row scoped to its kb, or ``None``."""
    ensure_files_backfilled(kb_id)
    path = index_db_path()
    if not path.is_file():
        return None
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        try:
            columns = _select_file_columns(connection)
            row = connection.execute(
                f"SELECT {columns} FROM grove__files "  # noqa: S608
                "WHERE kb_id = ? AND file_id = ?",
                (kb_id, file_id),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise GroveError("internal", f"cannot read file {file_id}: {exc}") from exc
        except sqlite3.Error as exc:
            raise GroveError("internal", f"cannot read file {file_id}: {exc}") from exc
    finally:
        connection.close()
    return _file_record_from_row(row) if row else None


def delete_file_record(kb_id: str, file_id: str) -> bool:
    """Delete one file row; ``False`` when it was already gone."""
    with _write_transaction() as connection:
        if not _table_exists(connection, "grove__files"):
            return False
        cursor = connection.execute(
            "DELETE FROM grove__files WHERE kb_id = ? AND file_id = ?",
            (kb_id, file_id),
        )
        return cursor.rowcount > 0


def purge_file_source_rows(kb_id: str, file_id: str) -> None:
    """Drop any remaining SQL source/relation rows for a deleted file.

    The real runner deletes these through the indexing pipeline; this is the
    idempotent backstop so a deleted file cannot be resurrected by backfill.
    """
    if not kb_id.isalnum():
        return
    with _write_transaction() as connection:
        for table, column in (
            (f"index__{kb_id}__source", "id"),
            (f"index__{kb_id}__index", "source_id"),
        ):
            if not _table_exists(connection, table):
                continue
            connection.execute(
                f"DELETE FROM {table} WHERE {column} = ?",  # noqa: S608
                (file_id,),
            )


def claim_pending_file(file_id: str, updated_at: str) -> FileRecord | None:
    """Atomically move one ``pending`` row to ``indexing``."""
    with _write_transaction() as connection:
        if not _table_exists(connection, "grove__files"):
            return None
        _ensure_sha256_column(connection)
        cursor = connection.execute(
            "UPDATE grove__files SET status = 'indexing', status_reason = NULL, "
            "updated_at = ? WHERE file_id = ? AND status = 'pending'",
            (updated_at, file_id),
        )
        if cursor.rowcount == 0:
            return None
        columns = _select_file_columns(connection)
        row = connection.execute(
            f"SELECT {columns} FROM grove__files WHERE file_id = ?",  # noqa: S608
            (file_id,),
        ).fetchone()
    return _file_record_from_row(row) if row else None


def finish_file_indexing(
    file_id: str, *, chunk_count: int, indexed_at: str, updated_at: str
) -> bool:
    """Mark a claimed row ``ready``; ``False`` when it vanished (cancelled)."""
    with _write_transaction() as connection:
        if not _table_exists(connection, "grove__files"):
            return False
        cursor = connection.execute(
            "UPDATE grove__files SET status = 'ready', status_reason = NULL, "
            "chunk_count = ?, indexed_at = ?, updated_at = ? "
            "WHERE file_id = ? AND status = 'indexing'",
            (int(chunk_count), indexed_at, updated_at, file_id),
        )
        return cursor.rowcount > 0


def fail_file_indexing(file_id: str, *, status_reason: str, updated_at: str) -> bool:
    """Mark a claimed row ``failed`` (terminal for this upload)."""
    with _write_transaction() as connection:
        if not _table_exists(connection, "grove__files"):
            return False
        cursor = connection.execute(
            "UPDATE grove__files SET status = 'failed', status_reason = ?, "
            "chunk_count = 0, indexed_at = NULL, updated_at = ? "
            "WHERE file_id = ? AND status IN ('indexing', 'pending')",
            (status_reason, updated_at, file_id),
        )
        return cursor.rowcount > 0


def list_pending_files() -> list[FileRecord]:
    """Every ``pending`` row in creation order (the worker's queue)."""
    path = index_db_path()
    if not path.is_file():
        return []
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        try:
            columns = _select_file_columns(connection)
            rows = connection.execute(
                f"SELECT {columns} FROM grove__files "  # noqa: S608
                "WHERE status = 'pending' ORDER BY created_at ASC, file_id ASC"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise GroveError("internal", f"cannot read pending files: {exc}") from exc
        except sqlite3.Error as exc:
            raise GroveError("internal", f"cannot read pending files: {exc}") from exc
    finally:
        connection.close()
    return [_file_record_from_row(row) for row in rows]


def recover_interrupted_files(updated_at: str) -> int:
    """Put rows interrupted in ``indexing`` back to ``pending`` for retry.

    The database is the queue, so a worker restart recovers by re-claiming
    unfinished rows. Indexing is idempotent after the runner cleans partial
    legs before re-indexing.
    """
    path = index_db_path()
    if not path.is_file():
        return 0
    with _write_transaction() as connection:
        if not _table_exists(connection, "grove__files"):
            return 0
        cursor = connection.execute(
            "UPDATE grove__files SET status = 'pending', status_reason = NULL, "
            "updated_at = ? WHERE status = 'indexing'",
            (updated_at,),
        )
        return cursor.rowcount


def chunk_count_for_file(kb_id: str, file_id: str) -> int:
    """Retrievable chunk count recorded in the kb's relation ledger."""
    if not kb_id.isalnum():
        return 0
    path = index_db_path()
    if not path.is_file():
        return 0
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return _file_chunk_count(connection, kb_id, file_id)
    except sqlite3.Error:
        return 0
    finally:
        connection.close()


# --- managed tokens -------------------------------------------------------


@dataclass(frozen=True)
class TokenRecord:
    """One ``grove__api_tokens`` row; never carries the plaintext or the hash."""

    token_id: str
    name: str
    role: str
    kb_ids: tuple[str, ...] | None
    created_at: str


def hash_token(token: str) -> str:
    """The SHA-256 hex digest stored in place of a token's plaintext."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _token_record(
    token_id: str, name: str, role: str, raw_kb_ids: Any, created_at: str
) -> TokenRecord:
    kb_ids: tuple[str, ...] | None = None
    if raw_kb_ids not in (None, ""):
        try:
            parsed = json.loads(raw_kb_ids)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            kb_ids = tuple(str(item) for item in parsed)
    return TokenRecord(
        token_id=str(token_id),
        name=str(name),
        role=str(role),
        kb_ids=kb_ids,
        created_at=str(created_at),
    )


def create_token_record(
    *,
    token_id: str,
    name: str,
    role: str,
    kb_ids: tuple[str, ...] | None,
    token_hash: str,
    created_at: str,
) -> None:
    """Insert one managed token, creating the table on first use.

    ``BEGIN IMMEDIATE`` so two concurrent issuances cannot interleave, and the
    DDL runs inside the same transaction so a fresh deployment needs no
    migration step.
    """
    path = index_db_path()
    if not path.is_file():
        raise GroveError(
            "upstream_unavailable",
            f"token store unavailable: database not found at {path}",
        )
    connection = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS grove__api_tokens ("
                "token_id TEXT PRIMARY KEY, "
                "token_name TEXT NOT NULL, "
                "role TEXT NOT NULL, "
                "kb_ids TEXT, "
                "token_hash TEXT NOT NULL, "
                "created_at TEXT NOT NULL)"
            )
            connection.execute(
                "INSERT INTO grove__api_tokens "
                "(token_id, token_name, role, kb_ids, token_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    token_id,
                    name,
                    role,
                    (
                        None
                        if kb_ids is None
                        else json.dumps(list(kb_ids), ensure_ascii=False)
                    ),
                    token_hash,
                    created_at,
                ),
            )
            connection.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                connection.execute("ROLLBACK")
            raise
    except GroveError:
        raise
    except sqlite3.Error as exc:
        raise GroveError(
            "upstream_unavailable", f"cannot write the token store: {exc}"
        ) from exc
    finally:
        connection.close()


def list_token_records() -> list[TokenRecord]:
    """Every managed token, newest first."""
    path = index_db_path()
    if not path.is_file():
        return []
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        try:
            rows = connection.execute(
                "SELECT token_id, token_name, role, kb_ids, created_at "
                "FROM grove__api_tokens "
                "ORDER BY created_at DESC, token_id DESC"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise GroveError(
                "upstream_unavailable", f"token store unreadable: {exc}"
            ) from exc
        except sqlite3.Error as exc:
            raise GroveError(
                "upstream_unavailable", f"token store unreadable: {exc}"
            ) from exc
    finally:
        connection.close()
    return [_token_record(*row) for row in rows]


def find_token_by_hash(token_hash: str) -> TokenRecord | None:
    """The managed token whose stored digest equals ``token_hash``.

    A deployment that never issued a managed token has no table; that is "no
    such token" (401), not a store failure. The digest comparison itself uses
    ``secrets.compare_digest`` so a lookup cannot be narrowed by timing.
    """
    path = index_db_path()
    if not path.is_file():
        return None
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        try:
            row = connection.execute(
                "SELECT token_id, token_name, role, kb_ids, token_hash, created_at "
                "FROM grove__api_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise GroveError(
                "upstream_unavailable", f"token store unreadable: {exc}"
            ) from exc
        except sqlite3.Error as exc:
            raise GroveError(
                "upstream_unavailable", f"token store unreadable: {exc}"
            ) from exc
    finally:
        connection.close()
    if row is None:
        return None
    stored_hash = row[4]
    if not isinstance(stored_hash, str) or not secrets.compare_digest(
        stored_hash, token_hash
    ):
        return None
    return _token_record(row[0], row[1], row[2], row[3], row[5])


def delete_token_record(token_id: str) -> bool:
    """Delete one managed token; ``True`` when a row was removed."""
    path = index_db_path()
    if not path.is_file():
        raise GroveError(
            "upstream_unavailable",
            f"token store unavailable: database not found at {path}",
        )
    connection = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    deleted = False
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            cursor = connection.execute(
                "DELETE FROM grove__api_tokens WHERE token_id = ?", (token_id,)
            )
            deleted = cursor.rowcount > 0
            connection.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                with contextlib.suppress(sqlite3.Error):
                    connection.execute("ROLLBACK")
                return False
            raise
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                connection.execute("ROLLBACK")
            raise
    except GroveError:
        raise
    except sqlite3.Error as exc:
        raise GroveError(
            "upstream_unavailable", f"cannot write the token store: {exc}"
        ) from exc
    finally:
        connection.close()
    return deleted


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


# --- ontology version history --------------------------------------------

_ONTOLOGY_SOURCES = ("generated", "edited", "imported")


@dataclass(frozen=True)
class OntologyVersionRecord:
    """One version in the ontology history."""

    version_id: str
    version_label: str | None
    created_at: str
    source: str
    document: dict[str, Any]

    def to_stored(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "version_label": self.version_label,
            "created_at": self.created_at,
            "source": self.source,
            "document": self.document,
        }


def _parse_ontology_version_entry(entry: Any) -> OntologyVersionRecord | None:
    if not isinstance(entry, dict):
        return None
    version_id = entry.get("version_id")
    if not isinstance(version_id, str) or not version_id:
        return None
    document = entry.get("document")
    if isinstance(document, str):
        try:
            document = json.loads(document)
        except ValueError:
            return None
    if not isinstance(document, dict):
        return None
    version_label = entry.get("version_label")
    if version_label is not None and not isinstance(version_label, str):
        version_label = None
    created_at = entry.get("created_at")
    if not isinstance(created_at, str):
        created_at = ""
    source = entry.get("source")
    if source not in _ONTOLOGY_SOURCES:
        source = "generated"
    return OntologyVersionRecord(
        version_id=version_id,
        version_label=version_label,
        created_at=created_at,
        source=source,
        document=document,
    )


def stored_ontology_versions(config: dict[str, Any]) -> list[OntologyVersionRecord]:
    """The stored history array, oldest first; empty when no history exists."""
    raw = config.get(CONFIG_ONTOLOGY_VERSIONS)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    records: list[OntologyVersionRecord] = []
    for entry in raw:
        record = _parse_ontology_version_entry(entry)
        if record is not None:
            records.append(record)
    return records


def legacy_ontology_version(
    config: dict[str, Any], fallback_created_at: str = ""
) -> OntologyVersionRecord | None:
    """The single version an existing kb has through ``obie_ontology`` alone.

    Before v2 a knowledge base had no history keys, only the current document.
    That document is a real version (its content-addressed id is what the v1
    API already published), so it is reported as one item rather than a 500 or
    an invented array of versions.
    """
    document = stored_ontology(config)
    if document is None:
        return None
    normalized = ontology_serializer.normalize_ontology(document)
    created_at = config.get(CONFIG_ONTOLOGY_UPDATED_AT)
    if not isinstance(created_at, str) or not created_at.strip():
        created_at = fallback_created_at
    return OntologyVersionRecord(
        version_id=ontology_serializer.ontology_digest(document),
        version_label=normalized.version,
        created_at=created_at or "",
        source="generated",
        document=document,
    )


def resolved_ontology_versions(
    config: dict[str, Any], fallback_created_at: str = ""
) -> list[OntologyVersionRecord]:
    """History oldest first, falling back to the single legacy version."""
    versions = stored_ontology_versions(config)
    if versions:
        return versions
    legacy = legacy_ontology_version(config, fallback_created_at)
    return [legacy] if legacy is not None else []


def current_ontology_version(
    config: dict[str, Any], fallback_created_at: str = ""
) -> OntologyVersionRecord | None:
    """The version in force, resolved from history or the legacy document."""
    versions = stored_ontology_versions(config)
    if versions:
        current_id = config.get(CONFIG_ONTOLOGY_CURRENT_VERSION_ID)
        for record in versions:
            if record.version_id == current_id:
                return record
        return versions[-1]
    return legacy_ontology_version(config, fallback_created_at)


def _new_ontology_version_id(existing: set[str]) -> str:
    while True:
        candidate = f"ov_{secrets.token_hex(4)}"
        if candidate not in existing:
            return candidate


def append_ontology_version(
    kb_id: str,
    document: dict[str, Any],
    *,
    version_label: str | None,
    created_at: str,
    source: str = "imported",
    expected_version: int | None = None,
) -> OntologyVersionRecord:
    """Append ``document`` as the new current version, atomically.

    Read-modify-write inside ``BEGIN IMMEDIATE``: a legacy kb's lone
    ``obie_ontology`` is first materialised into the history so the previous
    version stays readable after the write, then the new version is appended
    and mirrored into ``obie_ontology`` for the console and extraction
    pipeline. ``expected_version`` is the conditional-write guard: when the
    stored descriptor version moved between the caller's read and this
    transaction, nothing is written and ``409 kb_version_stale`` is raised.
    """
    if source not in _ONTOLOGY_SOURCES:
        raise ValueError(f"unknown ontology source {source!r}")
    with _write_transaction() as connection:
        row = connection.execute(
            "SELECT id, config FROM ktem__index WHERE id = ?",
            (_as_index_id(kb_id),),
        ).fetchone()
        if row is None:
            raise GroveError("not_found", "knowledge base not found")
        config = _parse_config(row[1])
        if bool(config.get(CONFIG_DELETING)):
            raise GroveError("not_found", "knowledge base not found")
        if expected_version is not None:
            stored_version = config.get(CONFIG_KB_VERSION)
            try:
                stored_version = int(stored_version or 0)
            except (TypeError, ValueError):
                stored_version = 0
            if stored_version != expected_version:
                raise GroveError(
                    "kb_version_stale",
                    f"the knowledge base changed since the descriptor was read "
                    f"(version {expected_version} -> {stored_version})",
                    details={
                        "expected_version": expected_version,
                        "current_version": stored_version,
                    },
                )
        versions = stored_ontology_versions(config)
        if not versions:
            legacy = legacy_ontology_version(config, created_at)
            if legacy is not None:
                versions = [legacy]
        existing_ids = {record.version_id for record in versions}
        version_id = _new_ontology_version_id(existing_ids)
        record = OntologyVersionRecord(
            version_id=version_id,
            version_label=version_label,
            created_at=created_at,
            source=source,
            document=document,
        )
        versions.append(record)
        config[CONFIG_ONTOLOGY_VERSIONS] = [item.to_stored() for item in versions]
        config[CONFIG_ONTOLOGY_CURRENT_VERSION_ID] = version_id
        config[CONFIG_ONTOLOGY] = json.dumps(document, ensure_ascii=False)
        config[CONFIG_ONTOLOGY_UPDATED_AT] = created_at
        config[CONFIG_UPDATED_AT] = created_at
        try:
            connection.execute(
                "UPDATE ktem__index SET config = ? WHERE id = ?",
                (json.dumps(config, ensure_ascii=False), row[0]),
            )
        except sqlite3.Error as exc:
            raise GroveError(
                "upstream_unavailable",
                f"cannot persist the ontology version: {exc}",
            ) from exc
    return record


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
