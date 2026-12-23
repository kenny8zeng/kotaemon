"""Semantica-backed indexing/retrieval pipelines (Grove P1a PoC).

Pattern sources inside ktem:
    - ``../knet/``           external REST backend precedent
                             (IndexDocumentPipeline subclass, collection_name, VS=None)
    - ``../graph/pipelines.py``  VS=None precedent

Architecture (fixed by the P1a direction, do not re-architect):
    - Indexing reuses the parent file parsing + chunking + Source/Index tables. Chunks
      are written to two legs:
        a) in-process Semantica library vector leg: the embedder selected by
           ``KH_GROVE_EMBEDDING_PROVIDER`` -- local sentence-transformers
           BAAI/bge-small-zh-v1.5 (512-dim, default) or the configured
           OpenAI-compatible /embeddings endpoint (see api_models.py) -- +
           VectorStore for the deployment backend (GROVE_VECTOR_BACKEND, see
           vector_backend.py): qdrant in the per-index collection kh_index_{id},
           or faiss persisted under
           ``KH_USER_DATA_DIR/semantica/<collection>[-<provider>-<model>]``;
        b) library-form FalkorDB graph leg (P2a r2a): one ``GroveChunk`` node per
           chunk, MERGEd by ``biz_id = {collection}:{file_id}:{chunk_id}`` via
           ``GraphStore(backend="falkordb")`` execute_query. The REST import
           (POST /api/import) is no longer used for indexing (governance face
           only, see client.py).
    - Retrieval uses ONLY the in-process vector leg. The REST/keyword search path is
      broken for Chinese (P0 probe: hit@1=0.05) and is intentionally not wired.
    - The kotaemon vectorstore (obj.VS) is disabled for this index type (VS=None),
      the docstore leg is kept unchanged.
"""

import json
import logging
import os
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Optional

from ktem.db.models import engine
from sqlalchemy import select
from sqlalchemy.orm import Session
from theflow.settings import settings as flowsettings

from kotaemon.base import RetrievedDocument

from ..pipelines import BaseFileIndexRetriever, IndexDocumentPipeline, IndexPipeline
from .api_models import (
    GroveApiError,
    OpenAICompatibleEmbedder,
    OpenAICompatibleReranker,
    embedding_api_config,
    grove_embedding_provider,
    rerank_api_config,
)
from .logging import log_event, new_request_id
from .obie.extractor import obi_model_config
from .obie.runner import ObieChunk, run_extraction
from .reranker_assets import (
    SEMANTICA_RERANKER_MODEL,
    SEMANTICA_RERANKER_ONNX_FILENAME,
    hf_snapshot_dir,
    onnx_artifact_path,
    reranker_state,
)
from .syspath import ensure_semantica_importable
from .vector_backend import build_vector_store, vector_backend_name

# Make the sidecar venv importable as soon as this index type is loaded. Cheap
# (sys.path append); the semantica import itself stays lazy in the helpers below.
ensure_semantica_importable()

logger = logging.getLogger(__name__)

#: Local embedding model for the vector leg (P0 probe validated model, 512-dim).
#: Only used when KH_GROVE_EMBEDDING_PROVIDER is "local" (the default); the
#: "api" mode embeds through the configured OpenAI-compatible endpoint instead
#: and its dimension is detected from the first response (api_models.py).
SEMANTICA_EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
SEMANTICA_EMBEDDING_DIM = 512

#: Text of the one-shot embedder probe run before any chunk is indexed or any
#: query is scored. Its content is irrelevant; it only proves that a real model
#: answers, with the dimension the faiss index is configured for.
EMBEDDING_PROBE_TEXT = "Grove embedding probe"


class GroveEmbeddingError(RuntimeError):
    """The vector leg has no usable embedding model (random vectors blocked)."""


#: Safety net against L2-heavy candidates when filtering by file_id after search.
SEARCH_CANDIDATE_MULTIPLIER = 10
SEARCH_CANDIDATE_MIN = 50
SEARCH_CANDIDATE_MAX = 200

#: Local cross-encoder for Chinese reranking (P1b). bge-reranker-base is a
#: bert-base cross-encoder. P2b r4 latency tuning (eval_semantica_reranker.py
#: --matrix sweep + ONNX scorer bench): truncation 256 and pool >=16 are
#: the quality floor (hit@1 0.733; 192/128 or pool 12 all drop below 0.70),
#: torch threads showed no win. The p50<=1s gate is only met by the ONNX Runtime
#: fp32 backend (same ranking as torch, ~1.8x faster) with pool 16. int8 dynamic
#: quantization was tried and rejected: 3.9x faster but hit@1 0.667 < 0.70.
#: The model name and ONNX filename live in reranker_assets.py because the
#: healthcheck needs them without importing this module.
SEMANTICA_RERANKER_MAX_LENGTH = 256
RERANK_POOL_SIZE = 16
SEMANTICA_RERANK_NUM_THREADS = 0

#: Reranker backend default (overridable with KH_SEMANTICA_RERANKER_BACKEND):
#:     "onnx"  fp32 ONNX export of the local weights via ONNX Runtime (already a
#:             dependency of the app venv via fastembed).
#:     "torch" the local sentence-transformers CrossEncoder directly.
#:     "api"   the customer OpenAI-compatible /rerank endpoint (KH_GROVE_RERANK_*
#:             settings).
#: Unlike the embedding model, the reranker is a soft dependency: when no local
#: weights and no API are configured, reranking is skipped with a warning and a
#: ``rerank.degraded`` event, and retrieval keeps the vector order.
SEMANTICA_RERANKER_BACKEND = "onnx"

#: FalkorDB graph leg (P2a r2a). MERGE discipline (P2a probe d): FalkorDB
#: CREATE duplicates nodes on re-import and delete_node succeeds silently on
#: missing ids, so every chunk-node write is MERGE-on-biz_id and every bulk
#: delete goes through execute_query with a RETURN count for verification.
#: Batching is one UNWIND statement (~1ms/100 nodes), not facade loops.
SEMANTICA_GRAPH_LABEL = "GroveChunk"
MERGE_CHUNK_NODES_QUERY = f"""
UNWIND $rows AS row
MERGE (n:{SEMANTICA_GRAPH_LABEL} {{biz_id: row.biz_id}})
ON CREATE SET n.text = row.text, n.file_id = row.file_id,
              n.file_name = row.file_name, n.page_label = row.page_label,
              n.collection = row.collection
ON MATCH SET n.text = row.text, n.file_id = row.file_id,
             n.file_name = row.file_name, n.page_label = row.page_label,
             n.collection = row.collection
"""
DELETE_FILE_GRAPH_NODES_QUERY = f"""
MATCH (n:{SEMANTICA_GRAPH_LABEL}) WHERE n.file_id=$fid AND n.collection=$c
DETACH DELETE n RETURN count(n)
"""
DELETE_COLLECTION_GRAPH_NODES_QUERY = f"""
MATCH (n:{SEMANTICA_GRAPH_LABEL}) WHERE n.collection=$c
DETACH DELETE n RETURN count(n)
"""
COUNT_COLLECTION_GRAPH_NODES_QUERY = f"""
MATCH (n:{SEMANTICA_GRAPH_LABEL}) WHERE n.collection=$c
RETURN count(n)
"""

