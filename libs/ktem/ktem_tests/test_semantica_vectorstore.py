"""Unit tests for the thinned SemanticaVectorStore adapter (docs/VECTOR_BACKEND.md §3).

The adapter is exercised against a fake semantica ``VectorStore`` injected
through ``vectorstore.build_vector_store``; no vector backend or graph server
is touched.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

import pytest
from ktem.index.file.semantica import vectorstore
from ktem.index.file.semantica.vectorstore import SemanticaVectorStore
from llama_index.core.vector_stores.types import (
    FilterCondition,
    FilterOperator,
    MetadataFilter,
    MetadataFilters,
    VectorStoreQueryMode,
)


class _FakeSemanticaStore:
    """Records the semantica surface calls the adapter makes."""

    def __init__(
        self,
        hits: list[dict[str, Any]] | None = None,
        vectors: dict[str, list[float]] | None = None,
        metadata: dict[str, dict[str, Any]] | None = None,
        count: int | None = None,
        stats: dict[str, Any] | None = None,
        iterated_ids: list[str] | None = None,
        iterate_error: Exception | None = None,
    ):
        self.hits = list(hits or [])
        self.vectors = dict(vectors or {})
        self.metadata = dict(metadata or {})
        self._count = count
        self._stats = stats
        self._iterated_ids = iterated_ids
        self._iterate_error = iterate_error
        self._backend_store = (
            SimpleNamespace(get_stats=lambda: self._stats)
            if self._stats is not None
            else None
        )
        self.search_limits: list[int] = []
        self.store_vectors_calls: list[dict[str, Any]] = []
        self.delete_vectors_calls: list[list[str]] = []
        self.get_vector_ids: list[str] = []
        self.get_metadata_ids: list[str] = []
        self.events: list[str] = []

    def store_vectors(self, vectors, metadata=None, **options):
        self.store_vectors_calls.append(
            {"vectors": vectors, "metadata": metadata, **options}
        )
        return options.get("ids") or ["generated"]

    def search_vectors(self, query_vector, k=10, **options):
        self.search_limits.append(k)
        self.events.append("search")
        return self.hits[:k]

    def get_vector(self, vector_id):
        self.get_vector_ids.append(vector_id)
        vector = self.vectors.get(vector_id)
        return vector

    def get_metadata(self, vector_id):
        self.get_metadata_ids.append(vector_id)
        self.events.append("get_metadata")
        return self.metadata.get(vector_id)

    def delete_vectors(self, vector_ids, **options):
        self.delete_vectors_calls.append(list(vector_ids))
        self.events.append("delete_vectors")
        return True

    def count(self):
        if self._count is None:
            raise NotImplementedError("backend store has no count()")
        return self._count

    def iter_vectors(self, batch_size=500):
        if self._iterate_error is not None:
            raise self._iterate_error
        for vector_id in self._iterated_ids or []:
            yield {"id": vector_id, "metadata": {}, "vector": None}


def _install(monkeypatch, store: _FakeSemanticaStore) -> dict[str, Any]:
    """Route the adapter's factory call to ``store``; returns captured kwargs."""
    captured: dict[str, Any] = {}

    def _fake_build_vector_store(*, collection_name, dimension, embedder):
        captured["collection_name"] = collection_name
        captured["dimension"] = dimension
        captured["embedder"] = embedder
        return store

    monkeypatch.setattr(vectorstore, "build_vector_store", _fake_build_vector_store)
    return captured


