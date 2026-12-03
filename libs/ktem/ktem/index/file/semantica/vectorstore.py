"""SemanticaVectorStore: swap a standard File Collection onto Semantica storage.

Grove P2a r2b. A drop-in ``kotaemon.storages.BaseVectorStore`` that stores
vectors/metadata in Qdrant (Semantica's own vector backend) and mirrors every
chunk into the FalkorDB graph leg (one ``GroveChunk`` node per chunk, MERGE by
``biz_id = {collection}:{file_id}:{chunk_id}``, same discipline as
``pipelines.py``). Point it at a standard ``File Collection`` via
``KH_VECTORSTORE`` (see flowsettings.py) and the official
IndexDocumentPipeline/DocumentRetrievalPipeline keep working unchanged.

Contract traps this implementation must honor (接口清点报告 §1.1):
    - ``query`` returns the fixed triple (matched embeddings, scores, ids),
      strictly aligned; scores are Qdrant cosine similarity (higher = better).
    - The real scope path is ``filters=MetadataFilter(key="file_id", ...,
      operator=IN)`` passed in parallel by ktem's DocumentRetrievalPipeline
      (ktem/index/file/pipelines.py:155-163) -> Qdrant payload filter.
    - ``ids``/``doc_ids`` are exact point-id constraints: mapped to Qdrant
      ``HasIdCondition`` (native support; the default Chroma backend silently
      ignores them).
    - ``mode=MMR`` raises ``NotImplementedError`` (Semantica 0.7.0 has no MMR;
      the default backends treat MMR as a no-op too, so this is a downgrade,
      not a regression). Raw Chroma-syntax ``where`` (prioritize_table) raises
      for the same reason: better loud than silently unfiltered.

Why direct qdrant-client instead of ``semantica.VectorStore(backend="qdrant")``:
its ``search_vectors`` filter only supports scalar ``MatchValue`` (eq) per key
(qdrant_store.py:218-250) - the ``file_id IN (doc_ids)`` scope path is not
expressible - and the backend has no count/drop at all (grep-verified). It also
needs manual ``connect()``/``create_collection()`` calls and applies its own
score normalization. qdrant-client is already a dependency of the app venv
(nothing was installed into the sidecar venv).

The graph leg is best-effort (r2a downgrade behavior): failures print a clear
skip warning and never block the vector operations.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Optional

from llama_index.core.vector_stores.types import (
    FilterCondition,
    FilterOperator,
    MetadataFilter,
    MetadataFilters,
)
from theflow.settings import settings as flowsettings

from kotaemon.storages.vectorstores.base import BaseVectorStore

from .pipelines import (
    MERGE_CHUNK_NODES_QUERY,
    _delete_collection_graph,
    _delete_graph_nodes_for_files,
    _evict_graph_store,
    _get_graph_store,
    _semantica_lock,
)

logger = logging.getLogger(__name__)

# process-wide cache: url -> connected QdrantClient (the client is lazy and
# cheap, but one per process avoids re-handshakes on every access).
_qdrant_clients: dict[str, Any] = {}


class SemanticaVectorStore(BaseVectorStore):
    """kotaemon vectorstore backed by Qdrant + FalkorDB graph mirror.

    The Qdrant collection name is the ``collection_name`` kotaemon passes
    (``index_{id}`` for a standard File Collection), so collections stay
    per-index isolated. The FalkorDB graph name equals the collection name
    (same convention as the Semantica index type's ``kh_index_{id}`` graphs).
    """

    def __init__(
        self,
        collection_name: str,
        url: Optional[str] = None,
        api_key: Optional[str] = None,
    ):
        self._collection_name = collection_name
        self._url = url or str(
            getattr(flowsettings, "KH_SEMANTICA_QDRANT_URL", "http://127.0.0.1:6333")
        )
        self._api_key = api_key

    # -- infrastructure ----------------------------------------------------

    def _client(self):
        from qdrant_client import QdrantClient

        with _semantica_lock:
            client = _qdrant_clients.get(self._url)
            if client is None:
                kwargs: dict[str, Any] = {"url": self._url}
                if self._api_key:
                    kwargs["api_key"] = self._api_key
                client = QdrantClient(**kwargs)
                _qdrant_clients[self._url] = client
            return client

    def _ensure_collection(self, client, dim: int) -> None:
        from qdrant_client import models

        if client.collection_exists(self._collection_name):
            return
        client.create_collection(
            collection_name=self._collection_name,
            vectors_config=models.VectorParams(
                size=dim, distance=models.Distance.COSINE
            ),
        )
        print(
            f"[Semantica] created Qdrant collection {self._collection_name!r} "
            f"(dim={dim}, cosine)"
        )

    # -- BaseVectorStore contract ------------------------------------------

    def add(
        self,
        embeddings: list[list[float]] | list[Any],
        metadatas: Optional[list[dict]] = None,
        ids: Optional[list[str]] = None,
    ) -> list[str]:
        from qdrant_client import models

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
        client = self._client()
        self._ensure_collection(client, len(vectors[0]))
        points = [
            models.PointStruct(
                id=point_id, vector=vector, payload=_clean_metadata(meta)
            )
            for point_id, vector, meta in zip(point_ids, vectors, metas)
        ]
        client.upsert(collection_name=self._collection_name, points=points)
        self._mirror_chunks_to_graph(point_ids, metas, texts)
        return point_ids

    def delete(self, ids: list[str], **kwargs):
        """Delete points by id, then DETACH DELETE the owning files' graph nodes.

        file_ids are resolved from the point payloads *before* deletion (the
        rows are gone afterwards). Like the ktem delete paths, this assumes
        whole-file deletion (all chunks of a file go together).
        """
        from qdrant_client import models

        if not ids:
            return
        client = self._client()
        file_ids: list[str] = []
        try:
            records = client.retrieve(
                collection_name=self._collection_name,
                ids=list(ids),
                with_payload=True,
                with_vectors=False,
            )
            for record in records:
                file_id = (record.payload or {}).get("file_id")
                if file_id and file_id not in file_ids:
                    file_ids.append(str(file_id))
        except Exception as exc:  # noqa: BLE001 - graph cleanup must not block
            logger.warning("could not resolve file_ids before deletion: %s", exc)
        client.delete(
            collection_name=self._collection_name,
            points_selector=models.PointIdsList(points=[str(x) for x in ids]),
        )
        print(f"[Semantica] deleted {len(ids)} vectors from Qdrant")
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
        ids: Optional[list[str]] = None,
        **kwargs,
    ) -> tuple[list[list[float]], list[float], list[str]]:
        from qdrant_client import models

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

        must: list[Any] = []
        point_ids, seen = [], set()
        for x in list(ids or []) + list(kwargs.get("doc_ids") or []):
            x = str(x)
            if x not in seen:
                seen.add(x)
                point_ids.append(x)
        if point_ids:
            must.append(models.HasIdCondition(has_id=point_ids))
        payload_conditions = self._payload_conditions(kwargs.get("filters"))
        if payload_conditions:
            must.extend(payload_conditions)

        client = self._client()
        if not client.collection_exists(self._collection_name):
            return [], [], []
        response = client.query_points(
            collection_name=self._collection_name,
            query=list(embedding),
            limit=top_k,
            query_filter=models.Filter(must=must) if must else None,
            with_payload=True,
            with_vectors=True,
        )
        vectors: list[list[float]] = []
        scores: list[float] = []
        out_ids: list[str] = []
        for point in response.points:
            out_ids.append(str(point.id))
            scores.append(float(point.score))
            vectors.append(list(point.vector) if point.vector is not None else [])
        return vectors, scores, out_ids

    def drop(self):
        """Drop the Qdrant collection and the per-collection FalkorDB graph.

        The graph name equals the collection name and only GroveChunk nodes
        are written to it, so the collection-scoped delete (plus the backend
        shell removal inside ``_delete_collection_graph``) is the drop.
        """
        client = self._client()
        try:
            client.delete_collection(self._collection_name)
            print(f"[Semantica] dropped Qdrant collection {self._collection_name!r}")
        except Exception as exc:  # noqa: BLE001 - missing collection is fine
            logger.warning("Qdrant collection drop skipped: %s", exc)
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
        """Qdrant point count (the semantica qdrant facade has no count)."""
        client = self._client()
        if not client.collection_exists(self._collection_name):
            return 0
        return int(
            client.count(collection_name=self._collection_name, exact=True).count
        )

    # -- helpers -------------------------------------------------------------

    def _payload_conditions(self, filters: Any) -> list[Any]:
        """Convert kotaemon/llama-index metadata filters to Qdrant conditions.

        Supports the scope path actually used by ktem (``file_id IN``) plus
        EQ; anything else fails loudly instead of filtering silently wrong.
        A single-element list is returned flat (AND/OR is then irrelevant);
        OR groups are nested as a ``should`` sub-filter.
        """
        from qdrant_client import models

        if filters is None:
            return []
        if isinstance(filters, MetadataFilter):
            items, condition = [filters], None
        elif isinstance(filters, MetadataFilters):
            items, condition = list(filters.filters or []), filters.condition
        else:
            raise NotImplementedError(
                f"Unsupported filter type {type(filters).__name__} for "
                "SemanticaVectorStore"
            )
        conditions: list[Any] = []
        for filter_ in items:
            value = filter_.value
            if filter_.operator == FilterOperator.IN:
                values = value if isinstance(value, list) else [value]
                conditions.append(
                    models.FieldCondition(
                        key=filter_.key, match=models.MatchAny(any=values)
                    )
                )
            elif filter_.operator == FilterOperator.EQ:
                conditions.append(
                    models.FieldCondition(
                        key=filter_.key, match=models.MatchValue(value=value)
                    )
                )
            else:
                raise NotImplementedError(
                    f"MetadataFilter operator {filter_.operator!r} on "
                    f"{filter_.key!r} is not supported by SemanticaVectorStore "
                    "(supported: IN, EQ)"
                )
        if len(conditions) > 1 and condition == FilterCondition.OR:
            return [models.Filter(should=conditions)]
        return conditions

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
    """Keep only Qdrant-legal payload values (scalars); stringify the rest."""
    cleaned: dict[str, Any] = {}
    for key, value in (meta or {}).items():
        if value is None or isinstance(value, (str, bool, int, float)):
            cleaned[key] = value
        else:
            cleaned[key] = json.dumps(value, ensure_ascii=False, default=str)
    return cleaned