# Reentrant: handle_chunks_vectorstore/delete_file hold it across a
# _get_vector_store call, which itself acquires it.
_semantica_lock = threading.RLock()
# process-wide cache: (backend, collection) -> loaded VectorStore (embeds its
# EmbeddingGenerator). Without it every call would reload the model (~8s).
_semantica_stores: dict[tuple[str, str], Any] = {}
# store keys whose embedder passed the probe in this process, so the index and
# retrieval entry points verify once instead of once per file / per query.
_semantica_verified_stores: set[tuple[str, str]] = set()
# process-wide cache: (model name, max_length, backend) -> loaded reranker
# (model load ~10s). max_length is part of the key because it is fixed at
# construction. The api backend has no max_length, so it caches under 0.
_rerankers: dict[tuple[str, int, str], Any] = {}
# process-wide cache: (host, port, graph) -> connected FalkorDB GraphStore.
_semantica_graphs: dict[tuple[str, int, str], Any] = {}
# graphs whose GroveChunk.biz_id index was already ensured in this process.
_semantica_graphs_indexed: set[tuple[str, int, str]] = set()


def get_semantica_url() -> str:
    return getattr(flowsettings, "KH_SEMANTICA_URL", "http://127.0.0.1:8000")


def get_semantica_graph_endpoint() -> tuple[str, int]:
    """FalkorDB target instance (KH_SEMANTICA_GRAPH_HOST/PORT in flowsettings)."""
    host = getattr(flowsettings, "KH_SEMANTICA_GRAPH_HOST", "127.0.0.1")
    port = int(getattr(flowsettings, "KH_SEMANTICA_GRAPH_PORT", 6379))
    return str(host), port


def semantica_reranker_backend() -> str:
    """Configured reranker backend (KH_SEMANTICA_RERANKER_BACKEND)."""
    configured = str(
        getattr(flowsettings, "KH_SEMANTICA_RERANKER_BACKEND", "") or ""
    ).strip()
    return configured.lower() or SEMANTICA_RERANKER_BACKEND


def semantica_store_dir(collection_name: str) -> str:
    """Per-index on-disk location of the semantica faiss store.

    The local provider keeps the historical path ``semantica/<collection>`` so
    existing stores stay loadable. The "api" provider appends the model name
    (``semantica/<collection>--api-<model>``): vectors from two embedding
    models are not comparable, and a model swap must not read the other one's
    faiss index.
    """
    user_data_dir = (
        getattr(flowsettings, "KH_USER_DATA_DIR", None)
        or Path(getattr(flowsettings, "KH_APP_DATA_DIR", ".")) / "user_data"
    )
    # A caller may pass the collection name with the provider suffix already
    # applied (the API's descriptor reports ``vectors.collection`` in that form).
    # Appending a second suffix produced ``...--api-<model>--api-<model>``, which
    # opened a brand-new empty store on every read: no vectors, and the default
    # embedder tried to load instead of the configured one.
    if "--" in collection_name:
        return str(Path(user_data_dir) / "semantica" / collection_name)
    base = Path(user_data_dir) / "semantica" / collection_name
    provider = grove_embedding_provider()
    if provider == "local":
        return str(base)
    model = str(getattr(flowsettings, "KH_GROVE_EMBEDDING_MODEL", "") or "")
    suffix = "".join(ch if ch.isalnum() or ch in "-._" else "_" for ch in model)
    return f"{base}--{provider}-{suffix}"


def _embedding_error(reason: str) -> GroveEmbeddingError:
    """Guard error naming the blocked fallback and the settings to check."""
    return GroveEmbeddingError(
        "embedding 模型不可用，已阻断随机向量兜底；请检查模型缓存 / HF_HOME / "
        f"API 配置 (provider={grove_embedding_provider()}, {reason})"
    )


def _embedding_fallback_reason(embedder: Any) -> Optional[str]:
    """Why ``embedder`` would emit non-semantic vectors, or None when healthy.

    semantica's ``TextEmbedder`` reports the model that is actually active via
    ``get_method()``: it returns "fallback" once the sentence-transformers
    load failed, and the embedder then produces SHA-256 hash vectors instead of
    semantic ones. Embedders without that method (the API adapter) are judged by
    the probe vector alone.
    """
    get_method = getattr(embedder, "get_text_method", None)
    if not callable(get_method):
        return None
    try:
        method = str(get_method() or "")
    except Exception as exc:  # noqa: BLE001 - unreadable state is not proof
        return f"active embedding method is unreadable: {exc!r}"
    if method.lower() in ("", "fallback"):
        return f"active embedding method is {method or 'unknown'!r}"
    return None


def verify_embedder(embedder: Any, dimension: int) -> int:
    """Probe ``embedder`` once and refuse anything but real model vectors.

    semantica degrades silently in two places: the text embedder switches to
    hash vectors when the model cannot be loaded, and ``VectorStore.embed``
    substitutes random vectors when the embedder raises. Either way the index
    builds and the UI stays green while retrieval returns noise — the failure
    only shows up as a faiss dimension assert when the two dimensions happen to
    differ. Grove therefore probes before indexing or querying: a fallback
    method flag, a probe that raises, or a probe vector of the wrong length for
    the faiss index is a hard error. Returns ``dimension`` for chaining.
    """
    reason = _embedding_fallback_reason(embedder)
    if reason is None:
        try:
            probe = embedder.generate_embeddings(EMBEDDING_PROBE_TEXT)
        except Exception as exc:  # noqa: BLE001 - any failure means no model
            raise _embedding_error(f"probe embedding failed: {exc!r}") from exc
        got = len(probe) if hasattr(probe, "__len__") else 0
        if got != dimension:
            reason = f"probe embedding is {got}-dim but the index is {dimension}-dim"
    if reason is not None:
        raise _embedding_error(reason)
    return dimension


def _build_embedder():
    """Embedder + output dimension for the configured embedding provider.

    "local" (default) is the fixed bge-small-zh sentence-transformers model
    (512-dim, backward compatible). "api" is the configured OpenAI-compatible
    /embeddings endpoint; its dimension is read from one probe response because
    it is not part of the model name.

    Neither provider is trusted here: semantica reports a failed model load only
    through its active method, so every embedder that is going to emit vectors
    must pass :func:`verify_embedder` first — done by
    :func:`_verified_vector_store`, which the indexing and retrieval legs use.
    """
    provider = grove_embedding_provider()
    if provider == "local":
        from semantica.embeddings import EmbeddingGenerator

        # Configured through the constructor, not set_text_model(): the default
        # constructor first tries FastEmbed's bge-small-en-v1.5, which costs
        # ~39s of download retries in an offline container before the
        # sentence-transformers model is even attempted.
        generator = EmbeddingGenerator(
            config={
                "text": {
                    "method": "sentence_transformers",
                    "model_name": SEMANTICA_EMBEDDING_MODEL,
                }
            }
        )
        return generator, SEMANTICA_EMBEDDING_DIM
    if provider == "api":
        config = embedding_api_config()
        embedder = OpenAICompatibleEmbedder(
            config.base_url, config.api_key, config.model
        )
        return embedder, embedder.dimension
    raise GroveApiError(
        f"unknown KH_GROVE_EMBEDDING_PROVIDER {provider!r} (expected local or api)"
    )


def _persisted_embedding_dimension(store_path: str) -> Optional[int]:
    """Dimension of the vectors already saved in ``store_path``, or None."""
    path = Path(store_path) / "store_data.json"
    if not path.is_file():
        return None
    try:
        return int(json.loads(path.read_text(encoding="utf-8")).get("dimension"))
    except (OSError, ValueError, TypeError):
        return None


def _require_embedder_success(vector_store: Any) -> None:
    """Make the store raise instead of substituting random vectors.

    ``VectorStore.embed``/``embed_batch`` catch any embedder exception and
    substitute random vectors (with a warning), for either provider. Grove must
    never index or rank against vectors that carry no semantics, so the store
    calls the embedder directly and lets the exception through.
    """
    embedder = vector_store.embedder

    def embed(text: str):
        return embedder.generate_embeddings(text)

    def embed_batch(texts: list[str]):
        embeddings = embedder.generate_embeddings(texts)
        return list(embeddings)

    vector_store.embed = embed
    vector_store.embed_batch = embed_batch