def _hit(
    hit_id: str,
    file_id: str,
    score: float = 0.5,
    chunk_id: str | None = None,
    vector: list[float] | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {"file_id": file_id}
    if chunk_id is not None:
        metadata["chunk_id"] = chunk_id
    return {"id": hit_id, "score": score, "metadata": metadata, "vector": vector}


def _silence_graph(monkeypatch, vs: SemanticaVectorStore) -> list[tuple]:
    """Record graph mirror calls instead of dialing FalkorDB."""
    mirrored: list[tuple] = []
    monkeypatch.setattr(
        vs,
        "_mirror_chunks_to_graph",
        lambda ids, metas, texts: mirrored.append((ids, metas, texts)),
    )
    return mirrored


# -- the legacy direct backend client is gone ---------------------------------


def test_module_does_not_import_a_backend_client():
    source = inspect.getsource(vectorstore)

    assert "qdrant_client" not in source
    assert "QdrantClient" not in source
    assert "from qdrant" not in source


# -- construction through the shared factory ----------------------------------


def test_init_is_lazy_and_add_builds_through_the_factory_with_real_dimension(
    monkeypatch,
):
    store = _FakeSemanticaStore()
    captured = _install(monkeypatch, store)
    vs = SemanticaVectorStore(collection_name="index_7")
    assert captured == {}, "construction must not build before a dimension is known"

    _silence_graph(monkeypatch, vs)
    ids = vs.add(
        [[0.1, 0.2, 0.3, 0.4]],
        metadatas=[{"file_id": "f1"}],
        ids=["c1"],
    )

    assert ids == ["c1"]
    assert captured == {
        "collection_name": "index_7",
        "dimension": 4,
        "embedder": None,
    }
    assert len(store.store_vectors_calls) == 1
    call = store.store_vectors_calls[0]
    assert call["vectors"] == [[0.1, 0.2, 0.3, 0.4]]
    assert call["metadata"] == [{"file_id": "f1"}]
    assert call["ids"] == ["c1"]


def test_init_dimension_and_embedder_are_forwarded(monkeypatch):
    store = _FakeSemanticaStore(count=0)
    captured = _install(monkeypatch, store)
    embedder = object()
    vs = SemanticaVectorStore("kh_index_2", dimension=8, embedder=embedder)

    vs.count()

    assert captured == {
        "collection_name": "kh_index_2",
        "dimension": 8,
        "embedder": embedder,
    }


def test_unknown_backend_whitelisted_not_wired_still_raises(monkeypatch):
    """The factory's own failures propagate; the adapter never falls back."""
    monkeypatch.setattr(
        vectorstore,
        "build_vector_store",
        lambda **kwargs: (_ for _ in ()).throw(NotImplementedError("not wired")),
    )
    vs = SemanticaVectorStore("index_1")

    with pytest.raises(NotImplementedError, match="not wired"):
        vs.count()


def test_add_accepts_document_with_embedding_and_cleans_metadata(monkeypatch):
    store = _FakeSemanticaStore()
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")
    mirrored = _silence_graph(monkeypatch, vs)
    item = SimpleNamespace(
        embedding=[0.5, 0.5],
        metadata={"file_id": "f9", "tags": ["a", "b"]},
        text="chunk text",
    )

    ids = vs.add([item], ids=None)

    assert len(ids) == 1 and ids[0]
    call = store.store_vectors_calls[0]
    assert call["metadata"] == [{"file_id": "f9", "tags": '["a", "b"]'}]
    assert mirrored == [
        ([ids[0]], [{"file_id": "f9", "tags": ["a", "b"]}], ["chunk text"])
    ]


def test_add_without_items_does_not_build(monkeypatch):
    store = _FakeSemanticaStore()
    captured = _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    assert vs.add([]) == []
    assert captured == {}


# -- query: recall more, post-filter, then trim --------------------------------


def test_query_post_filters_file_scope_after_over_recall(monkeypatch):
    hits = [
        _hit("c1", "f1", 0.9),
        _hit("c2", "f2", 0.8),
        _hit("c3", "f3", 0.7),
        _hit("c4", "f2", 0.6),
    ]
    store = _FakeSemanticaStore(
        hits=hits, vectors={hit["id"]: [1.0, 2.0] for hit in hits}
    )
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    vectors, scores, out_ids = vs.query(
        [0.1, 0.2],
        top_k=2,
        filters=MetadataFilters(
            filters=[
                MetadataFilter(key="file_id", value=["f2"], operator=FilterOperator.IN)
            ]
        ),
    )

    assert out_ids == ["c2", "c4"]
    assert scores == [0.8, 0.6]
    assert vectors == [[1.0, 2.0], [1.0, 2.0]]
    assert store.search_limits == [max(2 * 4, 64)], "must over-recall first"
    assert "f1" not in {store.metadata.get(i, {}).get("file_id") for i in out_ids}


def test_query_recalls_again_until_enough_scope_matches(monkeypatch):
    hits = [_hit(f"c{i}", "f1", 0.9 - i / 1000) for i in range(90)]
    hits.append(_hit("c-last", "f-last", 0.5))
    hits.extend(_hit(f"tail{i}", "f1", 0.4) for i in range(20))
    store = _FakeSemanticaStore(hits=hits, vectors={"c-last": [3.0]})
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    vectors, scores, out_ids = vs.query(
        [0.1, 0.2],
        top_k=1,
        filters=MetadataFilter(
            key="file_id", value=["f-last"], operator=FilterOperator.IN
        ),
    )

    assert out_ids == ["c-last"]
    assert store.search_limits == [64, 128], "second recall must be wider"
    assert vectors == [[3.0]]
    assert scores == [0.5]


def test_query_post_filters_ids_and_doc_ids_by_chunk_id(monkeypatch):
    hits = [
        _hit("c1", "f1", 0.9, chunk_id="c1"),
        _hit("c2", "f1", 0.8, chunk_id="chunk-2"),
        _hit("c3", "f1", 0.7),
    ]
    store = _FakeSemanticaStore(hits=hits, vectors={"c2": [1.0], "c3": [2.0]})
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    _, _, by_ids = vs.query([0.1], top_k=5, ids=["c2"])
    _, _, by_doc_ids = vs.query([0.1], top_k=5, doc_ids=["c3"])

    assert by_ids == ["c2"], "ids match the chunk_id metadata field"
    assert by_doc_ids == ["c3"], "doc_ids match the stored chunk id"
    assert store.search_limits == [max(5 * 4, 64), max(5 * 4, 64)]


def test_query_honors_or_filter_condition(monkeypatch):
    hits = [_hit("c1", "f1", 0.9), _hit("c2", "f2", 0.8), _hit("c3", "f3", 0.7)]
    store = _FakeSemanticaStore(hits=hits, vectors={hit["id"]: [1.0] for hit in hits})
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    _, _, out_ids = vs.query(
        [0.1],
        top_k=5,
        filters=MetadataFilters(
            filters=[
                MetadataFilter(key="file_id", value="f1", operator=FilterOperator.EQ),
                MetadataFilter(key="file_id", value="f3", operator=FilterOperator.EQ),
            ],
            condition=FilterCondition.OR,
        ),
    )

    assert out_ids == ["c1", "c3"]


def test_query_rejects_unsupported_filter_operator(monkeypatch):
    store = _FakeSemanticaStore()
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    with pytest.raises(NotImplementedError, match="NE"):
        vs.query(
            [0.1],
            top_k=1,
            filters=MetadataFilter(
                key="file_id", value="f1", operator=FilterOperator.NE
            ),
        )


def test_query_raises_on_mmr_and_raw_where(monkeypatch):
    store = _FakeSemanticaStore()
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    with pytest.raises(NotImplementedError, match="MMR"):
        vs.query([0.1], top_k=1, mode=VectorStoreQueryMode.MMR)
    with pytest.raises(NotImplementedError, match="where"):
        vs.query([0.1], top_k=1, where={"$and": []})


# -- delete -------------------------------------------------------------------


def test_delete_resolves_file_ids_before_deleting_and_cleans_graph(monkeypatch):
    store = _FakeSemanticaStore(
        metadata={"c1": {"file_id": "f1"}, "c2": {"file_id": "f1"}}
    )
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")
    graph_calls: list[tuple] = []

    def _fake_delete_graph(collection_name, file_ids):
        graph_calls.append((collection_name, list(file_ids)))
        return {"f1": 2}

    monkeypatch.setattr(
        vectorstore, "_delete_graph_nodes_for_files", _fake_delete_graph
    )

    vs.delete(["c1", "c2"])

    assert store.delete_vectors_calls == [["c1", "c2"]]
    assert store.get_metadata_ids == ["c1", "c2"]
    assert store.events.index("get_metadata") < store.events.index("delete_vectors")
    assert graph_calls == [("index_1", ["f1"])]


def test_delete_without_ids_is_a_noop(monkeypatch):
    store = _FakeSemanticaStore()
    captured = _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    vs.delete([])

    assert captured == {}
    assert store.delete_vectors_calls == []


# -- count ----------------------------------------------------------------------


def test_count_uses_store_count_when_available(monkeypatch):
    store = _FakeSemanticaStore(count=5)
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    assert vs.count() == 5


def test_count_falls_back_to_backend_stats(monkeypatch):
    store = _FakeSemanticaStore(count=None, stats={"points_count": 3})
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    assert vs.count() == 3


def test_count_falls_back_to_enumerating_stored_ids(monkeypatch):
    store = _FakeSemanticaStore(iterated_ids=["c1", "c2"])
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    assert vs.count() == 2


def test_count_reports_zero_for_a_collection_that_cannot_be_enumerated(monkeypatch):
    store = _FakeSemanticaStore(
        iterate_error=RuntimeError("Collection not initialized")
    )
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")

    assert vs.count() == 0


# -- drop -----------------------------------------------------------------------


def test_drop_deletes_every_enumerated_vector_and_clears_graph(monkeypatch):
    store = _FakeSemanticaStore(iterated_ids=["c1", "c2", "c3"])
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")
    graph_calls: list[str] = []
    monkeypatch.setattr(
        vectorstore,
        "_delete_collection_graph",
        lambda name: graph_calls.append(name) or 3,
    )

    vs.drop()

    assert store.delete_vectors_calls == [["c1", "c2", "c3"]]
    assert graph_calls == ["index_1"]


def test_drop_with_nothing_enumerated_still_clears_graph(monkeypatch):
    store = _FakeSemanticaStore(
        iterate_error=RuntimeError("Collection not initialized")
    )
    _install(monkeypatch, store)
    vs = SemanticaVectorStore("index_1")
    graph_calls: list[str] = []
    monkeypatch.setattr(
        vectorstore,
        "_delete_collection_graph",
        lambda name: graph_calls.append(name) or 0,
    )

    vs.drop()

    assert store.delete_vectors_calls == []
    assert graph_calls == ["index_1"]
