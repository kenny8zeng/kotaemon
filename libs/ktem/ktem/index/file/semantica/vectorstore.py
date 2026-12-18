"""SemanticaVectorStore: swap a standard File Collection onto Semantica storage.

Grove P2a r2b, thinned to the shared adapter. A drop-in
``kotaemon.storages.BaseVectorStore`` whose vector leg is the deployment's
semantica ``VectorStore`` for this collection, built by
``vector_backend.build_vector_store`` (``GROVE_VECTOR_BACKEND`` /
``KH_SEMANTICA_QDRANT_URL``; docs/VECTOR_BACKEND.md §1-§3) — never a backend
client of our own. Every chunk is also mirrored into the FalkorDB graph leg
(one ``GroveChunk`` node per chunk, MERGE by
``biz_id = {collection}:{file_id}:{chunk_id}``, same discipline as
``pipelines.py``). Point it at a standard ``File Collection`` via
``KH_VECTORSTORE`` (see flowsettings.py) and the official
IndexDocumentPipeline/DocumentRetrievalPipeline keep working unchanged.

Contract traps this implementation must honor (接口清点报告 §1.1):
    - ``query`` returns the fixed triple (matched embeddings, scores, ids),
      strictly aligned; scores are the semantica backend's similarity scores
      (higher = better).
    - ``ids`` / ``doc_ids`` and ``filters`` (``MetadataFilter`` key IN / EQ,
      metadata field ``file_id`` / ``chunk_id``) are scope constraints. The
      semantica search surface accepts no set-membership filter, so scopes are
      applied *after* an over-recalled search (docs/VECTOR_BACKEND.md §3):
      recall more than ``top_k``, keep matching hits, stop as soon as enough
      matches exist or the backend returned everything it has.
    - ``mode=MMR`` raises ``NotImplementedError`` (Semantica 0.7.0 has no MMR;
      the default backends treat MMR as a no-op too, so this is a downgrade,
      not a regression). Raw Chroma-syntax ``where`` (prioritize_table) raises
      for the same reason: better loud than silently unfiltered.

The deployment's vector backend has no drop/delete_collection and, on some
backends, no count (docs/VECTOR_BACKEND.md §3 patches): ``count`` falls back to
the backend store's own stats and then to enumerating stored ids, and ``drop``
deletes every stored id through ``delete_vectors``.

The graph leg is best-effort (r2a downgrade behavior): failures print a clear
skip warning and never block the vector operations.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from typing import Any

from llama_index.core.vector_stores.types import (
    FilterCondition,
    FilterOperator,
    MetadataFilter,
    MetadataFilters,
)

from kotaemon.storages.vectorstores.base import BaseVectorStore

from .pipelines import (
    MERGE_CHUNK_NODES_QUERY,
    _delete_collection_graph,
    _delete_graph_nodes_for_files,
    _evict_graph_store,
    _get_graph_store,
    _semantica_lock,
)
from .vector_backend import build_vector_store

logger = logging.getLogger(__name__)

#: Over-recall factor / floor of a scope-filtered query: the first search asks
#: for at least this much before post-filtering down to ``top_k``.
_RECALL_MULTIPLIER = 4
_RECALL_FLOOR = 64

#: ``drop`` deletes through ``delete_vectors`` in batches of this size.
_DELETE_BATCH = 512


class SemanticaVectorStore(BaseVectorStore):
    """kotaemon vectorstore backed by the deployment's semantica VectorStore.

    The collection name is the ``collection_name`` kotaemon passes
    (``index_{id}`` for a standard File Collection), so collections stay
    per-index isolated. The FalkorDB graph name equals the collection name
    (same convention as the Semantica index type's ``kh_index_{id}`` graphs).
    """

    def __init__(
        self,
        collection_name: str,
        dimension: int | None = None,
        embedder: Any = None,
    ):
        self._collection_name = collection_name
        self._dimension = dimension
        self._embedder = embedder
        self._vector_store: Any = None
        self._built_dimension: int | None = None
        self._build_lock = threading.Lock()

    # -- infrastructure ----------------------------------------------------

    def _store(self, dimension: int | None = None):
        """The semantica ``VectorStore`` of this collection (built lazily).

        Building is deferred to the first operation because kotaemon creates
        the vectorstore with the collection name only: the embedding model's
        real output dimension is whatever ``add`` / ``query`` passes in (never
        a template default, docs/VECTOR_BACKEND.md §2). A store first built by
        a dimension-less read is rebuilt once a real dimension shows up, so
        backends that size their index at construction never keep a 0-dim one.
        """
        resolved = dimension or self._dimension or 0
        with self._build_lock:
            if self._vector_store is None or (
                self._built_dimension == 0 and resolved > 0
            ):
                self._vector_store = build_vector_store(
                    collection_name=self._collection_name,
                    dimension=resolved,
                    embedder=self._embedder,
                )
                self._built_dimension = resolved
            return self._vector_store

    # -- BaseVectorStore contract ------------------------------------------

    def add(
        self,
        embeddings: list[list[float]] | list[Any],
        metadatas: list[dict] | None = None,
        ids: list[str] | None = None,
    ) -> list[str]:
        vectors: list[list[float]] = []
        metas: list[dict] = []
        texts: list[str] = []
        for i, item in enumerate(embeddings):
            if isinstance(item, (list, tuple)):
                vectors.append(list(item))
                meta = dict(metadatas[i]) if metadatas and i < len(metadatas) else {}
                texts.append(str(meta.get("text", "")))
            else:
                # DocumentWithEmbedding: kotaemon's VectorIndexing.add_to_vectorstore
                # passes ids but no metadatas - metadata rides on the document.
                vectors.append(list(item.embedding))
                meta = dict(getattr(item, "metadata", None) or {})
                texts.append(str(getattr(item, "text", "") or meta.get("text", "")))
            metas.append(meta)
        if not vectors:
            return []

        point_ids = (
            [str(x) for x in ids]
            if ids is not None
            else [str(uuid.uuid4()) for _ in vectors]
        )
        # ``ids`` rides store_vectors' options into the backend store, whose
        # adapters store the vectors under these ids, so the ledger ids
        # kotaemon records stay the ids the backend actually stores.
        self._store(len(vectors[0])).store_vectors(
            vectors,
            metadata=[_clean_metadata(meta) for meta in metas],
            ids=point_ids,
        )
        self._mirror_chunks_to_graph(point_ids, metas, texts)
        return point_ids

    def delete(self, ids: list[str], **kwargs):
        """Delete vectors by id, then DETACH DELETE the owning files' graph nodes.

        file_ids are resolved from the vector metadata *before* deletion (the
        rows are gone afterwards). Like the ktem delete paths, this assumes
        whole-file deletion (all chunks of a file go together).
        """
        if not ids:
            return
        store = self._store()
        point_ids = [str(x) for x in ids]
        file_ids = _file_ids_of(store, point_ids)
        store.delete_vectors(point_ids)
        print(f"[Semantica] deleted {len(point_ids)} vectors from the backend")
        if file_ids:
            try:
                with _semantica_lock:
                    counts = _delete_graph_nodes_for_files(
                        self._collection_name, file_ids
                    )
                for file_id, count in counts.items():
                    print(
                        f"[Semantica] graph leg: deleted {count} chunk nodes "
                        f"for file {file_id}"
                    )
            except Exception as exc:  # noqa: BLE001 - graph leg must not block
                _evict_graph_store(self._collection_name)
                print(
                    "[Semantica] graph cleanup skipped: FalkorDB unavailable "
                    f"({exc})"
                )

    def query(
        self,
        embedding: list[float],
        top_k: int = 1,
        ids: list[str] | None = None,
        **kwargs,
    ) -> tuple[list[list[float]], list[float], list[str]]:
        mode = kwargs.get("mode")
        if mode is not None and str(getattr(mode, "value", mode)).upper() == "MMR":
            raise NotImplementedError(
                "SemanticaVectorStore does not implement MMR (Semantica 0.7.0 "
                "has no MMR; keep the MMR switch off for collections on this "
                "store)."
            )
        if kwargs.get("where"):
            raise NotImplementedError(
                "SemanticaVectorStore does not support raw Chroma-syntax "
                "'where' (prioritize_table); keep the switch off for "
                "collections on this store."
            )

        scope_ids, scope_filter = _compile_scope(ids, kwargs)

        # numpy array: the semantica search surface calls query_vector.tolist()
        import numpy as np

        query_vector = np.asarray(embedding, dtype=np.float32)
        store = self._store(len(embedding))
        limit = top_k
        if scope_ids or scope_filter is not None:
            limit = max(top_k * _RECALL_MULTIPLIER, _RECALL_FLOOR)
        matched: list[dict] = []
        while True:
            raw = list(store.search_vectors(query_vector=query_vector, k=limit) or [])
            matched = [
                hit
                for hit in raw
                if _hit_in_scope(hit, scope_ids, scope_filter)
            ]
            # Fewer hits than asked for means the backend had nothing left to
            # recall, so another (larger) search cannot add matches either.
            if len(matched) >= top_k or len(raw) < limit:
                break
            limit *= 2

        vectors: list[list[float]] = []
        scores: list[float] = []
        out_ids: list[str] = []
        for hit in matched[:top_k]:
            hit_id = str(hit.get("id"))
            vector = hit.get("vector")
            if vector is None:
                vector = store.get_vector(hit_id)
            out_ids.append(hit_id)
            scores.append(float(hit.get("score", 0.0)))
            vectors.append([float(x) for x in vector] if vector is not None else [])
        return vectors, scores, out_ids

    def drop(self):
        """Delete every stored vector, then the per-collection FalkorDB graph.

        The backend has no drop/delete_collection (docs/VECTOR_BACKEND.md §3):
        the deletion is "every known id through delete_vectors". The ids are
        enumerated from the store itself (``iter_vectors`` is the semantica
        enumeration surface); the collection shell stays, empty. The graph
        name equals the collection name and only GroveChunk nodes are written
        to it, so the collection-scoped delete (plus the backend shell removal
        inside ``_delete_collection_graph``) is the graph drop.
        """
        store = self._store()
        vector_ids: list[str] = []
        try:
            vector_ids = [
                str(item["id"])
                for item in store.iter_vectors()
                if item.get("id") is not None
            ]
        except Exception as exc:  # noqa: BLE001 - empty/absent store is fine
            logger.info(
                "no vector ids enumerated for %s: %s", self._collection_name, exc
            )
        for start in range(0, len(vector_ids), _DELETE_BATCH):
            store.delete_vectors(vector_ids[start : start + _DELETE_BATCH])
        print(
            f"[Semantica] drop deleted {len(vector_ids)} vectors from "
            f"{self._collection_name!r} via the backend"
        )
        try:
            with _semantica_lock:
                deleted = _delete_collection_graph(self._collection_name)
            print(
                f"[Semantica] dropped FalkorDB graph {self._collection_name!r} "
                f"({deleted} chunk nodes)"
            )
        except Exception as exc:  # noqa: BLE001 - graph leg must not block
            _evict_graph_store(self._collection_name)
            print(f"[Semantica] graph drop skipped: FalkorDB unavailable ({exc})")

    def count(self) -> int:
        """Number of stored vectors, from whatever fact the backend exposes.

        ``VectorStore.count()`` raises ``NotImplementedError`` on backends
        without the capability (docs/VECTOR_BACKEND.md §3), so: the store's own
        count first, then the backend store's ``get_stats`` point count, then
        enumerating the stored ids. A collection that cannot be enumerated at
        all (never written, or missing) holds no vectors we know of: 0.
        """
        store = self._store()
        try:
            return int(store.count())
        except NotImplementedError:
            pass
        stats_count = _stats_point_count(store)
        if stats_count is not None:
            return stats_count
        try:
            return sum(1 for _ in store.iter_vectors())
        except Exception as exc:  # noqa: BLE001 - missing collection holds none
            logger.warning(
                "vector count unavailable for %s: %s", self._collection_name, exc
            )
            return 0

    # -- helpers -------------------------------------------------------------

    def _mirror_chunks_to_graph(
        self, point_ids: list[str], metas: list[dict], texts: list[str]
    ) -> None:
        """MERGE one GroveChunk node per chunk with a file_id payload (best effort)."""
        rows = []
        for point_id, meta, text in zip(point_ids, metas, texts):
            file_id = meta.get("file_id")
            if not file_id:
                continue
            rows.append(
                {
                    "biz_id": f"{self._collection_name}:{file_id}:{point_id}",
                    "text": text,
                    "file_id": file_id,
                    "file_name": str(meta.get("file_name", "")),
                    "page_label": str(meta.get("page_label", "")),
                    "collection": self._collection_name,
                }
            )
        if not rows:
            return
        try:
            with _semantica_lock:
                store = _get_graph_store(self._collection_name)
                store.execute_query(MERGE_CHUNK_NODES_QUERY, {"rows": rows})
            print(
                f"[Semantica] graph mirror: merged {len(rows)} chunk nodes "
                "into FalkorDB"
            )
        except Exception as exc:  # noqa: BLE001 - graph leg must not block
            _evict_graph_store(self._collection_name)
            print(
                "[Semantica] graph mirror skipped: FalkorDB unavailable "
                f"({exc}); vector leg remains usable"
            )


def _clean_metadata(meta: dict) -> dict:
    """Keep only scalar payload values (backend-portable); stringify the rest."""
    cleaned: dict[str, Any] = {}
    for key, value in (meta or {}).items():
        if value is None or isinstance(value, (str, bool, int, float)):
            cleaned[key] = value
        else:
            cleaned[key] = json.dumps(value, ensure_ascii=False, default=str)
    return cleaned


def _file_ids_of(store: Any, vector_ids: list[str]) -> list[str]:
    """file_ids owning the given vector ids, read from their metadata.

    Must run before the vectors are deleted (their rows are gone afterwards).
    A metadata lookup failure must not make stored files undeletable.
    """
    file_ids: list[str] = []
    for vector_id in vector_ids:
        try:
            metadata = store.get_metadata(vector_id) or {}
        except Exception as exc:  # noqa: BLE001 - graph cleanup must not block
            logger.warning("could not read metadata of %s: %s", vector_id, exc)
            continue
        file_id = metadata.get("file_id")
        if file_id and str(file_id) not in file_ids:
            file_ids.append(str(file_id))
    return file_ids


def _stats_point_count(store: Any) -> int | None:
    """Point count reported by the backend store's own stats, when it has one."""
    get_stats = getattr(getattr(store, "_backend_store", None), "get_stats", None)
    if not callable(get_stats):
        return None
    try:
        stats = get_stats()
    except Exception:  # noqa: BLE001 - fall through to enumerating the ids
        return None
    if not isinstance(stats, dict):
        return None
    for key in ("points_count", "vectors_count"):
        value = stats.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _compile_scope(
    ids: list[str] | None, kwargs: dict
) -> tuple[set[str], tuple[str, list[tuple[str, str, Any]]] | None]:
    """Turn the query's scope arguments into (id set, compiled metadata filter).

    ``ids`` / ``doc_ids`` are exact chunk-id constraints (matched on the hit id
    or its ``chunk_id`` metadata). Metadata filters support the ``file_id`` /
    ``chunk_id`` IN and EQ operators ktem sends; anything else fails loudly
    instead of filtering silently wrong.
    """
    scope_ids = {
        str(x)
        for x in list(ids or []) + list(kwargs.get("doc_ids") or [])
        if x is not None
    }
    filters = kwargs.get("filters")
    if filters is None:
        return scope_ids, None
    if isinstance(filters, MetadataFilter):
        entries: list[Any] = [filters]
        condition = FilterCondition.AND
    elif isinstance(filters, MetadataFilters):
        entries = list(filters.filters or [])
        condition = filters.condition or FilterCondition.AND
    else:
        raise NotImplementedError(
            f"Unsupported filter type {type(filters).__name__} for "
            "SemanticaVectorStore"
        )
    specs: list[tuple[str, str, Any]] = []
    for filter_ in entries:
        if not isinstance(filter_, MetadataFilter):
            raise NotImplementedError(
                f"Unsupported filter entry {type(filter_).__name__} for "
                "SemanticaVectorStore"
            )
        value = filter_.value
        if filter_.operator == FilterOperator.IN:
            values = value if isinstance(value, list) else [value]
            specs.append((filter_.key, "in", list(values)))
        elif filter_.operator == FilterOperator.EQ:
            specs.append((filter_.key, "eq", value))
        else:
            raise NotImplementedError(
                f"MetadataFilter operator {filter_.operator!r} on "
                f"{filter_.key!r} is not supported by SemanticaVectorStore "
                "(supported: IN, EQ)"
            )
    if not specs:
        return scope_ids, None
    return scope_ids, ("or" if condition == FilterCondition.OR else "and", specs)


def _hit_in_scope(
    hit: dict,
    scope_ids: set[str],
    scope_filter: tuple[str, list[tuple[str, str, Any]]] | None,
) -> bool:
    """Whether one search hit satisfies the id scope and the metadata filter."""
    metadata = hit.get("metadata") or {}
    if scope_ids:
        chunk_id = metadata.get("chunk_id")
        hit_ids = {str(hit.get("id"))}
        if chunk_id is not None:
            hit_ids.add(str(chunk_id))
        if not (hit_ids & scope_ids):
            return False
    if scope_filter is not None:
        condition, specs = scope_filter
        matches = [_condition_matches(metadata, spec) for spec in specs]
        if condition == "or":
            return any(matches)
        return all(matches)
    return True


def _condition_matches(metadata: dict, spec: tuple[str, str, Any]) -> bool:
    key, operator, expected = spec
    actual = metadata.get(key)
    if operator == "in":
        return actual in expected
    return actual == expected