def _get_vector_store(collection_name: str):
    """Load (or create) the deployment's semantica vector store for a collection.

    Must be called after :func:`ensure_semantica_importable`; imports semantica
    from the sidecar venv lazily so app startup never pays the import cost.
    Instances are cached per (backend, collection), so the embedder model loads
    once per process.

    Only faiss keeps its vectors in a local directory: the store is loaded from
    ``semantica_store_dir(collection_name)``, and one whose saved vectors have a
    different dimension than the active embedder (e.g. the embedding model
    behind the API changed) is not loaded -- the faiss index would reject the
    query vectors, so it is rebuilt empty with a warning and the files have to
    be re-indexed. Server backends (qdrant) already hold their vectors and are
    neither saved nor loaded on disk.
    """
    with _semantica_lock:
        backend = vector_backend_name()
        cache_key = (backend, collection_name)
        cached = _semantica_stores.get(cache_key)
        if cached is not None:
            return cached

        if not ensure_semantica_importable():
            raise ImportError(
                "Semantica sidecar venv not found. Create it with: "
                "uv venv --python <same-python> .semantica-venv && uv pip install "
                "--python .semantica-venv/bin/python 'semantica==0.7.0' faiss-cpu"
            )

        embedder, dimension = _build_embedder()
        store_path = (
            semantica_store_dir(collection_name) if backend == "faiss" else None
        )
        stored_dimension = (
            _persisted_embedding_dimension(store_path) if store_path else None
        )
        if stored_dimension is not None and stored_dimension != dimension:
            logger.warning(
                "semantica store %s holds %d-dim vectors but the %s embedder "
                "emits %d-dim; rebuilding it empty, re-index the files to "
                "repopulate the vector leg",
                store_path,
                stored_dimension,
                grove_embedding_provider(),
                dimension,
            )
            stored_dimension = None
        vector_store = _construct_vector_store(
            collection_name=collection_name, dimension=dimension, embedder=embedder
        )
        if store_path is not None and stored_dimension == dimension:
            vector_store.load(store_path)
        vector_store.embedder = embedder
        _require_embedder_success(vector_store)

        _semantica_stores[cache_key] = vector_store
        return vector_store


def _construct_vector_store(collection_name: str, dimension: int, embedder):
    """Build the deployment's vector store through the shared factory.

    No backend is pinned here: ``vector_backend.build_vector_store`` picks the
    one ``GROVE_VECTOR_BACKEND`` selects and owns the default-embedder seam.
    That seam exists because ``VectorStore.__init__`` unconditionally constructs
    its own ``EmbeddingGenerator()`` (FastEmbed's bge-small-en-v1.5), which in
    an offline container is ~39s of download retries (3+9+27) before it gives
    up and falls back -- and the result is discarded one line later when the
    caller assigns the embedder it actually wants.
    """
    return build_vector_store(
        collection_name=collection_name, dimension=dimension, embedder=embedder
    )


def _vector_store_key(collection_name: str) -> tuple[str, str]:
    """Process-wide identity of one collection's store: backend + collection."""
    return vector_backend_name(), collection_name


def _persist_vector_store(vector_store: Any, collection_name: str) -> None:
    """Save the store to disk -- faiss only; server backends are durable already."""
    if vector_backend_name() != "faiss":
        return
    store_path = semantica_store_dir(collection_name)
    Path(store_path).mkdir(parents=True, exist_ok=True)
    vector_store.save(store_path)


def _verified_vector_store(collection_name: str):
    """Vector store whose embedder is proven to emit real model vectors.

    Both embedding legs go through this:
    ``SemanticaIndexPipeline.handle_chunks_vectorstore`` before a chunk is
    embedded and ``SemanticaRetrievalPipeline.run`` before a query is scored,
    so neither can reach a fallback embedder. The probe runs once per store per
    process (first use, right after the store and its embedder were built) and
    is remembered in ``_semantica_verified_stores``.

    Deletion deliberately does not come through here: removing vectors by id
    never embeds, and a missing model cache must not make stored files
    undeletable.
    """
    with _semantica_lock:
        vector_store = _get_vector_store(collection_name)
        cache_key = _vector_store_key(collection_name)
        if cache_key not in _semantica_verified_stores:
            verify_embedder(vector_store.embedder, vector_store.dimension)
            _semantica_verified_stores.add(cache_key)
        return vector_store


def _get_graph_store(collection_name: str):
    """Connected FalkorDB ``GraphStore`` for one collection.

    The FalkorDB graph name equals the collection name (per-index isolation,
    mirroring the per-collection faiss store dir). Raises on connection
    failure; callers degrade to a vector-leg-only run. Ensures the
    ``GroveChunk.biz_id`` index once per graph per process; biz_id uniqueness
    itself is enforced by MERGE (FalkorDB Cypher has no UNIQUE constraint,
    P2a probe d), the index only accelerates lookups.
    """
    host, port = get_semantica_graph_endpoint()
    key = (host, port, collection_name)
    with _semantica_lock:
        store = _semantica_graphs.get(key)
        if store is None:
            from semantica.graph_store import GraphStore

            store = GraphStore(
                backend="falkordb", host=host, port=port, graph_name=collection_name
            )
            store.connect()
            _semantica_graphs[key] = store
        if key not in _semantica_graphs_indexed:
            try:
                store.create_index(SEMANTICA_GRAPH_LABEL, "biz_id")
            except Exception as exc:  # noqa: BLE001
                # re-run against an existing graph: "biz_id is already indexed"
                if "already indexed" not in str(exc):
                    raise
            _semantica_graphs_indexed.add(key)
        return store


def _evict_graph_store(collection_name: str) -> None:
    """Drop the cached graph store so the next attempt reconnects from scratch."""
    host, port = get_semantica_graph_endpoint()
    with _semantica_lock:
        _semantica_graphs.pop((host, port, collection_name), None)


def _evict_vector_store(collection_name: str) -> None:
    """Drop cached vector stores bound to ``collection_name``.

    Cache entries are keyed by (backend, collection) and hold a client bound
    to that collection (a Qdrant collection name or a faiss directory); a
    faiss entry may carry a provider/model suffix (``<collection>--...``).
    Deleting the collection and reusing the id later would otherwise hand the
    new index a client pointing at the removed Qdrant collection (404 on the
    first write), so every key matching this collection is evicted.
    """
    base = collection_name.split("--", 1)[0]
    with _semantica_lock:
        for key in list(_semantica_stores):
            if key[1] == collection_name or key[1].split("--", 1)[0] == base:
                _semantica_stores.pop(key, None)
        for key in list(_semantica_verified_stores):
            if key[1] == collection_name or key[1].split("--", 1)[0] == base:
                _semantica_verified_stores.discard(key)


def _delete_obie_for_files(
    collection_name: str, file_ids: list[str], store: Any
) -> None:
    """Best-effort removal of a file's OBIE edges and orphaned entities.

    Chunk nodes are deleted first (DETACH DELETE drops their MENTION edges);
    this removes the file's entity-relation edges and any GroveEntity left
    without a MENTION in this collection. Failures are logged, never raised:
    graph cleanup must not block file deletion.
    """
    from .obie.writer import ObieGraphWriter

    writer = ObieGraphWriter(collection_name, store=store)
    for file_id in sorted(set(file_ids)):
        try:
            writer.delete_file_extraction(file_id)
        except Exception as exc:  # noqa: BLE001 - entity cleanup is best-effort
            logger.warning(
                "OBIE entity cleanup skipped for %s file %s: %s",
                collection_name,
                file_id,
                exc,
            )


