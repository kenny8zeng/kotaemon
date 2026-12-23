"""Tests for the per-kb graph retrieval switch (GRAPH-SWITCH).

The switch ``graph_retrieval_enabled`` gates both extraction on new imports and
query-time graph recall (G2 merge). Off must stay exactly the baseline vector
path; on must degrade to that same path whenever the graph is unreachable, has
no candidates, or the candidates are outside the caller's document scope.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from types import SimpleNamespace

import pytest
from ktem.graph_retrieval import (
    GRAPH_RETRIEVAL_ENABLED,
    LEGACY_OBIE_ENABLED,
    resolve_graph_retrieval_enabled,
)

# ---------------------------------------------------------------------------
# switch resolution / admin settings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (None, False),
        ({}, False),
        ({GRAPH_RETRIEVAL_ENABLED: True}, True),
        ({GRAPH_RETRIEVAL_ENABLED: False}, False),
        ({LEGACY_OBIE_ENABLED: True}, True),
        ({LEGACY_OBIE_ENABLED: False}, False),
        ({GRAPH_RETRIEVAL_ENABLED: False, LEGACY_OBIE_ENABLED: True}, False),
        ({GRAPH_RETRIEVAL_ENABLED: True, LEGACY_OBIE_ENABLED: False}, True),
    ],
)
def test_resolve_graph_retrieval_enabled_with_legacy_alias(config, expected):
    assert resolve_graph_retrieval_enabled(config) is expected


def test_admin_settings_expose_the_new_switch_only():
    from ktem.index.file.semantica.index import SemanticaFileIndex

    settings = SemanticaFileIndex.get_admin_settings()
    assert GRAPH_RETRIEVAL_ENABLED in settings
    assert LEGACY_OBIE_ENABLED not in settings
    switch = settings[GRAPH_RETRIEVAL_ENABLED]
    assert switch["component"] == "checkbox"
    assert switch["value"] is False
    assert "图检索" in switch["name"]
    assert "不自动补图" in switch["info"]
    assert "scripts/obie_extract_kb.py" in switch["info"]


def test_index_wires_switch_into_indexing_and_retrieval_pipelines(monkeypatch):
    from ktem.index.file import FileIndex
    from ktem.index.file.semantica.index import SemanticaFileIndex

    monkeypatch.setattr(
        FileIndex,
        "get_indexing_pipeline",
        lambda self, settings, user_id: SimpleNamespace(),
    )
    monkeypatch.setattr(
        FileIndex,
        "get_retriever_pipelines",
        lambda self, settings, user_id, selected=None: [SimpleNamespace()],
    )
    index = object.__new__(SemanticaFileIndex)
    index.id = 2

    index.config = {LEGACY_OBIE_ENABLED: True, "obie_ontology": "{}"}
    indexing = SemanticaFileIndex.get_indexing_pipeline(index, {}, None)
    retriever = SemanticaFileIndex.get_retriever_pipelines(index, {}, None)[0]
    assert indexing.obie_enabled is True
    assert indexing.collection_name == "kh_index_2"
    assert retriever.graph_retrieval_enabled is True
    assert retriever.collection_name == "kh_index_2"

    # The new key wins over the legacy alias when both are present.
    index.config = {
        GRAPH_RETRIEVAL_ENABLED: False,
        LEGACY_OBIE_ENABLED: True,
        "obie_ontology": "{}",
    }
    indexing = SemanticaFileIndex.get_indexing_pipeline(index, {}, None)
    retriever = SemanticaFileIndex.get_retriever_pipelines(index, {}, None)[0]
    assert indexing.obie_enabled is False
    assert retriever.graph_retrieval_enabled is False


def test_panel_shows_effective_value_for_legacy_configs():
    from ktem.index.file.semantica.ui import OBIE_SETTINGS, SemanticaIndexPage

    assert GRAPH_RETRIEVAL_ENABLED in OBIE_SETTINGS
    assert LEGACY_OBIE_ENABLED not in OBIE_SETTINGS

    page = object.__new__(SemanticaIndexPage)
    page._index = SimpleNamespace(config={LEGACY_OBIE_ENABLED: True})
    assert page._current(GRAPH_RETRIEVAL_ENABLED) is True

    page._index = SimpleNamespace(
        config={GRAPH_RETRIEVAL_ENABLED: False, LEGACY_OBIE_ENABLED: True}
    )
    assert page._current(GRAPH_RETRIEVAL_ENABLED) is False


def test_saving_panel_does_not_backfill_or_touch_the_graph(monkeypatch):
    """Toggling the switch only persists config; no extraction is started."""
    from ktem.index.file.semantica import pipelines, ui

    updated: dict = {}

    class _FakeSession:
        def __init__(self, engine):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeIndexManager:
        def __init__(self, session):
            pass

        def update_index(self, index_id, name, config):
            updated.update(config)

    calls: list[str] = []
    monkeypatch.setattr("sqlmodel.Session", _FakeSession)
    monkeypatch.setattr("ktem.index.manager.IndexManager", _FakeIndexManager)
    monkeypatch.setattr(
        pipelines, "run_extraction", lambda *a, **k: calls.append("extract")
    )
    monkeypatch.setattr(
        pipelines, "_get_graph_store", lambda *a, **k: calls.append("graph")
    )

    page = object.__new__(ui.SemanticaIndexPage)
    page._index = SimpleNamespace(
        id=2,
        name="kb2",
        config={
            LEGACY_OBIE_ENABLED: True,
            "obie_ontology": "{}",
            "obie_business_scenario": "old",
            "obie_ontology_prompt": "",
        },
    )
    page.obie_business_scenario = SimpleNamespace(value="scenario")
    page.obie_ontology_prompt = SimpleNamespace(value="")
    page.graph_retrieval_enabled = SimpleNamespace(value=False)

    assert page._save("{}", False) == ""
    assert updated[GRAPH_RETRIEVAL_ENABLED] is False
    assert resolve_graph_retrieval_enabled(updated) is False
    assert calls == []


# ---------------------------------------------------------------------------
# extraction gate
# ---------------------------------------------------------------------------


def test_start_extraction_logs_when_enabled_without_ontology(monkeypatch, caplog):
    from ktem.index.file.semantica import pipelines
    from ktem.index.file.semantica.pipelines import SemanticaIndexPipeline

    calls: list[tuple] = []
    monkeypatch.setattr(
        pipelines, "run_extraction", lambda *args, **kwargs: calls.append(args)
    )
    pipeline = SemanticaIndexPipeline(loader=None, splitter=None, embedding=None)
    pipeline.collection_name = "kh_index_9911"
    pipeline.obie_enabled = True
    pipeline.obie_ontology = ""
    chunk = SimpleNamespace(doc_id="c1", text="文本")

    with caplog.at_level(logging.INFO):
        assert pipeline._start_obie_extraction("f1", [chunk]) is False
    assert calls == []
    assert "no ontology is configured" in caplog.text


# ---------------------------------------------------------------------------
# retrieval: baseline and G2 merge
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_graph_caches(monkeypatch):
    from ktem.index.file.semantica import pipelines

    monkeypatch.setattr(pipelines, "_semantica_entity_names", {})


class _FakeVectorStore:
    def __init__(self, results: list[dict]):
        self.results = results
        self.calls: list[tuple[str, int]] = []

    def search(self, text: str, limit: int):
        self.calls.append((text, limit))
        return self.results[:limit]


class _FakeGraphStore:
    def __init__(
        self,
        *,
        entity_names=None,
        neighbors=None,
        mention_files=None,
        fail_on=None,
    ):
        self.entity_names = entity_names or []
        self.neighbors = neighbors or []
        self.mention_files = mention_files or []
        self.fail_on = fail_on
        self.calls: list[tuple[str, dict]] = []

    def execute_query(self, query: str, params=None):
        from ktem.index.file.semantica import pipelines

        self.calls.append((query, dict(params or {})))
        if self.fail_on == query:
            raise RuntimeError("graph unavailable")
        if query == pipelines.GRAPH_ENTITY_NAMES_QUERY:
            return {"records": [[name] for name in self.entity_names]}
        if query == pipelines.GRAPH_NEIGHBOR_NAMES_QUERY:
            return {"records": [[name] for name in self.neighbors]}
        if query == pipelines.GRAPH_MENTION_FILES_QUERY:
            return {"records": [[file_id] for file_id in self.mention_files]}
        raise AssertionError(f"unexpected graph query: {query}")


def _result(file_id: str, chunk_id: str, score: float, text: str = "text"):
    return {
        "metadata": {
            "file_id": file_id,
            "file_name": f"{file_id}.md",
            "page_label": "1",
            "chunk_id": chunk_id,
            "text": text,
        },
        "score": score,
    }


def _wire_store(monkeypatch, vector_store, graph_store):
    from ktem.index.file.semantica import pipelines

    monkeypatch.setattr(
        pipelines, "_verified_vector_store", lambda collection: vector_store
    )
    monkeypatch.setattr(
        pipelines, "_get_graph_store", lambda collection: graph_store
    )


def test_switch_off_is_exactly_the_vector_baseline(monkeypatch):
    from ktem.index.file.semantica import pipelines

    vector_store = _FakeVectorStore(
        [
            _result("f2", "out", 0.99),
            _result("f1", "c1", 0.9),
            _result("f1", "c2", 0.8),
        ]
    )
    graph_calls: list[str] = []

    def _boom(*args, **kwargs):
        graph_calls.append("graph")
        raise AssertionError("graph must not be touched when the switch is off")

    monkeypatch.setattr(
        pipelines, "_verified_vector_store", lambda collection: vector_store
    )
    monkeypatch.setattr(pipelines, "_get_graph_store", _boom)

    pipeline = pipelines.SemanticaRetrievalPipeline(
        collection_name="kh_index_2", top_k=2, use_reranking=False
    )
    assert pipeline.graph_retrieval_enabled is False
    docs = pipeline.run("退货政策", doc_ids=["f1"])

    assert vector_store.calls == [("退货政策", 50)]
    assert graph_calls == []
    assert [doc.metadata["chunk_id"] for doc in docs] == ["c1", "c2"]
    assert docs[0].metadata == {
        "file_id": "f1",
        "file_name": "f1.md",
        "page_label": "1",
        "chunk_id": "c1",
    }
    assert docs[0].text == "text"
    assert docs[0].score == pytest.approx(0.9)


def test_graph_hit_merges_candidates_with_scope_and_dedup(monkeypatch):
    from ktem.index.file.semantica import pipelines

    results = [_result("f_outside", "out", 0.998)]
    results += [
        _result("f_base", f"b{i}", 0.99 - i * 0.001) for i in range(50)
    ]
    results += [
        _result("f_candidate", "c1", 0.995),
        _result("f_candidate", "b0", 0.999),
        _result("f_candidate", "c2", 0.1),
    ]
    vector_store = _FakeVectorStore(results)
    graph_store = _FakeGraphStore(
        entity_names=["退货政策", "保修政策"],
        neighbors=["保修政策", "退"],
        mention_files=["f_candidate", "f_outside"],
    )
    _wire_store(monkeypatch, vector_store, graph_store)

    pipeline = pipelines.SemanticaRetrievalPipeline(
        collection_name="kh_index_2--api-qwen",
        top_k=4,
        use_reranking=False,
        graph_retrieval_enabled=True,
    )
    docs = pipeline.run("退货政策怎么用", doc_ids=["f_base", "f_candidate"])

    # One vector search with expanded recall (50 * 4), not two searches.
    assert vector_store.calls == [("退货政策怎么用", 200)]
    graph_queries = [query for query, _ in graph_store.calls]
    assert graph_queries.count(pipelines.GRAPH_ENTITY_NAMES_QUERY) == 1
    neighbor_params = next(
        params
        for query, params in graph_store.calls
        if query == pipelines.GRAPH_NEIGHBOR_NAMES_QUERY
    )
    assert neighbor_params == {"c": "kh_index_2", "names": ["退货政策"]}
    mention_params = next(
        params
        for query, params in graph_store.calls
        if query == pipelines.GRAPH_MENTION_FILES_QUERY
    )
    # 1-hop neighbor kept, single-character neighbor dropped; graph name strips
    # the embedding suffix.
    assert mention_params == {
        "c": "kh_index_2",
        "names": ["退货政策", "保修政策"],
    }

    # Candidate beyond the baseline top-50 is merged (c1), duplicate chunk b0
    # keeps its higher score, and out-of-scope f_outside never appears.
    assert [doc.metadata["chunk_id"] for doc in docs] == [
        "b0",
        "c1",
        "b1",
        "b2",
    ]
    assert docs[0].score == pytest.approx(0.999)
    assert docs[0].metadata["file_id"] == "f_candidate"
    assert all(doc.metadata["file_id"] != "f_outside" for doc in docs)


def test_graph_candidate_outside_scope_does_not_expand(monkeypatch):
    from ktem.index.file.semantica import pipelines

    results = [_result("f_base", f"b{i}", 0.9 - i * 0.001) for i in range(60)]
    results.append(_result("f_outside", "out", 0.99))
    vector_store = _FakeVectorStore(results)
    graph_store = _FakeGraphStore(
        entity_names=["退货政策"], mention_files=["f_outside"]
    )
    _wire_store(monkeypatch, vector_store, graph_store)

    pipeline = pipelines.SemanticaRetrievalPipeline(
        collection_name="kh_index_2",
        top_k=2,
        use_reranking=False,
        graph_retrieval_enabled=True,
    )
    docs = pipeline.run("退货政策", doc_ids=["f_base"])

    # Candidate file not in selected doc_ids -> baseline limit, baseline docs.
    assert vector_store.calls == [("退货政策", 50)]
    assert [doc.metadata["chunk_id"] for doc in docs] == ["b0", "b1"]
    assert all(doc.metadata["file_id"] == "f_base" for doc in docs)


def test_graph_error_falls_back_to_baseline(monkeypatch, caplog):
    from ktem.index.file.semantica import pipelines

    results = [_result("f_base", f"b{i}", 0.9 - i * 0.001) for i in range(2)]
    vector_store = _FakeVectorStore(results)

    def _broken_graph(collection):
        raise RuntimeError("falkordb down")

    monkeypatch.setattr(
        pipelines, "_verified_vector_store", lambda collection: vector_store
    )
    monkeypatch.setattr(pipelines, "_get_graph_store", _broken_graph)
    pipeline = pipelines.SemanticaRetrievalPipeline(
        collection_name="kh_index_4",
        top_k=2,
        use_reranking=False,
        graph_retrieval_enabled=True,
    )
    with caplog.at_level(logging.WARNING):
        docs = pipeline.run("退货政策", doc_ids=["f_base"])

    assert vector_store.calls == [("退货政策", 50)]
    assert [doc.metadata["chunk_id"] for doc in docs] == ["b0", "b1"]
    assert "falling back to baseline retrieval" in caplog.text


def test_no_linked_entity_uses_baseline_without_extra_graph_queries(monkeypatch):
    from ktem.index.file.semantica import pipelines

    vector_store = _FakeVectorStore([_result("f_base", "b0", 0.9)])
    graph_store = _FakeGraphStore(entity_names=["完全无关的实体"])
    _wire_store(monkeypatch, vector_store, graph_store)
    pipeline = pipelines.SemanticaRetrievalPipeline(
        collection_name="kh_index_3",
        top_k=1,
        use_reranking=False,
        graph_retrieval_enabled=True,
    )
    docs = pipeline.run("退货政策", doc_ids=["f_base"])

    assert vector_store.calls == [("退货政策", 50)]
    assert [doc.metadata["chunk_id"] for doc in docs] == ["b0"]
    assert [query for query, _ in graph_store.calls] == [
        pipelines.GRAPH_ENTITY_NAMES_QUERY
    ]


def test_entity_name_cache_is_reused_and_bounded(monkeypatch):
    from ktem.index.file.semantica import pipelines

    results = [_result("f_base", "b0", 0.9)]
    vector_store = _FakeVectorStore(results)
    graph_store = _FakeGraphStore(
        entity_names=["退货政策"], mention_files=["f_base"]
    )
    _wire_store(monkeypatch, vector_store, graph_store)
    pipeline = pipelines.SemanticaRetrievalPipeline(
        collection_name="kh_index_2",
        top_k=1,
        use_reranking=False,
        graph_retrieval_enabled=True,
    )
    pipeline.run("退货政策", doc_ids=["f_base"])
    pipeline.run("退货政策", doc_ids=["f_base"])

    queries = Counter(query for query, _ in graph_store.calls)
    assert queries[pipelines.GRAPH_ENTITY_NAMES_QUERY] == 1

    now = time.monotonic()
    pipelines._semantica_entity_names.clear()
    for idx in range(pipelines.GRAPH_ENTITY_CACHE_MAX_COLLECTIONS):
        pipelines._semantica_entity_names[f"c{idx}"] = (now - idx, ["x"])
    pipelines._collection_entity_names("new-collection")
    assert len(pipelines._semantica_entity_names) == (
        pipelines.GRAPH_ENTITY_CACHE_MAX_COLLECTIONS
    )
    assert "new-collection" in pipelines._semantica_entity_names
    assert "c15" not in pipelines._semantica_entity_names


def test_lexical_link_both_directions_and_min_length():
    from ktem.index.file.semantica import pipelines

    names = ["退货政策", "退", "保修政策说明"]
    linked = pipelines._link_graph_entities("退货政策是什么", names)
    assert linked == ["退货政策"]
    assert "退" not in linked
    assert "保修政策说明" not in linked

    linked_reverse = pipelines._link_graph_entities("保修", names)
    assert linked_reverse == ["保修政策说明"]


def test_service_retrieve_wires_per_kb_switch(monkeypatch):
    from ktem.api.service import KnowledgeBaseService
    from ktem.index.file.semantica import pipelines

    captured: dict = {}

    class _FakeRetriever:
        def __init__(self, top_k=5, use_reranking=True):
            captured["top_k"] = top_k
            captured["use_reranking"] = use_reranking

        def run(self, query, doc_ids=None):
            captured["graph_retrieval_enabled"] = self.graph_retrieval_enabled
            captured["query"] = query
            captured["doc_ids"] = doc_ids
            return []

    monkeypatch.setattr(pipelines, "SemanticaRetrievalPipeline", _FakeRetriever)
    service = object.__new__(KnowledgeBaseService)
    descriptor = SimpleNamespace(
        kb_id="2",
        index=SimpleNamespace(config={LEGACY_OBIE_ENABLED: True}),
        vectors=SimpleNamespace(collection="kh_index_2"),
    )
    options = {
        "query": "退货政策",
        "top_k": 3,
        "rerank": False,
        "file_ids": ["f1"],
    }
    assert service._retrieve(descriptor, options) == []
    assert captured["graph_retrieval_enabled"] is True
    assert captured["doc_ids"] == ["f1"]

    descriptor.index.config = {GRAPH_RETRIEVAL_ENABLED: False}
    service._retrieve(descriptor, options)
    assert captured["graph_retrieval_enabled"] is False
