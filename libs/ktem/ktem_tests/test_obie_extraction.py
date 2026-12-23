"""Tests for the OBIE extraction wiring (A1-A4).

No network, no FalkorDB and no real model: the chat session, the graph store
and the pipeline thread are fakes, so the tests pin prompt rendering, response
parsing, the ontology gate, MERGE/cleanup Cypher, idempotency and the
``obie_enabled=false`` no-op.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest
from ktem.index.file.semantica.obie.extractor import (
    ObiChatClient,
    ObiExtractionError,
    ObiModelConfig,
    build_extraction_prompt,
    extraction_schema_from_ontology,
    first_json_value,
    obi_model_config,
    ontology_glosses,
    ontology_prompt_block,
    parse_extraction_response,
)
from ktem.index.file.semantica.obie.runner import ObieChunk, run_extraction
from ktem.index.file.semantica.obie.validator import validate_extraction
from ktem.index.file.semantica.obie.writer import (
    DELETE_COLLECTION_ENTITIES_QUERY,
    DELETE_FILE_MENTIONS_QUERY,
    DELETE_FILE_RELATIONS_QUERY,
    FIND_ORPHAN_ENTITIES_QUERY,
    MERGE_ENTITIES_QUERY,
    MERGE_MENTIONS_QUERY,
    ObieGraphWriter,
    entity_biz_id,
    merge_relations_query,
    normalize_entity_name,
    safe_relationship_type,
)

ONTOLOGY = {
    "name": "AftersalesPolicy",
    "base_uri": "https://example.org/ontology/",
    "classes": [
        {"name": "Policy", "label": "政策条款", "comment": "退货、保修等规则"},
        {"name": "Product", "label": "商品"},
        {"name": "TimeWindow", "label": "时间窗口", "comment": "期限类约束"},
    ],
    "properties": [
        {
            "name": "hasTimeWindow",
            "domain": ["Policy"],
            "range": ["TimeWindow"],
            "label": "期限",
        },
        {
            "name": "appliesTo",
            "domain": ["Policy"],
            "range": ["Product"],
            "label": "适用于",
        },
    ],
    "competency_questions": ["退货期限是多久？"],
}


# ---------------------------------------------------------------------------
# extractor
# ---------------------------------------------------------------------------


def test_ontology_prompt_block_lists_classes_predicates_and_glosses():
    schema = extraction_schema_from_ontology(ONTOLOGY)
    block = ontology_prompt_block(schema, ontology_glosses(ONTOLOGY))

    assert "允许的实体类型" in block
    assert "- Policy：政策条款 — 退货、保修等规则" in block
    assert "- Product：商品" in block
    # domain/range constraints are rendered verbatim for the model
    assert "- hasTimeWindow[Policy -> TimeWindow]：期限" in block
    assert "- appliesTo[Policy -> Product]：适用于" in block


def test_build_prompt_injects_ontology_block_and_chunk():
    schema = extraction_schema_from_ontology(ONTOLOGY)
    block = ontology_prompt_block(schema, ontology_glosses(ONTOLOGY))
    prompt = build_extraction_prompt("退货需在 30 天内提出。", block)

    assert block in prompt
    assert "退货需在 30 天内提出。" in prompt
    assert "entity.label 必须逐字等于" in prompt
    # A5: entity names must be short canonical noun phrases, with examples.
    assert "简洁规范的名词短语" in prompt
    assert "≤20 字" in prompt
    assert "12 元基础运费" in prompt
    assert "七天无理由退货" in prompt


def test_parse_extraction_response_accepts_fences_prose_and_raw_newlines():
    payload = {
        "entities": [
            {"text": "退货条款", "label": "Policy", "confidence": 0.9},
            {"text": " ", "label": "Policy"},  # dropped
        ],
        "relations": [
            {
                "subject": "退货条款",
                "predicate": "hasTimeWindow",
                "object": "30 天",
            },
            {"subject": "x", "predicate": "", "object": "y"},  # dropped
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False)
    for text in (
        json.dumps(payload, ensure_ascii=False),
        "```json\n" + raw + "\n```",
        "好的，下面是抽取结果：\n" + raw + "\n以上满足约束。",
    ):
        parsed = parse_extraction_response(text)
        assert parsed is not None
        assert parsed["entities"] == [
            {"text": "退货条款", "label": "Policy", "confidence": 0.9}
        ]
        assert parsed["relations"] == [
            {"subject": "退货条款", "predicate": "hasTimeWindow", "object": "30 天"}
        ]

    with_newline = '{"entities":[{"text":"第一行\n第二行","label":"Policy"}],"relations":[]}'
    parsed = parse_extraction_response(with_newline)
    assert parsed is not None
    assert parsed["entities"][0]["text"] == "第一行\n第二行"

    assert parse_extraction_response("抱歉，我无法完成。") is None


def test_first_json_value_prefers_entity_payload_over_fragment():
    text = '示例 {"foo": 1} 之后 {"entities": [], "relations": []}'
    assert first_json_value(text) == {"entities": [], "relations": []}


def test_model_config_defaults_to_chat_and_obi_overrides(monkeypatch):
    for name in (
        "GROVE_OBIE_API_BASE",
        "GROVE_OBIE_API_KEY",
        "GROVE_OBIE_MODEL",
        "GROVE_CHAT_API_BASE",
        "GROVE_CHAT_API_KEY",
        "GROVE_CHAT_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    assert obi_model_config() is None

    monkeypatch.setenv("GROVE_CHAT_API_BASE", "http://chat/v1/")
    monkeypatch.setenv("GROVE_CHAT_API_KEY", "chat-key")
    monkeypatch.setenv("GROVE_CHAT_MODEL", "qwen3.8-27b")
    config = obi_model_config()
    assert config == ObiModelConfig("http://chat/v1", "chat-key", "qwen3.8-27b")

    monkeypatch.setenv("GROVE_OBIE_API_BASE", "http://obie/v1")
    monkeypatch.setenv("GROVE_OBIE_API_KEY", "obie-key")
    monkeypatch.setenv("GROVE_OBIE_MODEL", "obie-model")
    assert obi_model_config() == ObiModelConfig(
        "http://obie/v1", "obie-key", "obie-model"
    )


class _FakeResponse:
    def __init__(self, content: str, status: int = 200, usage: dict | None = None):
        self.status_code = status
        self._content = content
        self._usage = usage or {}

    def json(self):
        return {
            "choices": [{"message": {"content": self._content}}],
            "usage": self._usage,
        }


class _FakeSession:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.posts: list[dict] = []

    def post(self, url, json=None, timeout=None):
        self.posts.append({"url": url, "json": json, "timeout": timeout})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _client(outcomes, **kwargs):
    session = _FakeSession(outcomes)
    client = ObiChatClient(
        ObiModelConfig("http://model/v1", "sk-secret", "m"),
        retry_delay=0,
        session=session,
        **kwargs,
    )
    return client, session


def test_client_sends_temperature_zero_and_counts_tokens():
    content = json.dumps(
        {
            "entities": [{"text": "退货条款", "label": "Policy"}],
            "relations": [],
        },
        ensure_ascii=False,
    )
    client, session = _client(
        [_FakeResponse(content, usage={"prompt_tokens": 12, "completion_tokens": 8})]
    )
    result = client.extract_json("prompt-text")

    assert result["entities"] == [{"text": "退货条款", "label": "Policy"}]
    assert session.posts[0]["url"] == "http://model/v1/chat/completions"
    assert session.posts[0]["json"]["temperature"] == 0
    assert session.posts[0]["json"]["messages"][0]["content"] == "prompt-text"
    assert client.prompt_tokens == 12
    assert client.completion_tokens == 8
    assert client.total_tokens == 20
    assert client.calls == 1


def test_client_retries_once_on_non_json_and_reports_failure_without_key():
    good = json.dumps({"entities": [], "relations": []})
    client, session = _client(
        [_FakeResponse("不是 JSON"), _FakeResponse(good)], retries=1
    )
    assert client.extract_json("p") == {"entities": [], "relations": []}
    assert len(session.posts) == 2
    assert client.calls == 2

    failing, session = _client(
        [RuntimeError("gateway down"), _FakeResponse("", status=500)], retries=1
    )
    with pytest.raises(ObiExtractionError) as excinfo:
        failing.extract_json("p")
    assert len(session.posts) == 2
    assert "sk-secret" not in str(excinfo.value)


# ---------------------------------------------------------------------------
# validator
# ---------------------------------------------------------------------------


def test_validator_keeps_conforming_items_and_reports_rejections():
    schema = extraction_schema_from_ontology(ONTOLOGY)
    chunk = "退货条款需在 30 天内提出，适用于所有商品，另见附录。"
    raw_entities = [
        {"text": "退货条款", "label": "Policy"},
        {"text": "30 天", "label": "TimeWindow"},
        {"text": "商品", "label": "Product"},
        {"text": "附录", "label": "Bogus"},  # unknown class -> dropped
    ]
    raw_relations = [
        {
            "subject": "退货条款",
            "predicate": "hasTimeWindow",
            "object": "30 天",
            "confidence": 0.9,
        },
        {
            "subject": "退货条款",
            "predicate": "appliesTo",
            "object": "30 天",  # TimeWindow is not in range [Product]
            "confidence": 0.8,
        },
        {
            "subject": "退货条款",
            "predicate": "madeUpPredicate",
            "object": "商品",
        },
        {
            "subject": "退货条款",
            "predicate": "hasTimeWindow",
            "object": "不存在的实体",  # endpoint cannot be resolved
        },
    ]

    result = validate_extraction(schema, raw_entities, raw_relations, chunk)

    assert [entity.text for entity in result.entities] == [
        "退货条款",
        "30 天",
        "商品",
    ]
    assert [relation.predicate for relation in result.relations] == ["hasTimeWindow"]
    assert result.counts["entities_kept"] == 3
    assert result.counts["entities_rejected"] == 1
    assert result.counts["relations_kept"] == 1
    assert result.counts["relations_rejected"] == 3
    assert result.rejected_total == 4

    reasons = [item.reason for item in result.rejected]
    assert any("类型 Bogus 不在本体" in reason for reason in reasons)
    assert any("range 违规" in reason for reason in reasons)
    assert any("谓词 madeUpPredicate 不在本体" in reason for reason in reasons)
    assert any("端点无法解析" in reason for reason in reasons)
    # Semantica's SchemaValidator really ran (metrics present).
    assert result.entity_metrics.get("in_vocabulary") == 3
    assert result.relation_metrics.get("conforming") == 1


def test_reject_reason_names_domain_violation():
    schema = extraction_schema_from_ontology(ONTOLOGY)
    raw_entities = [
        {"text": "30 天", "label": "TimeWindow"},
        {"text": "商品", "label": "Product"},
    ]
    result = validate_extraction(
        schema,
        raw_entities,
        [{"subject": "30 天", "predicate": "appliesTo", "object": "商品"}],
        "30 天内适用于商品",
    )
    assert result.relations == []
    assert "domain 违规" in result.rejected[0].reason


# ---------------------------------------------------------------------------
# writer
# ---------------------------------------------------------------------------


class FakeGraphStore:
    def __init__(self, orphans=None):
        self.orphans = list(orphans or [])
        self.calls: list[tuple[str, dict]] = []

    def execute_query(self, query, params=None):
        params = params or {}
        self.calls.append((query, params))
        if "RETURN e.biz_id" in query:
            return {"records": [[item] for item in self.orphans]}
        if "DELETE m RETURN count(m)" in query:
            return {"records": [[3]]}
        if "DELETE r RETURN count(r)" in query:
            return {"records": [[2]]}
        return {"records": [[1]]}


def test_normalize_name_and_biz_id():
    assert normalize_entity_name("  退货   条款  ") == "退货 条款"
    assert normalize_entity_name("  Return  Policy ") == "return policy"
    # A5: quotes/book-title marks, edge punctuation and a trailing 的 are dropped.
    assert normalize_entity_name("“七天无理由退货”。") == "七天无理由退货"
    assert normalize_entity_name("《退货政策》") == "退货政策"
    assert normalize_entity_name(" 整车的 ") == "整车"
    assert normalize_entity_name("Soleil01 美国认证") == "soleil01 美国认证"
    assert (
        entity_biz_id("kh_index_2", "Policy", " Return  Policy ")
        == "kh_index_2:entity:Policy:return policy"
    )
    assert safe_relationship_type("hasTimeWindow") == "hasTimeWindow"
    assert safe_relationship_type("has time-window") == "has_time_window"
    assert safe_relationship_type("9lives") == "_9lives"
    assert safe_relationship_type("") == "RELATED"


def test_write_chunk_merges_idempotently_and_dedupes_rows():
    store = FakeGraphStore()
    writer = ObieGraphWriter("kh_index_2", store=store)
    entities = [
        {"name": "退货条款", "ontology_class": "Policy"},
        {"name": "退货条款", "ontology_class": "Policy"},  # duplicate in payload
        {"name": "30 天", "ontology_class": "TimeWindow"},
    ]
    relations = [
        {
            "subject": "退货条款",
            "subject_class": "Policy",
            "predicate": "hasTimeWindow",
            "object": "30 天",
            "object_class": "TimeWindow",
            "confidence": 0.9,
        },
        # same triple repeated in the same chunk
        {
            "subject": "退货条款",
            "subject_class": "Policy",
            "predicate": "hasTimeWindow",
            "object": "30 天",
            "object_class": "TimeWindow",
            "confidence": 0.9,
        },
    ]
    first = writer.write_chunk("f1", "kh_index_2:f1:chunk-1", entities, relations)
    second = writer.write_chunk("f1", "kh_index_2:f1:chunk-1", entities, relations)

    assert first == {"entities": 2, "mentions": 2, "relations": 1}
    assert second == first

    queries = [query for query, _ in store.calls]
    assert queries[0] == MERGE_ENTITIES_QUERY
    assert queries[1] == MERGE_MENTIONS_QUERY
    assert queries[2] == merge_relations_query("hasTimeWindow")
    # Every write is a MERGE (never CREATE), so repeating it is idempotent.
    assert all("MERGE" in query for query in queries)
    assert not any("CREATE (" in query for query in queries)
    assert "`hasTimeWindow`" in queries[2]

    entity_rows = store.calls[0][1]["rows"]
    assert {row["biz_id"] for row in entity_rows} == {
        "kh_index_2:entity:Policy:退货条款",
        "kh_index_2:entity:TimeWindow:30 天",
    }
    mention_rows = store.calls[1][1]["rows"]
    assert {row["chunk_biz_id"] for row in mention_rows} == {"kh_index_2:f1:chunk-1"}
    relation_rows = store.calls[2][1]["rows"]
    assert len(relation_rows) == 1
    assert relation_rows[0]["collection"] == "kh_index_2"
    assert relation_rows[0]["file_id"] == "f1"
    assert relation_rows[0]["chunk_biz_id"] == "kh_index_2:f1:chunk-1"


def test_write_chunk_merges_entity_names_that_normalize_to_same_biz_id():
    store = FakeGraphStore()
    writer = ObieGraphWriter("kh_index_3", store=store)
    entities = [
        {"name": "“UL 2272”", "ontology_class": "Certification"},
        {"name": "UL  2272。", "ontology_class": "Certification"},
        {"name": "UL 2272", "ontology_class": "SpecParameter"},
    ]
    result = writer.write_chunk("f1", "kh_index_3:f1:c1", entities, [])

    assert result == {"entities": 2, "mentions": 2, "relations": 0}
    rows = store.calls[0][1]["rows"]
    assert {row["biz_id"] for row in rows} == {
        "kh_index_3:entity:Certification:ul 2272",
        "kh_index_3:entity:SpecParameter:ul 2272",
    }
    # The stored display name is the cleaned form, not the quoted/punctuated raw.
    assert {row["name"] for row in rows} == {"UL 2272"}


def test_delete_file_extraction_cleans_mentions_relations_and_orphans():
    store = FakeGraphStore(orphans=["kh_index_2:entity:Policy:孤儿"])
    writer = ObieGraphWriter("kh_index_2", store=store)

    result = writer.delete_file_extraction("f1")

    assert result == {"mentions": 3, "relations": 2, "entities": 1}
    queries = [query for query, _ in store.calls]
    assert queries[0] == DELETE_FILE_MENTIONS_QUERY
    assert queries[1] == DELETE_FILE_RELATIONS_QUERY
    assert queries[2] == FIND_ORPHAN_ENTITIES_QUERY
    assert "DETACH DELETE" in queries[3]
    assert store.calls[0][1] == {"c": "kh_index_2", "fid": "f1"}
    assert store.calls[1][1] == {"c": "kh_index_2", "fid": "f1"}
    assert store.calls[2][1] == {"c": "kh_index_2"}
    assert store.calls[3][1] == {"biz_id": "kh_index_2:entity:Policy:孤儿"}
    # Cleanup is scoped by collection and file_id — never a global wipe.
    assert "file_id = $fid" in DELETE_FILE_RELATIONS_QUERY
    assert "r.collection = $c" in DELETE_FILE_RELATIONS_QUERY


def test_delete_collection_extraction_scoped_to_collection():
    store = FakeGraphStore()
    writer = ObieGraphWriter("kh_index_2", store=store)
    assert writer.delete_collection_extraction() == 1
    assert store.calls == [(DELETE_COLLECTION_ENTITIES_QUERY, {"c": "kh_index_2"})]


# ---------------------------------------------------------------------------
# runner (orchestration + obie.complete event)
# ---------------------------------------------------------------------------


class ScriptedClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts: list[str] = []
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.calls = 0

    def extract_json(self, prompt):
        self.prompts.append(prompt)
        self.calls += 1
        self.prompt_tokens += 10
        self.completion_tokens += 5
        outcome = self.responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_run_extraction_writes_validated_graph_and_emits_event(caplog):
    store = FakeGraphStore()
    client = ScriptedClient(
        [
            {
                "entities": [
                    {"text": "退货条款", "label": "Policy"},
                    {"text": "30 天", "label": "TimeWindow"},
                    {"text": "附录", "label": "Bogus"},
                ],
                "relations": [
                    {
                        "subject": "退货条款",
                        "predicate": "hasTimeWindow",
                        "object": "30 天",
                    },
                    {
                        "subject": "退货条款",
                        "predicate": "appliesTo",
                        "object": "30 天",  # range violation
                    },
                ],
            }
        ]
    )
    chunks = [
        ObieChunk(
            chunk_biz_id="kh_index_2:f1:chunk-1",
            text="退货条款需在 30 天内提出。",
            file_id="f1",
        )
    ]
    caplog.set_level(logging.INFO, logger="ktem.semantica")

    stats = run_extraction(
        ONTOLOGY, chunks, collection="kh_index_2", store=store, client=client
    )

    assert stats.chunks == 1
    assert stats.entities == 2
    assert stats.relations == 1
    assert stats.rejected == 2
    assert stats.tokens == 15
    assert stats.chunks_failed == 0
    assert stats.write_errors == 0
    # The ontology vocabulary reached the model prompt.
    assert "Policy" in client.prompts[0]
    assert "hasTimeWindow[Policy -> TimeWindow]" in client.prompts[0]

    event = None
    for record in caplog.records:
        payload = json.loads(record.getMessage())
        if payload.get("event") == "obie.complete":
            event = payload
    assert event is not None
    assert event["collection"] == "kh_index_2"
    assert event["file_id"] == "f1"
    for key in ("chunks", "entities", "relations", "rejected", "tokens", "ms"):
        assert key in event
    assert event["entities"] == 2
    assert event["relations"] == 1
    assert event["rejected"] == 2
    assert event["tokens"] == 15


def test_run_extraction_isolates_chunk_failure_and_truncates(monkeypatch):
    store = FakeGraphStore()
    client = ScriptedClient(
        [
            ObiExtractionError("gateway failed"),
            {"entities": [{"text": "商品", "label": "Product"}], "relations": []},
        ]
    )
    monkeypatch.setenv("GROVE_OBIE_CONCURRENCY", "1")
    monkeypatch.setenv("GROVE_OBIE_MAX_CHUNKS", "1")
    chunks = [
        ObieChunk("kh_index_2:f1:c1", "第一块", "f1"),
        ObieChunk("kh_index_2:f1:c2", "第二块", "f1"),
    ]

    stats = run_extraction(
        ONTOLOGY,
        chunks,
        collection="kh_index_2",
        store=store,
        client=client,
        emit_event=False,
    )

    # max_chunks=1 processed only the first chunk (which failed); the second
    # chunk was counted as skipped, not sent to the model.
    assert len(client.prompts) == 1
    assert stats.chunks_failed == 1
    assert stats.chunks == 0
    assert stats.chunks_skipped == 1
    assert store.calls == []


def test_run_extraction_missing_model_config_is_a_noop(monkeypatch):
    for name in (
        "GROVE_OBIE_API_BASE",
        "GROVE_OBIE_API_KEY",
        "GROVE_OBIE_MODEL",
        "GROVE_CHAT_API_BASE",
        "GROVE_CHAT_API_KEY",
        "GROVE_CHAT_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    store = FakeGraphStore()
    stats = run_extraction(
        ONTOLOGY,
        [ObieChunk("kh_index_2:f1:c1", "文本", "f1")],
        collection="kh_index_2",
        store=store,
        emit_event=False,
    )
    assert stats.skipped_reason == "model-not-configured"
    assert stats.chunks == 0
    assert store.calls == []


def test_run_extraction_reset_files_clears_previous_extraction_first():
    store = FakeGraphStore()
    client = ScriptedClient(
        [{"entities": [{"text": "商品", "label": "Product"}], "relations": []}]
    )
    run_extraction(
        ONTOLOGY,
        [ObieChunk("kh_index_2:f1:c1", "商品", "f1")],
        collection="kh_index_2",
        store=store,
        client=client,
        emit_event=False,
        reset_files=True,
    )
    queries = [query for query, _ in store.calls]
    assert queries[0] == DELETE_FILE_MENTIONS_QUERY
    assert queries[1] == DELETE_FILE_RELATIONS_QUERY
    assert MERGE_ENTITIES_QUERY in queries
    assert MERGE_MENTIONS_QUERY in queries


# ---------------------------------------------------------------------------
# pipeline wiring: delete path + obie_enabled no-op
# ---------------------------------------------------------------------------


def test_delete_graph_nodes_for_files_also_cleans_obie_extraction(monkeypatch):
    from ktem.index.file.semantica import pipelines

    store = FakeGraphStore()
    monkeypatch.setattr(pipelines, "_get_graph_store", lambda name: store)

    counts = pipelines._delete_graph_nodes_for_files("kh_index_2", ["f1"])

    assert counts == {"f1": 1}
    queries = [query for query, _ in store.calls]
    assert pipelines.DELETE_FILE_GRAPH_NODES_QUERY in queries
    assert DELETE_FILE_MENTIONS_QUERY in queries
    assert DELETE_FILE_RELATIONS_QUERY in queries
    assert FIND_ORPHAN_ENTITIES_QUERY in queries


def test_delete_collection_graph_also_removes_entities(monkeypatch):
    from ktem.index.file.semantica import pipelines

    store = FakeGraphStore()
    monkeypatch.setattr(pipelines, "_get_graph_store", lambda name: store)

    pipelines._delete_collection_graph("kh_index_2")

    queries = [query for query, _ in store.calls]
    assert pipelines.DELETE_COLLECTION_GRAPH_NODES_QUERY in queries
    assert DELETE_COLLECTION_ENTITIES_QUERY in queries


def test_start_obie_extraction_is_noop_when_disabled_or_without_ontology(monkeypatch):
    from ktem.index.file.semantica import pipelines
    from ktem.index.file.semantica.pipelines import SemanticaIndexPipeline

    calls: list[tuple] = []
    monkeypatch.setattr(
        pipelines, "run_extraction", lambda *args, **kwargs: calls.append(args)
    )

    pipeline = SemanticaIndexPipeline(loader=None, splitter=None, embedding=None)
    pipeline.collection_name = "kh_index_9911"
    pipeline.obie_ontology = json.dumps(ONTOLOGY)
    pipeline.obie_enabled = False
    chunk = SimpleNamespace(doc_id="c1", text="文本")

    assert pipeline._start_obie_extraction("f1", [chunk]) is False
    assert calls == []

    pipeline.obie_enabled = True
    pipeline.obie_ontology = ""
    assert pipeline._start_obie_extraction("f1", [chunk]) is False
    assert calls == []


def test_start_obie_extraction_spawns_background_run_with_chunk_coordinates(
    monkeypatch,
):
    from ktem.index.file.semantica import pipelines
    from ktem.index.file.semantica.pipelines import SemanticaIndexPipeline

    calls: list[dict] = []
    threads: list[dict] = []

    class _SyncThread:
        def __init__(self, target=None, name="", daemon=False):
            threads.append({"name": name, "daemon": daemon})
            self._target = target

        def start(self):
            assert self._target is not None
            self._target()

    monkeypatch.setattr(pipelines.threading, "Thread", _SyncThread)
    monkeypatch.setattr(
        pipelines,
        "obi_model_config",
        lambda: ObiModelConfig("http://model/v1", "key", "m"),
    )

    def _fake_run(ontology, chunks, *, collection=None, **kwargs):
        calls.append(
            {"ontology": ontology, "chunks": list(chunks), "collection": collection}
        )

    monkeypatch.setattr(pipelines, "run_extraction", _fake_run)

    pipeline = SemanticaIndexPipeline(loader=None, splitter=None, embedding=None)
    pipeline.collection_name = "kh_index_9911"
    pipeline.obie_enabled = True
    pipeline.obie_ontology = json.dumps(ONTOLOGY)
    chunk = SimpleNamespace(doc_id="c1", text="退货条款需在 30 天内提出")

    assert pipeline._start_obie_extraction("f1", [chunk]) is True
    assert threads == [{"name": "grove-obie", "daemon": True}]
    assert calls[0]["collection"] == "kh_index_9911"
    assert calls[0]["chunks"] == [
        ObieChunk(
            chunk_biz_id="kh_index_9911:f1:c1",
            text="退货条款需在 30 天内提出",
            file_id="f1",
        )
    ]


# ---------------------------------------------------------------------------
# descriptor schema_version
# ---------------------------------------------------------------------------


def _descriptor_row(config: dict):
    from ktem.api.index_store import IndexRow

    return IndexRow(
        kb_id="2",
        name="知识库 2",
        index_type="ktem.index.file.semantica.SemanticaFileIndex",
        config=config,
    )


def _build_descriptor(monkeypatch, config: dict, graph_nodes: int = 5):
    from ktem.api import descriptor
    from ktem.api.config import GroveApiSettings
    from ktem.api.index_store import VectorLegFacts

    monkeypatch.setattr(descriptor, "doc_count", lambda kb_id: 1)
    monkeypatch.setattr(
        descriptor, "kb_timestamps", lambda row: ("2026-12-01T00:00:00+08:00",) * 2
    )
    monkeypatch.setattr(
        descriptor,
        "_source_timestamps",
        lambda kb_id: (None, None),
    )
    monkeypatch.setattr(
        descriptor,
        "_vector_leg",
        lambda settings, row: VectorLegFacts(
            backend="qdrant",
            endpoint="http://qdrant.test:6333",
            collection="kh_index_2",
            dimension=512,
            distance="cosine",
            point_count=5,
            graph_name="kh_index_2",
        ),
    )
    monkeypatch.setattr(
        descriptor, "graph_facts", lambda settings, graph_name: graph_nodes
    )
    monkeypatch.setattr(
        descriptor,
        "_reranker_capability",
        lambda settings: (
            "degraded",
            {"enabled": False, "backend": None, "model": None},
        ),
    )
    monkeypatch.setattr(descriptor, "_issue_version", lambda row, digest: 1)
    settings = GroveApiSettings(
        api_key="test-key-not-a-real-secret-0123456789",
        vector_backend="qdrant",
        qdrant_url="http://qdrant.test:6333",
        graph_host="graph.test",
    )
    return descriptor.build_descriptor(settings, _descriptor_row(config))


def test_backfill_script_dry_run_counts_chunks_and_gates_obie_enabled(
    monkeypatch, capsys
):
    import importlib.util
    from pathlib import Path

    from ktem.index.file.semantica import pipelines

    script_path = Path(__file__).resolve().parents[3] / "scripts" / "obie_extract_kb.py"
    spec = importlib.util.spec_from_file_location("obie_extract_kb", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    from ktem.api import index_store

    config = {
        "obie_enabled": False,
        "obie_ontology": json.dumps(ONTOLOGY, ensure_ascii=False),
    }
    monkeypatch.setattr(
        index_store,
        "load_index_row",
        lambda kb_id: SimpleNamespace(kb_id=kb_id, config=config),
    )
    store = FakeGraphStore()

    def _execute(query, params=None):
        if "RETURN n.biz_id, n.text, n.file_id, n.file_name" in query:
            return {
                "records": [
                    ["kh_index_2:f2:c2", "第二块", "f2", "b.md"],
                    ["kh_index_2:f1:c1", "第一块", "f1", "a.md"],
                ]
            }
        return store.execute_query(query, params)

    store.execute_query = _execute
    monkeypatch.setattr(pipelines, "_get_graph_store", lambda name: store)

    assert module.main(["--kb-id", "2", "--dry-run"]) == 2
    assert "obie_enabled=false" in capsys.readouterr().err

    config["obie_enabled"] = True
    # --rebuild must not wipe anything on a dry run.
    assert module.main(["--kb-id", "2", "--dry-run", "--rebuild"]) == 0
    out = capsys.readouterr().out
    assert "2 chunk(s), 2 file(s)" in out
    assert "将处理 2 个 chunk" in out
    # dry-run never talks to the model or writes to the graph.
    assert store.calls == []


def test_backfill_script_rebuild_clears_collection_before_extracting(
    monkeypatch, capsys
):
    import importlib.util
    from pathlib import Path

    from ktem.index.file.semantica import pipelines
    from ktem.index.file.semantica.obie import extractor as obie_extractor
    from ktem.index.file.semantica.obie import runner as obie_runner
    from ktem.index.file.semantica.obie.writer import DELETE_COLLECTION_ENTITIES_QUERY

    script_path = Path(__file__).resolve().parents[3] / "scripts" / "obie_extract_kb.py"
    spec = importlib.util.spec_from_file_location(
        "obie_extract_kb_rebuild", script_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    from ktem.api import index_store

    config = {
        "obie_enabled": True,
        "obie_ontology": json.dumps(ONTOLOGY, ensure_ascii=False),
    }
    monkeypatch.setattr(
        index_store,
        "load_index_row",
        lambda kb_id: SimpleNamespace(kb_id=kb_id, config=config),
    )

    class _RebuildClient:
        prompt_tokens = 10
        completion_tokens = 5
        calls = 1

        def extract_json(self, prompt):
            return {
                "entities": [{"text": "退货条款", "label": "Policy"}],
                "relations": [],
            }

    store = FakeGraphStore()
    base_execute = store.execute_query

    def _execute(query, params=None):
        if "RETURN n.biz_id, n.text, n.file_id, n.file_name" in query:
            return {"records": [["kh_index_2:f1:c1", "退货需在 30 天内提出。", "f1", "a.md"]]}
        return base_execute(query, params)

    store.execute_query = _execute
    monkeypatch.setattr(pipelines, "_get_graph_store", lambda name: store)
    monkeypatch.setattr(obie_runner, "ObiChatClient", lambda cfg: _RebuildClient())

    # A missing model config must fail before anything is wiped.
    monkeypatch.setattr(obie_extractor, "obi_model_config", lambda: None)
    monkeypatch.setattr(obie_runner, "obi_model_config", lambda: None)
    assert module.main(["--kb-id", "2", "--rebuild"]) == 2
    assert store.calls == []
    capsys.readouterr()

    model_config = ObiModelConfig(
        base_url="http://model.test/v1", api_key="test-key", model="test-model"
    )
    monkeypatch.setattr(obie_extractor, "obi_model_config", lambda: model_config)
    monkeypatch.setattr(obie_runner, "obi_model_config", lambda: model_config)
    assert module.main(["--kb-id", "2", "--rebuild"]) == 0
    out = capsys.readouterr().out
    assert "rebuild: 已清理 1 个 GroveEntity" in out
    # The collection wipe runs first, before any MERGE of the new extraction.
    assert store.calls[0] == (DELETE_COLLECTION_ENTITIES_QUERY, {"c": "kh_index_2"})
    assert any("MERGE (e:GroveEntity" in query for query, _ in store.calls[1:])

    # Without --rebuild the collection is not wiped.
    store.calls.clear()
    assert module.main(["--kb-id", "2"]) == 0
    assert all(query != DELETE_COLLECTION_ENTITIES_QUERY for query, _ in store.calls)


def test_descriptor_reports_graph_2_only_when_entity_graph_is_enabled(monkeypatch):
    enabled = _build_descriptor(
        monkeypatch,
        {
            "obie_enabled": True,
            "obie_ontology": json.dumps(ONTOLOGY, ensure_ascii=False),
        },
    )
    assert enabled.body["graph"]["schema_version"] == "grove-graph-2"
    # GroveChunk node count is unchanged; entities are an additive label.
    assert enabled.body["graph"]["node_count"] == 5
    assert enabled.body["graph"]["node_label"] == "GroveChunk"

    disabled_flag = _build_descriptor(
        monkeypatch,
        {
            "obie_enabled": False,
            "obie_ontology": json.dumps(ONTOLOGY, ensure_ascii=False),
        },
    )
    assert disabled_flag.body["graph"]["schema_version"] == "grove-chunk-1"

    no_ontology = _build_descriptor(monkeypatch, {"obie_enabled": True})
    assert no_ontology.body["graph"]["schema_version"] == "grove-chunk-1"

    plain = _build_descriptor(monkeypatch, {})
    assert plain.body["graph"]["schema_version"] == "grove-chunk-1"

    empty_graph = _build_descriptor(
        monkeypatch,
        {
            "obie_enabled": True,
            "obie_ontology": json.dumps(ONTOLOGY, ensure_ascii=False),
        },
        graph_nodes=0,
    )
    assert empty_graph.body["graph"]["schema_version"] is None

    # The new switch key and its legacy alias resolve through the same helper.
    new_key_on = _build_descriptor(
        monkeypatch,
        {
            "graph_retrieval_enabled": True,
            "obie_ontology": json.dumps(ONTOLOGY, ensure_ascii=False),
        },
    )
    assert new_key_on.body["graph"]["schema_version"] == "grove-graph-2"
    new_key_wins = _build_descriptor(
        monkeypatch,
        {
            "graph_retrieval_enabled": False,
            "obie_enabled": True,
            "obie_ontology": json.dumps(ONTOLOGY, ensure_ascii=False),
        },
    )
    assert new_key_wins.body["graph"]["schema_version"] == "grove-chunk-1"