def _delete_graph_nodes_for_files(
    collection_name: str, file_ids: list[str]
) -> dict[str, int]:
    """DETACH DELETE a file's chunk nodes; returns {file_id: nodes deleted}.

    Uses execute_query with RETURN count (never ``delete_node``: it succeeds
    silently on missing ids, P2a probe c) so the caller can verify the count.
    Also removes the file's OBIE extraction (MENTION/relation edges and orphan
    entities) through the same graph store.
    """
    store = _get_graph_store(collection_name)
    counts: dict[str, int] = {}
    for file_id in set(file_ids):
        result = store.execute_query(
            DELETE_FILE_GRAPH_NODES_QUERY, {"fid": file_id, "c": collection_name}
        )
        records = result.get("records") or []
        counts[file_id] = int(records[0][0]) if records else 0
    _delete_obie_for_files(collection_name, file_ids, store)
    return counts


def _delete_collection_graph(collection_name: str) -> int:
    """Remove a collection's GroveChunk nodes; returns the deleted count.

    drop()/on_delete counterpart of ``_delete_graph_nodes_for_files``: scoped
    to the GroveChunk label plus the collection property, so only this
    collection's nodes go even if the graph holds more later. The (now empty)
    per-collection graph shell is then removed via the backend when reachable
    (the GraphStore facade has no delete_graph of its own).
    """
    store = _get_graph_store(collection_name)
    result = store.execute_query(
        DELETE_COLLECTION_GRAPH_NODES_QUERY, {"c": collection_name}
    )
    records = result.get("records") or []
    deleted = int(records[0][0]) if records else 0
    try:
        from .obie.writer import ObieGraphWriter

        ObieGraphWriter(collection_name, store=store).delete_collection_extraction()
    except Exception as exc:  # noqa: BLE001 - shell removal below still applies
        logger.warning(
            "OBIE entity cleanup skipped for collection %s: %s",
            collection_name,
            exc,
        )
    backend = getattr(store, "_store_backend", None)
    if backend is not None and hasattr(backend, "delete_graph"):
        try:
            backend.delete_graph()
        except Exception:  # noqa: BLE001 - shell removal is best-effort
            pass
    return deleted


def _file_ids_for_vector_ids(vector_store: Any, vector_ids: list[str]) -> list[str]:
    """file_ids owning the given semantica vector ids (vector metadata lookup).

    The faiss backend keeps per-vector metadata (incl. file_id) on its index
    object; used by the UI delete path where only vector ids are at hand.
    """
    index = getattr(getattr(vector_store, "_backend_store", None), "index", None)
    metadata = getattr(index, "metadata", None) or {}
    file_ids: list[str] = []
    for vector_id in vector_ids:
        file_id = (metadata.get(vector_id) or {}).get("file_id")
        if file_id and file_id not in file_ids:
            file_ids.append(file_id)
    return file_ids


def _reranker_model_path(model_name: str) -> str:
    """Resolve the reranker to a local snapshot to avoid any HF network access.

    Direct huggingface.co access is blocked/flaky here (P0/P1a evidence), so
    prefer the snapshot already present in the app HF cache (flowsettings
    redirects HF_HOME into the app data dir) and only fall back to the model
    id (which triggers a download) when no local snapshot exists.
    """
    return hf_snapshot_dir(model_name) or model_name


def _reranker_onnx_model_path() -> Optional[str]:
    """Path of the exported ONNX reranker artifact, or None when absent.

    Lives under the app data dir (never in git); produced by
    scripts/export_semantica_reranker_onnx.py from the same local HF snapshot.
    """
    path = onnx_artifact_path()
    return str(path) if path.is_file() else None


def reranker_status() -> tuple[str, str]:
    """Active reranker tier (``api``/``onnx``/``torch``/``degraded``) + detail.

    Pure path and settings inspection, no model load: also used by
    ``scripts/grove_healthcheck.py`` to report the retrieval-quality tier.
    """
    api_configured = False
    try:
        rerank_api_config()
        api_configured = True
    except GroveApiError:
        api_configured = False
    return reranker_state(semantica_reranker_backend(), api_configured)


class _OnnxReranker:
    """ONNX Runtime reranker mirroring ``CrossEncoder.predict`` semantics.

    Same weights/tokenizer/max_length as the torch CrossEncoder (fp32 export,
    sigmoid activation, ~1.8x faster on CPU with identical ranking, P2b r4
    bench). Runs on the onnxruntime package already in the app venv.
    """

    def __init__(self, model_path: str, tokenizer_path: str, max_length: int):
        import onnxruntime as ort
        from transformers import AutoTokenizer

        threads = SEMANTICA_RERANK_NUM_THREADS or (os.cpu_count() or 1)
        session_options = ort.SessionOptions()
        # explicit thread count: avoids ORT's auto affinity tuning errors and
        # matches the measured bench configuration
        session_options.intra_op_num_threads = threads
        session_options.inter_op_num_threads = 1
        self._session = ort.InferenceSession(
            model_path, session_options, providers=["CPUExecutionProvider"]
        )
        self._output_name = self._session.get_outputs()[0].name
        self._tokenizer = AutoTokenizer.from_pretrained(tokenizer_path)
        self._max_length = max_length

    def predict(
        self, pairs: list[tuple[str, str]], batch_size: int = 16, **kwargs
    ) -> list[float]:
        """Sigmoid scores for (query, document) pairs, input order kept."""
        import numpy as np

        scores: list[float] = []
        for start in range(0, len(pairs), batch_size):
            batch = pairs[start : start + batch_size]
            encoded = self._tokenizer(
                [query for query, _ in batch],
                [text for _, text in batch],
                truncation=True,
                max_length=self._max_length,
                padding=True,
                return_tensors="np",
            )
            logits = self._session.run(
                [self._output_name],
                {
                    "input_ids": encoded["input_ids"].astype(np.int64),
                    "attention_mask": encoded["attention_mask"].astype(np.int64),
                },
            )[0][:, 0]
            scores.extend(1.0 / (1.0 + np.exp(-logits)))
        return [float(score) for score in scores]


class _RerankerUnavailable(RuntimeError):
    """No usable reranker: local weights missing and no API endpoint.

    Soft failure on purpose. The reranker only re-orders the candidates the
    vector leg already recalled, so falling back to the vector order keeps
    every answer reachable, while the embedding model (which decides what is in
    the index at all) fails hard — see ``GroveEmbeddingError``.
    """


