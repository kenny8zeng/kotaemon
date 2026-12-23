"""The ``KbDescriptor``: what Grove tells a caller about one knowledge base.

Two derived facts live here, and both are computed from measurements rather than
stored as truth:

``state``
    ``rebuilding`` — the operator flagged a rebuild on the index row
    (``grove_rebuilding``); there is no rebuild engine inside the service to
    observe, so the flag *is* the fact.
    ``migration_pending`` — the vectors on disk were built by a different
    embedding model than the one configured now, detected by comparing the
    stored dimension with the configured model's dimension. When the configured
    model is remote and its dimension is unknown, no verdict is invented.
    ``degraded`` — a leg cannot be measured (FalkorDB) or holds nothing.
    ``ready`` — everything above is ruled out.

``version``
    ``version`` is a *counter*, not a content hash: the contract promises it
    increases when the descriptor changes and callers cache on it, so it is kept
    in the index row (``grove_kb_version``) together with the digest of the
    content it was issued for (``grove_kb_version_digest``). A read that finds a
    different digest bumps the counter once and writes it back. ``etag`` is then
    derived from ``version`` plus that digest, so a cached ``etag`` keeps matching
    until something the descriptor describes actually changes.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from ..graph_retrieval import resolve_graph_retrieval_enabled
from . import ontology as ontology_serializer
from .config import GroveApiSettings
from .errors import GroveError
from .index_store import (
    CONFIG_BUSINESS_SCENARIO,
    CONFIG_CREATED_AT,
    CONFIG_DELETING,
    CONFIG_DELETING_SINCE,
    CONFIG_DESCRIPTION,
    CONFIG_EMBEDDING,
    CONFIG_KB_VERSION,
    CONFIG_PROVISIONING,
    CONFIG_PROVISIONING_REASON,
    CONFIG_PROVISIONING_RETRY_AFTER,
    CONFIG_REBUILDING,
    CONFIG_REBUILDING_REASON,
    CONFIG_REBUILDING_RETRY_AFTER,
    CONFIG_UPDATED_AT,
    GRAPH_NODE_LABEL,
    GRAPH_SCHEMA_VERSION,
    GRAPH_SCHEMA_VERSION_WITH_ENTITIES,
    IndexRow,
    VectorLegFacts,
    current_ontology_version,
    doc_count,
    faiss_store_facts,
    graph_facts,
    graph_name_for,
    qdrant_collection_facts,
    semantica_collection_name,
    stored_ontology,
    write_index_config,
)

__all__ = [
    "MAX_TOP_K",
    "MAX_QUERY_LENGTH",
    "RETRIEVAL_MODES",
    "SUPPORTED_FILTERS",
    "Descriptor",
    "build_descriptor",
    "kb_state",
    "ontology_write_gate",
    "retrieval_gate",
    "summarize",
]

logger = logging.getLogger(__name__)

#: ``KbDescriptor.schema_version``: bumped only for additive descriptor changes.
SCHEMA_VERSION = "2"

DEFAULT_TOP_K = 5
MAX_TOP_K = 50
MAX_QUERY_LENGTH = 2000

#: Modes the retrieval endpoints can actually serve.
RETRIEVAL_MODES = ("vector", "vector_rerank")

#: Filters the retrieval endpoints actually implement. ``metadata`` is part of
#: the contract's enum but not implemented here, so it is not advertised and a
#: request using it is refused (400) instead of silently returning unfiltered
#: results.
SUPPORTED_FILTERS = ("file_ids",)

#: Retry hints for the transient states. Rebuilding is operator-driven, so the
#: default is conservative; an operator can shorten it per index.
DEFAULT_REBUILDING_RETRY_AFTER = 60
DEFAULT_NOT_READY_RETRY_AFTER = 30
DEFAULT_PROVISIONING_RETRY_AFTER = 2


@dataclass(frozen=True)
class Descriptor:
    """A built descriptor plus the measurements a request handler still needs."""

    kb_id: str
    body: dict[str, Any]
    index: IndexRow
    #: ``None`` when the configured backend holds no leg to measure for this kb.
    vectors: VectorLegFacts | None
    state: str
    state_reason: Optional[str]
    version: int
    etag: str

    @property
    def ontology_document(self) -> Optional[dict[str, Any]]:
        return stored_ontology(self.index.config)


# --- timestamps -----------------------------------------------------------


def _isoformat(value: datetime) -> str:
    """ISO-8601 with an offset, as ``KbSummary.created_at`` requires."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone().isoformat(timespec="seconds")


