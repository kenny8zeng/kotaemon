"""OpenAI-compatible embedding / rerank clients for the Grove semantica legs.

Grove can run its vector and rerank legs against a customer-hosted
OpenAI-compatible API instead of the local bge models (real-corpus acceptance).
Two endpoints are used:

    POST {base}/embeddings  {"model": ..., "input": [text, ...]}
        -> {"data": [{"index": i, "embedding": [...]}, ...]}
    POST {base}/rerank      {"model": ..., "query": ..., "documents": [...]}
        -> {"results": [{"index": i, "relevance_score": 0..1}, ...]}

Why this adapter instead of semantica's own openai provider (the task asked for
the choice to be recorded): semantica 0.7.0 ships ``OpenAIStore``
(embeddings/provider_stores.py), but

    - it is not reachable through ``EmbeddingGenerator.set_text_model`` /
      ``TextEmbedder``: ``_initialize_model`` only knows "fastembed" and
      sentence-transformers, so the "openai" method name silently falls
      through to sentence-transformers, and
    - its ``OpenAI(api_key=...)`` client accepts no ``base_url``, so a
      self-hosted OpenAI-compatible gateway cannot be targeted.

The adapter therefore implements the interface the semantica ``VectorStore``
already expects (``generate_embeddings(text | list[str])``, plus
``predict(pairs)`` for the reranker) with ``requests`` and is injected as
``VectorStore.embedder``.

Configuration comes from flowsettings (env var of the same name), all empty /
off by default. The API key is only ever sent in the Authorization header, it
is never logged or persisted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import numpy as np
import requests
from theflow.settings import settings as flowsettings

#: Batch size for one /embeddings request (the semantica VectorStore batches by
#: 32 as well, so this mostly caps a single oversized call).
EMBEDDING_BATCH_SIZE = 32
#: A 32-document batch takes ~9s on the acceptance endpoint; keep headroom.
EMBEDDING_TIMEOUT = 120.0
#: 16 documents rerank in <1s; a hung reranker must degrade, not stall a query.
RERANK_TIMEOUT = 30.0

DEFAULT_EMBEDDING_PROVIDER = "local"


class GroveApiError(RuntimeError):
    """API leg unusable (missing configuration, transport or payload error)."""


@dataclass(frozen=True)
class ApiEndpointConfig:
    """Base URL, key and model of one OpenAI-compatible endpoint."""

    base_url: str
    api_key: str
    model: str


def _setting(name: str) -> str:
    return str(getattr(flowsettings, name, "") or "").strip()


def grove_embedding_provider() -> str:
    """Embedding source: ``local`` (default, bge-small-zh) or ``api``."""
    return _setting("KH_GROVE_EMBEDDING_PROVIDER").lower() or DEFAULT_EMBEDDING_PROVIDER


def embedding_api_config() -> ApiEndpointConfig:
    """Configured /embeddings endpoint; raises when a KH_GROVE_* var is empty."""
    return _endpoint_config("KH_GROVE_EMBEDDING")


def rerank_api_config() -> ApiEndpointConfig:
    """Configured /rerank endpoint; raises when a KH_GROVE_* var is empty."""
    return _endpoint_config("KH_GROVE_RERANK")


def _endpoint_config(prefix: str) -> ApiEndpointConfig:
    values = {
        name: _setting(f"{prefix}_{name}") for name in ("API_BASE", "API_KEY", "MODEL")
    }
    missing = [f"{prefix}_{name}" for name, value in values.items() if not value]
    if missing:
        raise GroveApiError("missing env setting(s): " + ", ".join(missing))
    return ApiEndpointConfig(
        base_url=values["API_BASE"],
        api_key=values["API_KEY"],
        model=values["MODEL"],
    )


def _normalized(vector: np.ndarray) -> np.ndarray:
    """L2-normalize one embedding.

    The faiss backend ranks with an L2 index over everything in one store, so
    index and query vectors must share a norm basis. The local bge path embeds
    with ``normalize_embeddings=True``; the API returns unit vectors today, and
    normalizing keeps that contract even if a model does not.
    """
    vector = np.asarray(vector, dtype=np.float32)
    norm = float(np.linalg.norm(vector))
    return vector / norm if norm else vector


def _post_json(
    session: requests.Session, url: str, payload: dict, timeout: float
) -> dict:
    try:
        response = session.post(url, json=payload, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise GroveApiError(f"POST {url} failed: {exc}") from exc
    try:
        return response.json()
    except ValueError as exc:
        raise GroveApiError(f"POST {url} returned non-JSON body: {exc}") from exc


class OpenAICompatibleEmbedder:
    """``generate_embeddings`` adapter over an OpenAI-compatible /embeddings.

    Implements the duck-typed embedder contract of
    ``semantica.vector_store.VectorStore``: a single string returns a 1D array,
    a list returns a 2D array in input order.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = EMBEDDING_TIMEOUT,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._timeout = timeout
        self._dimension: Optional[int] = None
        self._session = requests.Session()
        self._session.headers.update(
            {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        )

    @property
    def name(self) -> str:
        return self.model

    @property
    def dimension(self) -> int:
        """Output dimension, detected with one probe call on first use."""
        if self._dimension is None:
            self._dimension = int(self._embed(["dimension probe"])[0].shape[0])
        return self._dimension

    def generate_embeddings(
        self, data: Any, data_type: Optional[str] = None, **options: Any
    ) -> np.ndarray:
        if data_type not in (None, "text"):
            raise GroveApiError(f"unsupported data type: {data_type}")
        if isinstance(data, str):
            return self._embed([data])[0]

        texts = [str(item) for item in data]
        if not texts:
            return np.zeros((0, self.dimension), dtype=np.float32)
        vectors: list[np.ndarray] = []
        for start in range(0, len(texts), EMBEDDING_BATCH_SIZE):
            vectors.extend(self._embed(texts[start : start + EMBEDDING_BATCH_SIZE]))
        return np.asarray(vectors, dtype=np.float32)

    def _embed(self, texts: list[str]) -> list[np.ndarray]:
        payload = {"model": self.model, "input": list(texts)}
        body = _post_json(
            self._session, f"{self.base_url}/embeddings", payload, self._timeout
        )
        items = body.get("data")
        if not isinstance(items, list):
            raise GroveApiError(f"{self.base_url}/embeddings returned no data list")
        ordered = sorted(items, key=lambda item: int(item.get("index", 0)))
        if len(ordered) != len(texts):
            raise GroveApiError(
                f"{self.base_url}/embeddings returned {len(ordered)} vectors "
                f"for {len(texts)} inputs"
            )
        vectors = []
        for item in ordered:
            embedding = item.get("embedding")
            if not embedding:
                raise GroveApiError(
                    f"{self.base_url}/embeddings returned an item without "
                    f"an embedding vector"
                )
            vectors.append(_normalized(embedding))
        self._dimension = int(vectors[0].shape[0])
        return vectors


class OpenAICompatibleReranker:
    """``predict(pairs)`` adapter over an OpenAI-compatible /rerank.

    ``relevance_score`` is already in 0..1, the same semantics as the sigmoid
    of the local cross-encoder, so scores are used unchanged.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = RERANK_TIMEOUT,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._timeout = timeout
        self._session = requests.Session()
        self._session.headers.update(
            {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        )

    @property
    def name(self) -> str:
        return self.model

    def predict(
        self, pairs: list[tuple[str, str]], batch_size: int = 16, **kwargs: Any
    ) -> list[float]:
        """Relevance scores for (query, document) pairs, input order kept."""
        scores = [0.0] * len(pairs)
        by_query: dict[str, list[int]] = {}
        for position, (query, _document) in enumerate(pairs):
            by_query.setdefault(query, []).append(position)
        for query, positions in by_query.items():
            documents = [pairs[position][1] for position in positions]
            for start in range(0, len(documents), batch_size):
                chunk = documents[start : start + batch_size]
                for offset, score in enumerate(self._rerank(query, chunk)):
                    scores[positions[start + offset]] = score
        return scores

    def _rerank(self, query: str, documents: list[str]) -> list[float]:
        payload = {"model": self.model, "query": query, "documents": list(documents)}
        body = _post_json(
            self._session, f"{self.base_url}/rerank", payload, self._timeout
        )
        results = body.get("results")
        if not isinstance(results, list):
            raise GroveApiError(f"{self.base_url}/rerank returned no results list")
        scores = [0.0] * len(documents)
        scored: set[int] = set()
        for result in results:
            index = int(result.get("index", -1))
            if 0 <= index < len(documents):
                scores[index] = float(result.get("relevance_score", 0.0))
                scored.add(index)
        if len(scored) != len(documents):
            # A partial response would leave unstored documents at 0.0 and so
            # silently re-rank them last; fail instead and let the caller fall
            # back to the local backend.
            raise GroveApiError(
                f"{self.base_url}/rerank scored {len(scored)} of "
                f"{len(documents)} documents"
            )
        return scores