def _get_reranker(
    max_length: int = SEMANTICA_RERANKER_MAX_LENGTH, backend: Optional[str] = None
):
    """Load (or fetch from cache) the reranker for the configured backend.

    Cache key is (model, max_length, backend): truncation length is a
    constructor argument, so sweeping it (P2b r4) needs one instance per
    length.

    Raises:
        _RerankerUnavailable: no local weights and no configured API, i.e. the
            deployment runs the embedding-only tier. Detected from paths and
            settings *before* loading, so a missing model fails in
            milliseconds instead of after a HF head-request timeout. A load
            that still fails afterwards raises the same error.
    """
    backend = backend or semantica_reranker_backend()
    if backend not in ("api", "onnx", "torch"):
        logger.warning(
            "unknown KH_SEMANTICA_RERANKER_BACKEND %r (expected onnx, torch or "
            "api); using %s",
            backend,
            SEMANTICA_RERANKER_BACKEND,
        )
        backend = SEMANTICA_RERANKER_BACKEND
    state, detail = reranker_status()
    if state == "degraded":
        raise _RerankerUnavailable(detail)
    if backend == "api":
        return _get_api_reranker()
    onnx_model_path = None
    if backend == "onnx":
        onnx_model_path = _reranker_onnx_model_path()
        if onnx_model_path is None:
            logger.info(
                "SEMANTICA_RERANKER_BACKEND=onnx but %s not found; using the "
                "torch CrossEncoder (run scripts/export_semantica_reranker_"
                "onnx.py to switch to the faster backend)",
                SEMANTICA_RERANKER_ONNX_FILENAME,
            )
            backend = "torch"

    with _semantica_lock:
        key = (SEMANTICA_RERANKER_MODEL, max_length, backend)
        cached = _rerankers.get(key)
        if cached is not None:
            return cached

        try:
            if backend == "onnx":
                reranker = _OnnxReranker(
                    onnx_model_path,
                    _reranker_model_path(SEMANTICA_RERANKER_MODEL),
                    max_length,
                )
            else:
                import torch
                from sentence_transformers import CrossEncoder

                if SEMANTICA_RERANK_NUM_THREADS > 0:
                    torch.set_num_threads(SEMANTICA_RERANK_NUM_THREADS)
                reranker = CrossEncoder(
                    _reranker_model_path(SEMANTICA_RERANKER_MODEL),
                    max_length=max_length,
                    device="cpu",
                )
        except Exception as exc:  # noqa: BLE001 - a broken model is a soft loss
            raise _RerankerUnavailable(
                f"loading the {backend} reranker failed: {exc!r}"
            ) from exc
        _rerankers[key] = reranker
        return reranker


def _get_api_reranker():
    """Configured OpenAI-compatible reranker, or the local one.

    A missing KH_GROVE_RERANK_* setting degrades to the local backend (the task
    contract: API backend failures warn and fall back, they never break
    retrieval), and so does a missing local model.
    """
    try:
        config = rerank_api_config()
    except GroveApiError as exc:
        logger.warning(
            "KH_SEMANTICA_RERANKER_BACKEND=api but the rerank API is not "
            "configured (%s); falling back to the local reranker",
            exc,
        )
        return _get_reranker(backend="onnx")

    with _semantica_lock:
        key = (config.model, 0, "api")
        cached = _rerankers.get(key)
        if cached is not None:
            return cached
        reranker = OpenAICompatibleReranker(
            config.base_url, config.api_key, config.model
        )
        _rerankers[key] = reranker
        return reranker


def rerank_documents(
    query: str,
    documents: list[RetrievedDocument],
    pool_size: int,
    max_length: int = SEMANTICA_RERANKER_MAX_LENGTH,
) -> list[RetrievedDocument]:
    """Re-score ``documents`` with the configured reranker, best first.

    Only the first ``pool_size`` documents are scored (CPU budget ~1s); the
    rest are kept after them in their original order. Scores are replaced by
    the reranker relevance (0..1).

    Degradation, never exceptions: with KH_SEMANTICA_RERANKER_BACKEND=api a
    failing/timing-out API call warns and re-scores with the local model, and a
    deployment with no reranker at all keeps the incoming (vector) order and
    emits one ``rerank.degraded`` event with a warning naming both ways to
    restore reranking.
    """
    if not documents:
        return documents
    pool = list(documents[:pool_size])
    rest = documents[pool_size:]
    pairs = [(query, doc.text or "") for doc in pool]
    try:
        reranker = _get_reranker(max_length)
        try:
            scores = reranker.predict(pairs, batch_size=16, show_progress_bar=False)
        except GroveApiError as exc:
            logger.warning(
                "rerank API call failed (%s); falling back to the local "
                "reranker for this query",
                exc,
            )
            reranker = _get_reranker(max_length, backend="onnx")
            scores = reranker.predict(pairs, batch_size=16, show_progress_bar=False)
    except _RerankerUnavailable as exc:
        logger.warning(
            "no local reranker and no rerank API: retrieval keeps the vector "
            "order (%s). Mount a model cache or configure "
            "KH_GROVE_RERANK_API_BASE/_API_KEY/_MODEL to restore reranking",
            exc,
        )
        log_event("rerank.degraded", level=logging.WARNING, reason=str(exc))
        return documents
    for doc, score in zip(pool, scores):
        doc.score = float(score)
        doc.metadata["reranked_by"] = getattr(
            reranker, "name", SEMANTICA_RERANKER_MODEL
        )
    pool.sort(key=lambda doc: doc.score, reverse=True)
    return pool + rest


class SemanticaVectorStoreFacade:
    """Wrap the (unused) kotaemon vectorstore of a Semantica index.

    ``FileIndexPage.delete_event`` (ui.py) removes files by issuing
    ``index._vs.delete(vs_ids)`` on the index-level vectorstore, bypassing the
    indexing pipeline. For this index type the ``relation_type="vector"``
    Index rows store Semantica vector ids, so intercepting ``delete`` here
    cleans the Semantica vector leg with the same ids — and the FalkorDB
    graph leg via the file_ids resolved from the vectors' metadata (the rows
    carrying file_id are already gone when delete_event reaches this call).
    Everything else is delegated to the wrapped store (e.g. ``drop()`` on
    index deletion).
    """

    def __init__(self, inner: Any, collection_name: str):
        self._inner = inner
        self._collection_name = collection_name

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def delete(self, ids: list[str]) -> None:
        file_ids: list[str] = []
        graph_total: int | None = None
        try:
            with _semantica_lock:
                store = _get_vector_store(self._collection_name)
                file_ids = _file_ids_for_vector_ids(store, list(ids))
                store.delete_vectors(list(ids))
                _persist_vector_store(store, self._collection_name)
            logger.info(
                "Semantica vector leg cleaned of %d vectors (UI delete)", len(ids)
            )
        except Exception as exc:  # noqa: BLE001 - deletion must not break the UI
            logger.warning("Semantica vector-leg cleanup failed: %s", exc)
        if ids:
            try:
                graph_counts = _delete_graph_nodes_for_files(
                    self._collection_name, file_ids
                )
                graph_total = sum(graph_counts.values())
                for file_id, count in graph_counts.items():
                    print(
                        f"[Semantica] graph leg: deleted {count} chunk nodes "
                        f"for file {file_id} (UI delete)"
                    )
            except Exception as exc:  # noqa: BLE001 - graph cleanup must not break UI
                graph_total = None
                _evict_graph_store(self._collection_name)
                logger.warning(
                    "Semantica graph cleanup skipped: FalkorDB unavailable: %s", exc
                )
            # T6 delete event (UI path): legs this facade cleans itself. The SQL
            # rows are removed by the caller (delete_event) before this call.
            log_event(
                "delete.complete",
                collection=self._collection_name,
                files=len(file_ids),
                vector=len(ids),
                graph=graph_total,
            )
        return self._inner.delete(ids)