def _parse_timestamp(raw: Any) -> Optional[datetime]:
    if isinstance(raw, datetime):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def kb_timestamps(row: IndexRow) -> tuple[str, str]:
    """``(created_at, updated_at)`` for a knowledge base.

    Order of truth: the operator-recorded keys on the index row, then the real
    ``date_created`` of the indexed sources (the only timestamps kotaemon
    stores), then the index database's own mtime. Nothing here reads the clock,
    because "when did this change" must not become "when did you ask".
    """
    created = _parse_timestamp(row.config.get(CONFIG_CREATED_AT))
    updated = _parse_timestamp(row.config.get(CONFIG_UPDATED_AT))
    if created is None or updated is None:
        source_created, source_updated = _source_timestamps(row.kb_id)
        created = created or source_created
        updated = updated or source_updated
    if created is None and updated is None:
        fallback = _database_mtime()
        created = updated = fallback
    created = created or updated
    updated = updated or created
    assert created is not None and updated is not None  # for type checkers
    return _isoformat(created), _isoformat(updated)


def _parse_source_timestamp(value: Any) -> Optional[datetime]:
    """Parse a ``date_created`` cell into an aware datetime, or None.

    Two formats reach this column and both are legitimate: kotaemon's own
    ``Source`` model writes a ``datetime`` (SQLAlchemy stores it as the text
    format ``YYYY-MM-DD HH:MM:SS[.ffffff]``), while older imports wrote a Unix
    epoch as a number. Assuming epoch only made every real index fail with
    ``could not convert string to float``.
    """
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    # Numeric strings: an epoch written as text.
    try:
        return datetime.fromtimestamp(float(text), tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # SQLite has no timezone type; kotaemon writes UTC-naive values.
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _source_timestamps(kb_id: str) -> tuple[Optional[datetime], Optional[datetime]]:
    """Min/max ``date_created`` of the index's source table, when it exists."""
    import sqlite3

    from .index_store import index_db_path

    path = index_db_path()
    if not path.is_file():
        return None, None
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        try:
            row = connection.execute(
                f"SELECT MIN(date_created), MAX(date_created) "
                f"FROM index__{_safe_id(kb_id)}__source"
            ).fetchone()
        except sqlite3.Error:
            return None, None
    finally:
        connection.close()
    if not row:
        return None, None
    parsed = [_parse_source_timestamp(value) for value in row]
    parsed = [value for value in parsed if value is not None]
    if not parsed:
        return None, None
    return min(parsed), max(parsed)


def _safe_id(kb_id: str) -> str:
    """kb_id as a table-name fragment; anything unexpected is refused."""
    if not kb_id.isalnum():
        raise GroveError("internal", f"refusing to read table for kb_id {kb_id!r}")
    return kb_id


def _database_mtime() -> datetime:
    from .index_store import index_db_path

    try:
        return datetime.fromtimestamp(index_db_path().stat().st_mtime, tz=timezone.utc)
    except OSError:
        return datetime.now(timezone.utc)


# --- legs -----------------------------------------------------------------


def _vector_leg(settings: GroveApiSettings, row: IndexRow) -> VectorLegFacts | None:
    """Measure the vector leg of this deployment's configured backend.

    Only ``GROVE_VECTOR_BACKEND`` is probed: a leg belonging to another backend
    is not this deployment's leg. ``None`` means there is nothing to measure
    (the qdrant collection or the faiss store directory does not exist); no
    endpoint, dimension or point count is invented to stand in for it
    (docs/VECTOR_BACKEND.md §4).
    """
    backend = settings.vector_backend
    collection = semantica_collection_name(row.kb_id)
    if backend == "qdrant":
        return qdrant_collection_facts(settings, collection)
    if backend == "faiss":
        return faiss_store_facts(_faiss_store_dir(collection))
    return None


def _faiss_store_dir(collection: str):
    """The per-index Semantica store directory, resolved exactly as the index does."""
    try:
        from ktem.index.file.semantica.pipelines import semantica_store_dir
    except Exception:  # noqa: BLE001 - keeps the descriptor usable without ktem
        return _fallback_store_dir(collection)
    try:
        return _path(semantica_store_dir(collection))
    except Exception:  # noqa: BLE001 - a broken settings read must not 500 a GET
        return _fallback_store_dir(collection)


def _path(value):
    from pathlib import Path

    return Path(str(value))


def _fallback_store_dir(collection: str):
    import os
    from pathlib import Path

    try:
        from theflow.settings import settings as flowsettings
    except Exception:  # noqa: BLE001
        flowsettings = None
    user_data_dir = getattr(flowsettings, "KH_USER_DATA_DIR", None)
    if not user_data_dir:
        app_data = os.environ.get("KH_APP_DATA_DIR", "ktem_app_data")
        user_data_dir = Path(app_data) / "user_data"
    return Path(str(user_data_dir)) / "semantica" / collection


def _reranker_capability(settings: GroveApiSettings) -> tuple[str, dict[str, Any]]:
    """Active reranker tier and the descriptor's ``retrieval.rerank`` block.

    Reads ``reranker_assets``, not ``pipelines``: the tier is decidable from
    paths and settings alone, and importing the pipeline module (which pulls in
    the semantica import chain) on every descriptor read would be seconds of
    work for a boolean.

    A degraded reranker means ``vector_rerank`` cannot run, so the mode is not
    offered at all and ``modes`` does not advertise it.
    """
    try:
        from ktem.index.file.semantica.reranker_assets import (
            SEMANTICA_RERANKER_MODEL,
            reranker_state,
        )
    except Exception as exc:  # noqa: BLE001 - never let this break a GET
        logger.warning("reranker tier undecidable: %s", exc)
        return "degraded", {"enabled": False, "backend": None, "model": None}

    backend = (settings.reranker_backend or "onnx").lower()
    state, _detail = reranker_state(backend, settings.rerank_api_configured)
    if state == "degraded":
        return "degraded", {"enabled": False, "backend": None, "model": None}
    spec_backend = state if state in {"onnx", "torch", "api"} else "onnx"
    model = settings.rerank_model or SEMANTICA_RERANKER_MODEL
    return state, {"enabled": True, "backend": spec_backend, "model": model}


def _embedding_block(settings: GroveApiSettings, row: IndexRow) -> dict[str, Any]:
    configured = row.config.get(CONFIG_EMBEDDING) or {}
    if not isinstance(configured, dict):
        configured = {}
    return {
        "provider": configured.get("provider") or settings.embedding_provider,
        "model": configured.get("model") or settings.embedding_model or None,
        "revision": configured.get("revision") or settings.embedding_revision,
    }


def _index_type(row: IndexRow) -> str:
    """``KbDescriptor.index_type``: ``semantica`` or ``collection``."""
    return "semantica" if row.is_semantica else "collection"


# --- state ----------------------------------------------------------------


@dataclass(frozen=True)
class _State:
    state: str
    reason: Optional[str]
    retry_after: Optional[int] = None


def kb_state(
    settings: GroveApiSettings,
    row: IndexRow,
    vectors: VectorLegFacts | None,
    graph_node_count: Optional[int],
    graph_error: Optional[str],
) -> _State:
    """The knowledge base's lifecycle state, from measured facts only.

    Priority is ``deleting`` > ``provisioning`` > ``rebuilding`` >
    ``migration_pending`` > ``degraded`` > ``ready``: an accepted teardown
    hides every other fact about the row, and an unfinished provisioning is
    reported as such even before the legs can be measured.
    """
    if bool(row.config.get(CONFIG_DELETING)):
        since = row.config.get(CONFIG_DELETING_SINCE)
        reason = (
            f"deletion accepted at {since}; teardown in progress"
            if since
            else "deletion accepted; teardown in progress"
        )
        return _State("deleting", reason)

    if bool(row.config.get(CONFIG_PROVISIONING)):
        reason = str(
            row.config.get(CONFIG_PROVISIONING_REASON)
            or "knowledge base is being provisioned"
        )
        retry_after = _int_or(
            row.config.get(CONFIG_PROVISIONING_RETRY_AFTER),
            DEFAULT_PROVISIONING_RETRY_AFTER,
        )
        return _State("provisioning", reason, retry_after)

    if bool(row.config.get(CONFIG_REBUILDING)):
        reason = str(
            row.config.get(CONFIG_REBUILDING_REASON)
            or "vectors are being rebuilt; coordinates must not be used"
        )
        retry_after = _int_or(
            row.config.get(CONFIG_REBUILDING_RETRY_AFTER),
            DEFAULT_REBUILDING_RETRY_AFTER,
        )
        return _State("rebuilding", reason, retry_after)

    if vectors is None:
        collection = semantica_collection_name(row.kb_id)
        return _State("degraded", f"vector leg not found for collection {collection}")

    expected = settings.embedding_dimension
    if expected and vectors.point_count > 0 and vectors.dimension != expected:
        return _State(
            "migration_pending",
            f"stored vectors are {vectors.dimension}-dimensional but the "
            f"configured embedding model emits {expected}; reindex required",
        )

    if graph_error is not None:
        return _State("degraded", f"graph leg unreachable: {graph_error}")
    if vectors.point_count == 0:
        return _State("degraded", "vector leg holds no points")
    if graph_node_count == 0:
        return _State("degraded", "graph leg holds no chunk nodes")
    return _State("ready", None)


def _int_or(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _lifecycle_gate(descriptor: Descriptor, settings: GroveApiSettings) -> None:
    """Refuse data-plane work while the kb's lifecycle forbids it.

    Shared by retrieval and file writes: ``deleting`` is gone from the data
    plane (``404``), ``provisioning`` and ``migration_pending`` ask the caller
    to return later (``503 kb_not_ready``) and ``rebuilding`` does the same with
    its own code (``503 kb_rebuilding``).
    """
    if descriptor.state == "deleting":
        raise GroveError("not_found", "knowledge base not found")
    if descriptor.state == "provisioning":
        retry_after = _int_or(
            descriptor.index.config.get(CONFIG_PROVISIONING_RETRY_AFTER),
            DEFAULT_PROVISIONING_RETRY_AFTER,
        )
        raise GroveError(
            "kb_not_ready",
            descriptor.state_reason or "knowledge base is being provisioned",
            retry_after_seconds=retry_after,
        )
    if descriptor.state == "rebuilding":
        retry_after = _int_or(
            descriptor.index.config.get(CONFIG_REBUILDING_RETRY_AFTER),
            DEFAULT_REBUILDING_RETRY_AFTER,
        )
        raise GroveError(
            "kb_rebuilding",
            descriptor.state_reason or "knowledge base is rebuilding",
            retry_after_seconds=retry_after,
        )
    if descriptor.state == "migration_pending":
        raise GroveError(
            "kb_not_ready",
            descriptor.state_reason
            or "stored vectors were built by another embedding model",
            retry_after_seconds=DEFAULT_REBUILDING_RETRY_AFTER,
        )


def retrieval_gate(descriptor: Descriptor, settings: GroveApiSettings) -> None:
    """Raise the contract's 503 when this knowledge base cannot answer now.

    The three codes are answered from state, never defaulted:
    ``kb_rebuilding`` while a rebuild is flagged, ``kb_not_ready`` when there are
    no vectors at all *or* the stored vectors belong to another embedding model
    (serving them would return noise, which the contract would rather fail on).
    A ``deleting`` knowledge base is gone from the data plane (``404``); a
    ``provisioning`` one is temporarily not ready yet (``503 kb_not_ready``).
    """
    _lifecycle_gate(descriptor, settings)
    if descriptor.vectors is None or descriptor.vectors.point_count == 0:
        raise GroveError(
            "kb_not_ready",
            "knowledge base holds no vectors yet",
            retry_after_seconds=DEFAULT_NOT_READY_RETRY_AFTER,
        )


def file_write_gate(descriptor: Descriptor, settings: GroveApiSettings) -> None:
    """Gate file uploads/deletes on lifecycle, but not on existing vectors.

    A freshly provisioned knowledge base has no vector leg yet (``degraded``
    with ``vectors: null``); that is exactly the state the first upload arrives
    in, so refusing it would leave a new kb permanently empty. Retrieval keeps
    the ``point_count > 0`` requirement via :func:`retrieval_gate`; uploads and
    deletes only reject ``deleting``, ``provisioning``, ``rebuilding`` and
    ``migration_pending``.
    """
    _lifecycle_gate(descriptor, settings)


def ontology_write_gate(descriptor: Descriptor, settings: GroveApiSettings) -> None:
    """Gate an ontology write: only a ``ready`` knowledge base accepts one.

    ``deleting`` is gone from the data plane (404), ``rebuilding`` asks the
    caller to come back (503 ``kb_rebuilding``), and every other non-ready
    state -- provisioning, migration_pending, degraded -- is 503
    ``kb_not_ready``: changing the definition while the index is not in its
    settled shape would make the ontology and the extracted graph disagree.
    """
    if descriptor.state == "deleting":
        raise GroveError("not_found", "knowledge base not found")
    if descriptor.state == "ready":
        return
    if descriptor.state == "rebuilding":
        retry_after = _int_or(
            descriptor.index.config.get(CONFIG_REBUILDING_RETRY_AFTER),
            DEFAULT_REBUILDING_RETRY_AFTER,
        )
        raise GroveError(
            "kb_rebuilding",
            descriptor.state_reason or "knowledge base is rebuilding",
            retry_after_seconds=retry_after,
        )
    if descriptor.state == "provisioning":
        retry_after = _int_or(
            descriptor.index.config.get(CONFIG_PROVISIONING_RETRY_AFTER),
            DEFAULT_PROVISIONING_RETRY_AFTER,
        )
    else:
        retry_after = DEFAULT_NOT_READY_RETRY_AFTER
    raise GroveError(
        "kb_not_ready",
        descriptor.state_reason or "knowledge base is not ready",
        retry_after_seconds=retry_after,
    )


# --- version --------------------------------------------------------------


def _content_digest(body_without_version: dict[str, Any]) -> str:
    canonical = json.dumps(
        body_without_version, ensure_ascii=False, sort_keys=True, default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


DIGEST_CONFIG_KEY = "grove_kb_version_digest"


def _issue_version(row: IndexRow, digest: str) -> int:
    """Return the knowledge base version, bumping the stored counter if needed.

    The counter and the digest it was issued for live in the same index row. A
    content change with an unchanged digest is impossible (the digest covers the
    content), and a digest change always yields exactly one increment, so the
    number a caller caches only moves when their cached copy is stale.
    """
    stored_version = _int_or(row.config.get(CONFIG_KB_VERSION), 0)
    stored_digest = row.config.get(DIGEST_CONFIG_KEY)
    if stored_digest == digest and stored_version > 0:
        return stored_version
    version = max(stored_version, 0) + 1
    updated = dict(row.config)
    updated[CONFIG_KB_VERSION] = version
    updated[DIGEST_CONFIG_KEY] = digest
    try:
        write_index_config(row.kb_id, updated)
    except GroveError:
        # A read-only database is a supported deployment (a replica serving the
        # API). The descriptor is still correct for this request; only the
        # counter cannot advance, which the log records.
        import logging

        logging.getLogger(__name__).warning(
            "cannot persist the knowledge-base version for %s; "
            "descriptor versions will not advance",
            row.kb_id,
        )
    return version


def _etag(kb_id: str, version: int, digest: str) -> str:
    return f'W/"kb-{kb_id}-v{version}-{digest[:6]}"'


# --- the descriptor -------------------------------------------------------


def build_descriptor(settings: GroveApiSettings, row: IndexRow) -> Descriptor:
    """Assemble the descriptor from live measurements of every leg."""
    collection = semantica_collection_name(row.kb_id)
    graph_name = graph_name_for(collection)
    graph_error: Optional[str] = None
    graph_node_count: Optional[int] = None
    if bool(row.config.get(CONFIG_DELETING)) or bool(
        row.config.get(CONFIG_PROVISIONING)
    ):
        # A kb being provisioned has no allocated legs to measure yet, and one
        # being deleted may already have lost them: measuring would only turn a
        # clean lifecycle state into an upstream error.
        vectors = None
    else:
        vectors = _vector_leg(settings, row)
        # The graph name is NOT the vector collection name: the collection carries an
        # embedding-provider suffix (``kh_index_9951--api-qwen3-embedding-4b``) while
        # the FalkorDB graph is always ``kh_index_{id}`` (see the Semantica index
        # type). Using the collection here made graph_facts look for a graph that
        # never exists, so every knowledge base reported an empty graph leg and a
        # degraded state -- and search refused with 503.
        graph_name = (
            vectors.graph_name if vectors is not None else graph_name_for(collection)
        )
        try:
            graph_node_count = graph_facts(settings, graph_name)
        except GroveError as exc:
            graph_error = exc.message

    state = kb_state(settings, row, vectors, graph_node_count, graph_error)
    created_at, updated_at = kb_timestamps(row)
    ontology_record = current_ontology_version(row.config, updated_at)
    ontology_raw = ontology_record.document if ontology_record else None
    ontology_document = (
        ontology_serializer.normalize_ontology(ontology_raw) if ontology_raw else None
    )
    reranker_tier, rerank_block = _reranker_capability(settings)
    grant_vector_directly = (
        settings.allow_direct_access
        and vectors is not None
        and vectors.backend == "qdrant"
    )
    graph_enabled = graph_node_count is not None and graph_node_count > 0
    # Entity/relation extraction is an additive graph capability: the graph
    # reports the richer shape only when this kb has both the switch and an
    # ontology; chunk-only kbs (including kb4/kb5) keep the old version. The
    # switch is graph_retrieval_enabled, with obie_enabled as the legacy alias.
    entity_graph_capable = resolve_graph_retrieval_enabled(row.config) and (
        ontology_raw is not None
    )
    graph_schema_version = (
        GRAPH_SCHEMA_VERSION_WITH_ENTITIES
        if entity_graph_capable
        else GRAPH_SCHEMA_VERSION
    )

    granted_legs: list[str] = []
    if settings.allow_direct_access:
        if grant_vector_directly:
            granted_legs.append("vector")
        if graph_enabled:
            granted_legs.append("graph")
        if ontology_raw and "rdfxml" in ontology_serializer.available_formats():
            granted_legs.append("ontology")

    ontology_block: dict[str, Any] = {
        "enabled": False,
        "current_version_id": None,
        "version_label": None,
        "definition_url": None,
        "formats": [],
        "class_count": 0,
        "property_count": 0,
        "updated_at": None,
    }
    if ontology_record is not None and ontology_document is not None:
        version_id = ontology_record.version_id
        formats = ontology_serializer.available_formats()
        updated = ontology_record.created_at
        ontology_block = {
            "enabled": True,
            "current_version_id": version_id,
            "version_label": ontology_record.version_label,
            "definition_url": f"/kbs/{row.kb_id}/ontology/versions/{version_id}",
            "formats": formats,
            "class_count": ontology_document.class_count,
            "property_count": ontology_document.property_count,
            "updated_at": _normalize_timestamp(updated) or updated or updated_at,
        }

    modes = list(RETRIEVAL_MODES) if reranker_tier != "degraded" else ["vector"]

    body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kb_id": row.kb_id,
        "name": row.name,
        "description": _description(row),
        "created_at": created_at,
        "updated_at": updated_at,
        "state": state.state,
        "state_reason": state.reason,
        "index_type": _index_type(row),
        "doc_count": doc_count(row.kb_id),
        "embedding": _embedding_block(settings, row),
        "vectors": (
            None
            if vectors is None
            else {
                "backend": vectors.backend,
                "endpoint": vectors.endpoint,
                "collection": vectors.collection,
                "dimension": vectors.dimension,
                "distance": vectors.distance,
                "point_count": vectors.point_count,
            }
        ),
        "graph": {
            "enabled": graph_enabled,
            "backend": "falkordb" if graph_enabled else None,
            "endpoint": (
                {
                    "host": settings.graph_host,
                    "port": settings.graph_port,
                    "tls": False,
                    "username": None,
                }
                if graph_enabled
                else None
            ),
            "graph_name": graph_name if graph_enabled else None,
            "node_label": GRAPH_NODE_LABEL if graph_enabled else None,
            "schema_version": graph_schema_version if graph_enabled else None,
            "node_count": graph_node_count or 0,
        },
        "ontology": ontology_block,
        "retrieval": {
            "modes": modes,
            "default_mode": "vector_rerank" if len(modes) > 1 else "vector",
            "default_top_k": DEFAULT_TOP_K,
            "max_top_k": MAX_TOP_K,
            "max_query_length": MAX_QUERY_LENGTH,
            "rerank": rerank_block,
            "supported_filters": list(SUPPORTED_FILTERS),
        },
        "access": {
            "direct_access_allowed": settings.allow_direct_access,
            "credential": (
                settings.storage_credential_kind
                if settings.allow_direct_access
                else None
            ),
            "granted_legs": granted_legs,
            "notes": _access_notes(vectors, graph_enabled),
        },
    }

    digest = _content_digest(body)
    version = _issue_version(row, digest)
    etag = _etag(row.kb_id, version, digest)
    # `version` and `etag` are in the body per the contract but are deliberately
    # not part of the digested content: a descriptor must not be able to change
    # its own version by being read, only by its content changing.
    body = {**body, "version": version, "etag": etag}
    return Descriptor(
        kb_id=row.kb_id,
        body=_in_spec_order(body),
        index=row,
        vectors=vectors,
        state=state.state,
        state_reason=state.reason,
        version=version,
        etag=etag,
    )


#: Field order of ``KbDescriptor`` in the specification. The response is a JSON
#: object (order is not semantic), but a body that reads in contract order is
#: easier to compare against the spec by eye and in a diff.
_DESCRIPTOR_FIELD_ORDER = (
    "schema_version",
    "kb_id",
    "name",
    "description",
    "created_at",
    "updated_at",
    "version",
    "etag",
    "state",
    "state_reason",
    "index_type",
    "doc_count",
    "embedding",
    "vectors",
    "graph",
    "ontology",
    "retrieval",
    "access",
)


def _in_spec_order(body: dict[str, Any]) -> dict[str, Any]:
    ordered = {name: body[name] for name in _DESCRIPTOR_FIELD_ORDER if name in body}
    ordered.update({name: value for name, value in body.items() if name not in ordered})
    return ordered


def _normalize_timestamp(raw: Any) -> Optional[str]:
    parsed = _parse_timestamp(raw)
    return _isoformat(parsed) if parsed else None


def _description(row: IndexRow) -> Optional[str]:
    """Operator-supplied description: the explicit key first, then the scenario.

    ``grove_description`` being present (even as ``null``) is authoritative, so
    ``PATCH {"description": null}`` really clears the description instead of
    falling back to ``obie_business_scenario``. ``obie_business_scenario`` is
    the closest thing older operators already wrote, so it stands in for a
    description when no explicit key exists.
    """
    if CONFIG_DESCRIPTION in row.config:
        value = row.config.get(CONFIG_DESCRIPTION)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None
    value = row.config.get(CONFIG_BUSINESS_SCENARIO)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _access_notes(vectors: VectorLegFacts | None, graph_enabled: bool) -> str | None:
    if vectors is None:
        return "未找到部署配置的后端上的向量腿，向量检索不可用。"
    if vectors.backend == "faiss":
        return "向量在 Grove 进程内的 faiss 文件里，没有可直连的端点；" "向量检索只能走 Grove 的 /search、/chat。"
    if not graph_enabled:
        return "图腿本库未启用，graph 查询返回空。"
    return None


def summarize(descriptor: Descriptor) -> dict[str, Any]:
    """The ``KbSummary`` projection of a descriptor."""
    body = descriptor.body
    return {
        "kb_id": body["kb_id"],
        "name": body["name"],
        "description": body["description"],
        "state": body["state"],
        "created_at": body["created_at"],
        "updated_at": body["updated_at"],
        "version": body["version"],
    }
