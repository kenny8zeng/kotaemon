"""The embedding guard must block semantica's silent random/hash fallback.

semantica falls back to hash vectors when the local model cannot be loaded and
``VectorStore`` substitutes random vectors when the embedder raises. Both look
healthy from the UI while retrieval returns noise, so the Grove adapter refuses
to index or query unless a probe embedding proves the real model answers with
the dimension the faiss index was built for.
"""

import numpy as np
import pytest
from ktem.index.file.semantica.pipelines import (
    SEMANTICA_EMBEDDING_DIM,
    GroveEmbeddingError,
    verify_embedder,
)


class _StubEmbedder:
    """Minimal embedder double: ``generate_embeddings`` + semantica's method flag."""

    def __init__(self, dimension: int, method: str = "sentence_transformers"):
        self.dimension = dimension
        self.method = method

    def get_text_method(self) -> str:
        return self.method

    def generate_embeddings(self, data, data_type=None, **options):
        if isinstance(data, str):
            return np.ones(self.dimension, dtype=np.float32)
        return np.ones((len(data), self.dimension), dtype=np.float32)


class _RaisingEmbedder(_StubEmbedder):
    """Model load succeeded but inference fails (e.g. a broken checkpoint)."""

    def generate_embeddings(self, data, data_type=None, **options):
        raise RuntimeError("model inference blew up")


def test_wrong_dimension_is_blocked():
    """A 384-dim embedder cannot fill a 512-dim faiss index; block it early."""
    embedder = _StubEmbedder(dimension=384)

    with pytest.raises(GroveEmbeddingError) as excinfo:
        verify_embedder(embedder, SEMANTICA_EMBEDDING_DIM)

    message = str(excinfo.value)
    assert "384-dim" in message and "512-dim" in message
    assert "阻断随机向量兜底" in message
    assert "HF_HOME" in message


def test_semantica_fallback_method_is_blocked():
    """semantica reports a failed model load as method == "fallback"."""
    embedder = _StubEmbedder(dimension=SEMANTICA_EMBEDDING_DIM, method="fallback")

    with pytest.raises(GroveEmbeddingError) as excinfo:
        verify_embedder(embedder, SEMANTICA_EMBEDDING_DIM)

    assert "fallback" in str(excinfo.value)


def test_failing_probe_is_blocked():
    """An embedder that raises must not be replaced by random vectors."""
    embedder = _RaisingEmbedder(dimension=SEMANTICA_EMBEDDING_DIM)

    with pytest.raises(GroveEmbeddingError) as excinfo:
        verify_embedder(embedder, SEMANTICA_EMBEDDING_DIM)

    assert "probe embedding failed" in str(excinfo.value)
    assert "model inference blew up" in str(excinfo.value)


def test_healthy_embedder_passes_and_returns_dimension():
    """A real 512-dim model passes the guard, once, without raising."""
    embedder = _StubEmbedder(dimension=SEMANTICA_EMBEDDING_DIM)

    assert verify_embedder(embedder, SEMANTICA_EMBEDDING_DIM) == 512


def test_api_style_embedder_without_method_flag_passes():
    """The API adapter has no semantica method flag; the probe decides."""

    class _ApiLike(_StubEmbedder):
        get_text_method = None

    assert verify_embedder(_ApiLike(dimension=768), 768) == 768