class SemanticaIndexPipeline(IndexPipeline):
    """Index a single file into Semantica (vector leg + FalkorDB graph leg)."""

    collection_name: str = "default"
    semantica_url: str = ""
    # OBIE is per-kb config (admin settings); both default to off so a kb
    # without an ontology keeps exactly the old indexing behaviour.
    obie_enabled: bool = False
    obie_ontology: Any = ""

    def _chunk_node_id(self, file_id: str, chunk_id: str) -> str:
        """Unique graph node business key (biz_id) for one chunk."""
        return f"{self.collection_name}:{file_id}:{chunk_id}"

    def _merge_chunk_nodes(self, file_id: str, chunks) -> int:
        """MERGE one GroveChunk node per chunk (idempotent by biz_id).

        Single UNWIND statement, both ON CREATE and ON MATCH refresh the node
        properties. Returns the number of nodes merged; raises on FalkorDB
        failure (callers degrade).
        """
        rows = [
            {
                "biz_id": self._chunk_node_id(file_id, chunk.doc_id),
                "text": chunk.text,
                "file_id": file_id,
                "file_name": chunk.metadata.get("file_name", ""),
                "page_label": chunk.metadata.get("page_label", ""),
                "collection": self.collection_name,
            }
            for chunk in chunks
        ]
        store = _get_graph_store(self.collection_name)
        store.execute_query(MERGE_CHUNK_NODES_QUERY, {"rows": rows})
        return len(rows)

    def _sync_chunk_nodes_to_graph(self, file_id: str, chunks) -> None:
        """Best-effort graph write; skip with a clear warning when FalkorDB is down."""
        if not chunks:
            return
        try:
            merged = self._merge_chunk_nodes(file_id, chunks)
            print(
                f"[Semantica] graph leg: merged {merged} chunk nodes " "into FalkorDB"
            )
        except Exception as exc:  # noqa: BLE001 - graph leg must not block indexing
            _evict_graph_store(self.collection_name)
            print(
                "[Semantica] graph leg skipped: FalkorDB unavailable "
                f"({exc}); vector leg remains usable"
            )

    def _start_obie_extraction(self, file_id: str, chunks) -> bool:
        """Kick off ontology-gated entity extraction in a background thread.

        Off unless the kb's graph retrieval switch enabled extraction and the
        config carries an ontology. The thread is best-effort: failures are
        logged and never touch the vector leg or the indexing result. Returns
        whether a run was started.
        """
        if not self.obie_enabled or not chunks:
            return False
        if not self.obie_ontology:
            logger.info(
                "graph retrieval is enabled for %s but no ontology is "
                "configured; skipping extraction for file %s",
                self.collection_name,
                file_id,
            )
            return False
        if obi_model_config() is None:
            logger.warning(
                "OBIE is enabled for %s but GROVE_OBIE_*/GROVE_CHAT_* model "
                "configuration is incomplete; skipping file %s",
                self.collection_name,
                file_id,
            )
            return False

        obie_chunks = [
            ObieChunk(
                chunk_biz_id=self._chunk_node_id(file_id, chunk.doc_id),
                text=chunk.text,
                file_id=file_id,
            )
            for chunk in chunks
        ]
        collection = self.collection_name
        ontology = self.obie_ontology

        def _run() -> None:
            try:
                run_extraction(ontology, obie_chunks, collection=collection)
            except Exception:  # noqa: BLE001 - extraction must not break indexing
                logger.exception(
                    "OBIE extraction failed for collection %s file %s",
                    collection,
                    file_id,
                )
            finally:
                _evict_graph_entity_names(collection.split("--", 1)[0])

        threading.Thread(target=_run, name="grove-obie", daemon=True).start()
        return True

    def handle_chunks_vectorstore(self, chunks, file_id):
        """Replace the kotaemon vectorstore leg with the Semantica vector leg.

        Text chunks are embedded with the configured embedder (local
        bge-small-zh by default) into the per-index faiss store and
        bulk-imported as graph nodes. Thumbnail / non-text chunks are out of
        scope for the PoC (no vector leg for them). When the kb has OBIE
        enabled, the same chunks are handed to the background extraction run.
        """
        text_chunks = [
            chunk for chunk in chunks if chunk.metadata.get("type", "text") == "text"
        ]
        if not text_chunks:
            return

        texts = [chunk.text for chunk in text_chunks]
        metadata = [
            {
                "file_id": file_id,
                "file_name": chunk.metadata.get("file_name", ""),
                "page_label": chunk.metadata.get("page_label", ""),
                "chunk_id": chunk.doc_id,
                "text": chunk.text,
            }
            for chunk in text_chunks
        ]

        with _semantica_lock:
            vector_store = _verified_vector_store(self.collection_name)
            vector_ids = vector_store.add_documents(
                texts, metadata=metadata, parallel=False
            )
            _persist_vector_store(vector_store, self.collection_name)

        print(f"[Semantica] indexed {len(vector_ids)} chunks into vector leg")

        self._sync_chunk_nodes_to_graph(file_id, text_chunks)

        # record the semantica vector ids in the Index table (relation_type="vector")
        # so file deletion can clean the vector leg
        with Session(engine) as session:
            nodes_rows = [
                self.Index(
                    source_id=file_id,
                    target_id=vector_id,
                    relation_type="vector",
                )
                for vector_id in vector_ids
            ]
            session.add_all(nodes_rows)
            session.commit()

        self._start_obie_extraction(file_id, text_chunks)

    def delete_file(self, file_id: str):
        """Delete a file; also clean the Semantica vector and graph legs.

        Graph cleanup goes through execute_query with RETURN count (verified
        against the number of vector rows of the file, both are one node per
        text chunk) and logs the returned count. Emits the T6
        ``delete.complete`` event with the three-leg counts (vector/rows/graph).
        """
        vector_ids: list[str] = []
        n_rows = 0
        with Session(engine) as session:
            rows = session.execute(
                select(self.Index).where(
                    self.Index.source_id == file_id,
                    self.Index.relation_type == "vector",
                )
            ).all()
            vector_ids = [row[0].target_id for row in rows]
            n_rows = len(
                session.execute(
                    select(self.Index).where(self.Index.source_id == file_id)
                ).all()
            )

        super().delete_file(file_id)

        if vector_ids:
            with _semantica_lock:
                vector_store = _get_vector_store(self.collection_name)
                vector_store.delete_vectors(vector_ids)
                _persist_vector_store(vector_store, self.collection_name)
            print(f"[Semantica] deleted {len(vector_ids)} vectors for file {file_id}")

        deleted_nodes: int | None = None
        try:
            graph_counts = _delete_graph_nodes_for_files(
                self.collection_name, [file_id]
            )
            deleted_nodes = graph_counts.get(file_id, 0)
            print(
                f"[Semantica] graph leg: deleted {deleted_nodes} chunk nodes "
                f"for file {file_id}"
            )
            if deleted_nodes != len(vector_ids):
                logger.warning(
                    "graph node count mismatch on file delete: %d nodes deleted "
                    "vs %d vector rows (file %s); likely an earlier degraded "
                    "(graph-skipped) index run",
                    deleted_nodes,
                    len(vector_ids),
                    file_id,
                )
        except Exception as exc:  # noqa: BLE001 - graph cleanup must not break deletes
            _evict_graph_store(self.collection_name)
            print("[Semantica] graph cleanup skipped: FalkorDB unavailable " f"({exc})")
        log_event(
            "delete.complete",
            level=logging.WARNING if deleted_nodes != len(vector_ids) else logging.INFO,
            file_id=file_id,
            collection=self.collection_name,
            vector=len(vector_ids),
            rows=n_rows,
            graph=deleted_nodes,
        )


class SemanticaIndexingPipeline(IndexDocumentPipeline):
    """Route files into :class:`SemanticaIndexPipeline` (no kotaemon vectorstore)."""

    # collection name for the external semantica store/graph provenance
    collection_name: str = "default"
    obie_enabled: bool = False
    obie_ontology: Any = ""

    @classmethod
    def get_pipeline(cls, user_settings, index_settings) -> IndexDocumentPipeline:
        # The kotaemon embedding model pool is not used by this index type:
        # embedding is owned by the semantica vector leg (see _build_embedder).
        # Do not resolve it from the (possibly empty) pool.
        return cls(
            embedding=None,
            run_embedding_in_thread=False,
            reader_mode=user_settings.get("reader_mode", "default"),
        )

    def stream(self, file_paths, reindex: bool = False, **kwargs):
        """Batch indexing, ending with the T6 ``index.complete`` event."""
        paths = file_paths if isinstance(file_paths, list) else [file_paths]
        request_id = new_request_id()
        start = time.perf_counter()
        result = yield from super().stream(paths, reindex=reindex, **kwargs)
        file_ids, errors, _docs = result
        ok_ids = [fid for fid in file_ids if fid]
        with Session(engine) as session:
            n_chunks = len(
                session.execute(
                    select(self.Index).where(
                        self.Index.source_id.in_(ok_ids),
                        self.Index.relation_type == "vector",
                    )
                ).all()
            )
        graph_nodes: int | None
        try:
            store = _get_graph_store(self.collection_name)
            graph_nodes = int(
                store.execute_query(
                    COUNT_COLLECTION_GRAPH_NODES_QUERY, {"c": self.collection_name}
                )["records"][0][0]
            )
        except Exception:  # noqa: BLE001 - graph observability is best-effort
            _evict_graph_store(self.collection_name)
            graph_nodes = None
        log_event(
            "index.complete",
            request_id=request_id,
            collection=self.collection_name,
            files=len(paths),
            indexed=len(ok_ids),
            # ``errors`` is positional with ``file_ids``: None marks a success,
            # any other entry a failure. Count by position, not truthiness, so
            # a failure with an empty message cannot be reported as success.
            failed=sum(1 for err in errors if err is not None),
            chunks=n_chunks,
            graph_nodes=graph_nodes,
            total_ms=round((time.perf_counter() - start) * 1000, 1),
        )
        return result

    def route(self, file_path: str | Path) -> SemanticaIndexPipeline:
        """Same reader/splitter selection as the parent, but our pipeline class."""
        base = super().route(file_path)
        pipeline = SemanticaIndexPipeline(
            loader=base.loader,
            splitter=base.splitter,
            run_embedding_in_thread=False,
            Source=self.Source,
            Index=self.Index,
            VS=self.VS,
            DS=self.DS,
            FSPath=self.FSPath,
            user_id=self.user_id,
            private=self.private,
            embedding=self.embedding,
            chunk_batch_size=base.chunk_batch_size,
        )
        pipeline.collection_name = self.collection_name
        pipeline.semantica_url = get_semantica_url()
        pipeline.obie_enabled = self.obie_enabled
        pipeline.obie_ontology = self.obie_ontology
        return pipeline


# ---- graph retrieval leg (G2 merge) ---------------------------------------

#: OBIE entity nodes and chunk -> entity mentions written by extraction.
GRAPH_ENTITY_NAMES_QUERY = """
MATCH (e:GroveEntity) WHERE e.collection = $c
RETURN DISTINCT e.name
"""
GRAPH_NEIGHBOR_NAMES_QUERY = """
MATCH (a:GroveEntity)-[r]-(b:GroveEntity)
WHERE a.collection = $c AND b.collection = $c AND a.name IN $names
RETURN DISTINCT b.name
"""
GRAPH_MENTION_FILES_QUERY = """
MATCH (c:GroveChunk)-[:MENTION]->(e:GroveEntity)
WHERE c.collection = $c AND e.collection = $c AND e.name IN $names
RETURN DISTINCT c.file_id
"""
#: Entity names are cached per collection to avoid re-reading the graph on
#: every query; bounded by collection count and time so new extraction becomes
#: visible without an operator action.
GRAPH_ENTITY_CACHE_MAX_COLLECTIONS = 16
GRAPH_ENTITY_CACHE_TTL_SECONDS = 60.0
#: Expanded vector recall when graph candidates exist (single search call).
GRAPH_RECALL_MULTIPLIER = 4
GRAPH_RECALL_MAX = 800

#: collection -> (monotonic timestamp, entity names)
_semantica_entity_names: dict[str, tuple[float, list[str]]] = {}


def _normalize_graph_text(text: str) -> str:
    """NFKC + lower + strip whitespace/punctuation for lexical entity linking."""
    normalized = unicodedata.normalize("NFKC", text or "").lower()
    return "".join(
        ch
        for ch in normalized
        if not (ch.isspace() or unicodedata.category(ch)[0] in "PS")
    )


def _collection_entity_names(collection_name: str) -> list[str]:
    """Entity names of one graph collection, cached with a capacity bound."""
    now = time.monotonic()
    with _semantica_lock:
        cached = _semantica_entity_names.get(collection_name)
        if cached is not None and now - cached[0] < GRAPH_ENTITY_CACHE_TTL_SECONDS:
            return cached[1]
    store = _get_graph_store(collection_name)
    result = store.execute_query(GRAPH_ENTITY_NAMES_QUERY, {"c": collection_name})
    records = (result or {}).get("records") or []
    names = list(dict.fromkeys(str(row[0]) for row in records if row and row[0]))
    with _semantica_lock:
        if (
            collection_name not in _semantica_entity_names
            and len(_semantica_entity_names) >= GRAPH_ENTITY_CACHE_MAX_COLLECTIONS
        ):
            oldest = min(
                _semantica_entity_names,
                key=lambda key: _semantica_entity_names[key][0],
            )
            _semantica_entity_names.pop(oldest, None)
        _semantica_entity_names[collection_name] = (now, names)
    return names


def _evict_graph_entity_names(collection_name: str) -> None:
    """Drop the cached entity names of one collection (next query re-reads)."""
    with _semantica_lock:
        _semantica_entity_names.pop(collection_name, None)


def _link_graph_entities(query: str, entity_names: list[str]) -> list[str]:
    """Lexical entity linking mirroring graph_eval.py.

    A name links when its normalized form occurs in the normalized query or
    the normalized query occurs in it; names shorter than two characters are
    ignored to keep single-character noise out of the graph leg.
    """
    normalized_query = _normalize_graph_text(query)
    if not normalized_query:
        return []
    linked: list[str] = []
    for name in entity_names:
        normalized_name = _normalize_graph_text(name)
        if len(normalized_name) < 2:
            continue
        if normalized_name in normalized_query or (
            len(normalized_query) >= 2 and normalized_query in normalized_name
        ):
            linked.append(name)
    return linked


def _graph_candidate_file_ids(query: str, collection_name: str) -> set[str]:
    """Candidate file ids from the graph for ``query`` (no scope filtering)."""
    graph_name = collection_name.split("--", 1)[0]
    linked = _link_graph_entities(query, _collection_entity_names(graph_name))
    if not linked:
        return set()
    store = _get_graph_store(graph_name)
    neighbor_result = (
        store.execute_query(
            GRAPH_NEIGHBOR_NAMES_QUERY, {"c": graph_name, "names": linked}
        )
        or {}
    )
    linked_set = set(linked)
    neighbors = [
        str(row[0])
        for row in (neighbor_result.get("records") or [])
        if row
        and row[0]
        and str(row[0]) not in linked_set
        and len(_normalize_graph_text(str(row[0]))) >= 2
    ]
    scope_names = list(dict.fromkeys(linked + neighbors))
    mention_result = (
        store.execute_query(
            GRAPH_MENTION_FILES_QUERY, {"c": graph_name, "names": scope_names}
        )
        or {}
    )
    return {
        str(row[0]) for row in (mention_result.get("records") or []) if row and row[0]
    }


def _retrieved_document_from_result(result: dict[str, Any]) -> RetrievedDocument:
    """RetrievedDocument with the same metadata shape the baseline path used."""
    metadata = result.get("metadata") or {}
    return RetrievedDocument(
        text=metadata.get("text", ""),
        metadata={
            "file_id": metadata.get("file_id", ""),
            "file_name": metadata.get("file_name", ""),
            "page_label": metadata.get("page_label", ""),
            "chunk_id": metadata.get("chunk_id", ""),
        },
        score=float(result.get("score", 0.0)),
    )


def _chunk_dedup_key(document: RetrievedDocument) -> str:
    chunk_id = document.metadata.get("chunk_id") or ""
    if chunk_id:
        return str(chunk_id)
    return f"{document.metadata.get('file_id', '')}:{document.text}"


def _merge_documents_by_chunk_id(
    baseline: list[RetrievedDocument], candidates: list[RetrievedDocument]
) -> list[RetrievedDocument]:
    """Union baseline and graph candidates, dedup by chunk id, best score first."""
    merged: dict[str, RetrievedDocument] = {}
    for document in baseline:
        merged.setdefault(_chunk_dedup_key(document), document)
    for document in candidates:
        key = _chunk_dedup_key(document)
        existing = merged.get(key)
        if existing is None or document.score > existing.score:
            merged[key] = document
    return sorted(merged.values(), key=lambda document: document.score, reverse=True)


class SemanticaRetrievalPipeline(BaseFileIndexRetriever):
    """Retrieve via the in-process Semantica vector leg (library form).

    Chinese retrieval red line (P0 probe): do not use the REST/keyword path.
    With ``use_reranking`` (default on) the top candidates are re-scored by the
    configured reranker (local bge-reranker-base by default, or the API backend
    with KH_SEMANTICA_RERANKER_BACKEND=api) before the top_k cut.

    With ``graph_retrieval_enabled`` (per-kb switch) graph candidates are
    merged G2-style into the baseline recall: hit entities (lexical link, plus
    1-hop relation neighbours) -> MENTION chunk file_ids in scope -> expanded
    vector recall filtered to those files -> dedup by chunk id keeping the
    higher score. Any graph failure or empty candidate set falls back to the
    exact baseline path. Off is byte-for-byte the baseline behaviour (no graph
    calls, no extra vector search).
    """

    collection_name: str = "default"
    top_k: int = 5
    use_reranking: bool = True
    rerank_pool_size: int = RERANK_POOL_SIZE
    rerank_max_length: int = SEMANTICA_RERANKER_MAX_LENGTH
    graph_retrieval_enabled: bool = False

    def run(
        self,
        text: str,
        doc_ids: Optional[list[str]] = None,
        *args,
        **kwargs,
    ) -> list[RetrievedDocument]:
        """Retrieve document chunks similar to ``text`` within ``doc_ids``.

        Args:
            text: the query text
            doc_ids: list of document ids (or json-encoded groups) to constrain
                the retrieval; results are filtered by chunk metadata ``file_id``
        """
        if doc_ids:
            flatten_doc_ids = []
            for doc_id in doc_ids:
                if doc_id is None:
                    raise ValueError("No document is selected")

                if doc_id.startswith("["):
                    flatten_doc_ids.extend(json.loads(doc_id))
                else:
                    flatten_doc_ids.append(doc_id)
            doc_ids = flatten_doc_ids

        print("searching in doc_ids", doc_ids)
        if not text or not text.strip() or not doc_ids:
            return []

        request_id = new_request_id()
        start = time.perf_counter()
        doc_id_set = set(doc_ids)
        limit = min(
            max(self.top_k * SEARCH_CANDIDATE_MULTIPLIER, SEARCH_CANDIDATE_MIN),
            SEARCH_CANDIDATE_MAX,
        )
        graph_candidates: set[str] = set()
        if self.graph_retrieval_enabled:
            graph_name = self.collection_name.split("--", 1)[0]
            try:
                graph_candidates = _graph_candidate_file_ids(text, self.collection_name)
            except Exception as exc:  # noqa: BLE001 - graph failures degrade
                _evict_graph_store(graph_name)
                logger.warning(
                    "graph retrieval unavailable for collection %s (%s); "
                    "falling back to baseline retrieval",
                    self.collection_name,
                    exc,
                )
                graph_candidates = set()
            else:
                graph_candidates &= doc_id_set
                if not graph_candidates:
                    logger.info(
                        "graph retrieval found no in-scope candidates for "
                        "collection %s; using baseline retrieval",
                        self.collection_name,
                    )

        expanded = bool(graph_candidates)
        recall_limit = (
            min(limit * GRAPH_RECALL_MULTIPLIER, GRAPH_RECALL_MAX)
            if expanded
            else limit
        )
        with _semantica_lock:
            vector_store = _verified_vector_store(self.collection_name)
            if not expanded:
                results = vector_store.search(text, limit=limit)
            else:
                try:
                    results = vector_store.search(text, limit=recall_limit)
                except Exception as exc:  # noqa: BLE001 - fall back to baseline
                    logger.warning(
                        "graph expanded recall failed for collection %s (%s); "
                        "falling back to baseline retrieval",
                        self.collection_name,
                        exc,
                    )
                    expanded = False
                    graph_candidates = set()
                    results = vector_store.search(text, limit=limit)

        docs: list[RetrievedDocument] = []
        baseline_results = results[:limit] if expanded else results
        for result in baseline_results:
            metadata = result.get("metadata") or {}
            # doc_ids filtering on chunk metadata (file_id)
            if metadata.get("file_id") not in doc_id_set:
                continue
            docs.append(_retrieved_document_from_result(result))

        if expanded:
            candidate_docs: list[RetrievedDocument] = []
            for result in results:
                metadata = result.get("metadata") or {}
                file_id = metadata.get("file_id")
                if file_id not in doc_id_set or file_id not in graph_candidates:
                    continue
                candidate_docs.append(_retrieved_document_from_result(result))
            if candidate_docs:
                docs = _merge_documents_by_chunk_id(docs, candidate_docs)

        rerank_ms = None
        if self.use_reranking and docs:
            # rerank the (vector-ranked) candidate pool, then cut to top_k
            rerank_start = time.perf_counter()
            docs = rerank_documents(
                text, docs, self.rerank_pool_size, self.rerank_max_length
            )
            rerank_ms = round((time.perf_counter() - rerank_start) * 1000, 1)
        result = docs[: self.top_k]
        # T6 retrieve event: query head (40 chars), recall pool, rerank/total ms
        log_event(
            "retrieve.complete",
            request_id=request_id,
            collection=self.collection_name,
            query=text[:40],
            recall=len(docs),
            returned=len(result),
            rerank_ms=rerank_ms,
            total_ms=round((time.perf_counter() - start) * 1000, 1),
        )
        return result

    def generate_relevant_scores(
        self, query: str, documents: list[RetrievedDocument]
    ) -> list[RetrievedDocument]:
        """Re-score documents with the configured reranker (best first).

        Called by the reasoning pipeline (in a background thread) to populate
        relevance scores for the citation UI; also re-orders the evidence list.
        Without reranking this is the identity (LLM scoring is a P1b leftover).
        """
        if not self.use_reranking or not documents:
            return documents
        return rerank_documents(
            query, documents, len(documents), self.rerank_max_length
        )

    @classmethod
    def get_user_settings(cls) -> dict:
        # Downgrades for this index type (no kotaemon vectorstore):
        # retrieval_mode / MMR / prioritize_table / thumbnail-related switches
        # are intentionally NOT exposed.
        return {
            "num_retrieval": {
                "name": "Number of document chunks to retrieve",
                "value": 5,
                "component": "number",
            },
            "use_reranking": {
                "name": "Use reranking (bge-reranker-base locally, or the "
                "configured API backend)",
                "value": True,
                "choices": [True, False],
                "component": "checkbox",
            },
        }

    @classmethod
    def get_pipeline(cls, user_settings, index_settings, selected):
        """Get the retriever object associated with the index."""
        retriever = cls(
            top_k=int(user_settings.get("num_retrieval", 5) or 5),
            use_reranking=bool(user_settings.get("use_reranking", True)),
        )

        # hacky way to input doc_ids to retriever.run() call (through theflow)
        kwargs = {".doc_ids": selected}
        retriever.set_run(kwargs, temp=False)

        return retriever
