"""Tests for the Grove knowledge-base API (``ktem.api``).

Nothing here talks to a real Qdrant, FalkorDB or model: the store reads live in
``KnowledgeBaseService`` and the HTTP layer lives in ``ktem.api.server``, so a
fake service drives every endpoint and a fake SQLite database backs the parts
that read the index rows for real. That makes the suite a check of *this code*
(auth, error codes, ETag handling, request validation, ontology serialisation)
rather than a check of whether a container happens to be up.

The one thing faked per test and not globally is the index database file: the
descriptor reads and the version-counter write are exercised against a real
SQLite file, because "the counter only moves when the content moves" is a claim
about that write.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from ktem.api import GroveApiSettings, GroveError, create_app
from ktem.api import ontology as ontology_serializer
from ktem.api.descriptor import (
    DEFAULT_TOP_K,
    MAX_TOP_K,
    SUPPORTED_FILTERS,
    build_descriptor,
    retrieval_gate,
    summarize,
)
from ktem.api.errors import (
    ERROR_CODES,
    HTTP_STATUS_FOR_CODE,
    RETRYABLE_CODES,
    error_payload,
    error_response,
)
from ktem.api.index_store import create_index_row
from ktem.api.schema import SCHEMAS, validate_payload
from ktem.api.service import Evidence, Identity, KnowledgeBaseService, authorize
from ktem.api.worker import KbTaskRunner, KbWorker

API_KEY = "test-key-not-a-real-secret-0123456789"

#: Two classes with Chinese labels and ASCII names: the shape that made
#: Semantica's ``to_owl()`` collapse three classes onto one IRI.
ONTOLOGY = {
    "name": "AftersalesPolicy",
    "base_uri": "https://grove.example.org/ontology/aftersales/",
    "version": "2026-11-30",
    "classes": [
        {"name": "ReturnRequest", "label": "退货申请", "comment": "客户提交的退货请求"},
        {"name": "TimeWindow", "label": "时限"},
        {"name": "ShippingFee", "label": "运费"},
    ],
    "properties": [
        {
            "name": "hasReturnWindow",
            "label": "退货期限",
            "domain": ["ReturnRequest"],
            "range": ["TimeWindow"],
        },
        {
            "name": "chargesFee",
            "label": "收取运费",
            "domain": ["ReturnRequest"],
            "range": ["ShippingFee"],
        },
        {
            "name": "windowDays",
            "label": "天数",
            "domain": ["TimeWindow"],
            "range": ["xsd:integer"],
        },
    ],
    "competency_questions": ["退货的运费由谁承担？"],
}


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class _FakeService(KnowledgeBaseService):
    """Service double: no store reads, no retrieval, no model call.

    Overrides only the three seams that would touch the outside world; every
    validation, gating and serialisation path stays the real implementation, so
    a test that passes here is a test about the service's own logic.
    """

    def __init__(self, settings: GroveApiSettings):
        super().__init__(settings)
        self.descriptors: dict[str, Any] = {}
        self.evidence: list[Evidence] = []
        self.answer = "保外维修先检测后报价，检测费 50 元 [1]。"
        self.errors: dict[str, GroveError] = {}
        self.searches: list[dict[str, Any]] = []
        self.health_result: tuple[dict[str, Any], int] = (
            {
                "status": "ok",
                "version": "test",
                "commit": "abc1234",
                "checks": {"qdrant": "ok", "falkordb": "ok", "ontology": "ok"},
            },
            200,
        )

    # -- seams ---------------------------------------------------------

    def descriptor(self, kb_id: str, identity: Any = None):
        ident = self._identity(identity)
        if not ident.in_scope(kb_id):
            raise GroveError("not_found", "knowledge base not found")
        if kb_id in self.errors:
            raise self.errors[kb_id]
        if kb_id not in self.descriptors:
            raise GroveError("not_found", "knowledge base not found")
        return self.descriptors[kb_id]

    def scoped_ids(self, identity: Any = None):
        """The deployment's knowledge bases, standing in for the index database."""
        ident = self._identity(identity)
        return [kb_id for kb_id in self.descriptors if ident.in_scope(kb_id)]

    def _retrieve(self, descriptor, options):
        self.searches.append({"kb_id": descriptor.kb_id, **options})
        return list(self.evidence)

    def _generate_answer(self, query, evidence, answer_options):
        return self.answer

    def health(self):
        return self.health_result


def _descriptor_stub(
    settings: GroveApiSettings,
    kb_id: str = "2",
    *,
    state: str = "ready",
    point_count: int = 42,
    version: int = 7,
    backend: str = "faiss",
    rerank: bool = True,
    ontology: dict | None = None,
    graph_enabled: bool = True,
):
    """A ``Descriptor`` with the shape ``build_descriptor`` produces.

    Built by hand rather than by running ``build_descriptor`` so a test can pin
    a state (rebuilding, degraded) without setting up a store that produces it.
    """
    from ktem.api.descriptor import Descriptor
    from ktem.api.index_store import IndexRow, VectorLegFacts

    idex = IndexRow(
        kb_id=kb_id,
        name=f"知识库 {kb_id}",
        index_type="ktem.index.file.semantica.SemanticaFileIndex",
        config={
            "grove_rebuilding": state == "rebuilding",
            "obie_ontology": (
                json.dumps(ontology, ensure_ascii=False) if ontology else None
            ),
            "obie_ontology_updated_at": "2026-11-30T16:20:00+08:00",
        },
    )
    vectors = VectorLegFacts(
        backend=backend,
        endpoint=None,
        collection=f"kh_index_{kb_id}",
        dimension=512,
        distance="cosine",
        point_count=point_count,
    )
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
    if ontology is not None:
        normalized = ontology_serializer.normalize_ontology(ontology)
        ontology_block = {
            "enabled": True,
            "current_version_id": ontology_serializer.ontology_digest(ontology),
            "version_label": normalized.version,
            "definition_url": (
                f"/kbs/{kb_id}/ontology/versions/"
                f"{ontology_serializer.ontology_digest(ontology)}"
            ),
            "formats": ontology_serializer.available_formats(),
            "class_count": normalized.class_count,
            "property_count": normalized.property_count,
            "updated_at": "2026-11-30T16:20:00+08:00",
        }
    body = {
        "schema_version": "2",
        "kb_id": kb_id,
        "name": idex.name,
        "description": "退货、保修、物流口径",
        "created_at": "2026-11-20T08:12:44+08:00",
        "updated_at": "2026-12-04T10:31:02+08:00",
        "version": version,
        "etag": f'W/"kb-{kb_id}-v{version}-9f3a1c"',
        "state": state,
        "state_reason": None if state == "ready" else "test fixture",
        "index_type": "semantica",
        "doc_count": 2,
        "embedding": {"provider": "local", "model": "BAAI/bge-small-zh-v1.5"},
        "vectors": {
            "backend": vectors.backend,
            "endpoint": vectors.endpoint,
            "collection": vectors.collection,
            "dimension": vectors.dimension,
            "distance": vectors.distance,
            "point_count": vectors.point_count,
        },
        "graph": {
            "enabled": graph_enabled,
            "backend": "falkordb" if graph_enabled else None,
            "endpoint": (
                {"host": "falkordb", "port": 6379, "tls": False, "username": None}
                if graph_enabled
                else None
            ),
            "graph_name": vectors.collection if graph_enabled else None,
            "node_label": "GroveChunk" if graph_enabled else None,
            "schema_version": "grove-chunk-1" if graph_enabled else None,
            "node_count": 42 if graph_enabled else 0,
        },
        "ontology": ontology_block,
        "retrieval": {
            "modes": ["vector", "vector_rerank"] if rerank else ["vector"],
            "default_mode": "vector_rerank" if rerank else "vector",
            "default_top_k": DEFAULT_TOP_K,
            "max_top_k": MAX_TOP_K,
            "max_query_length": 2000,
            "rerank": (
                {"enabled": True, "backend": "onnx", "model": "bge-reranker-base"}
                if rerank
                else {"enabled": False, "backend": None, "model": None}
            ),
            "supported_filters": list(SUPPORTED_FILTERS),
        },
        "access": {
            "direct_access_allowed": settings.allow_direct_access,
            "credential": "none",
            "granted_legs": ["graph"],
            "notes": None,
        },
    }
    return Descriptor(
        kb_id=kb_id,
        body=body,
        index=idex,
        vectors=vectors,
        state=state,
        state_reason=None,
        version=version,
        etag=body["etag"],
    )


def _evidence(count: int = 2) -> list[Evidence]:
    return [
        Evidence(
            chunk_id=f"vec_{position}",
            score=round(0.9 - position * 0.1, 3),
            file_id=f"file-{position}",
            file_name=f"0{position}-售后维修示例.md",
            page_label="",
            text=f"第 {position} 段正文：保外维修先检测后报价。",
            metadata={"collection": "kh_index_2", "chunk_id": f"vec_{position}"},
        )
        for position in range(1, count + 1)
    ]


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def settings() -> GroveApiSettings:
    return GroveApiSettings(
        api_key=API_KEY,
        kb_scope=("2", "5"),
        vector_backend="qdrant",
        qdrant_url="http://qdrant.test:6333",
        graph_host="falkordb.test",
        graph_port=6379,
        chat_api_base="http://model.test/v1",
        chat_api_key="chat-key-not-a-real-secret-0123456789",
        chat_model="qwen3.8-27b",
        validate_responses=True,
    )


@pytest.fixture
def service(settings: GroveApiSettings) -> _FakeService:
    fake = _FakeService(settings)
    fake.descriptors["2"] = _descriptor_stub(settings, "2", ontology=ONTOLOGY)
    fake.descriptors["5"] = _descriptor_stub(
        settings, "5", backend="qdrant", graph_enabled=False
    )
    fake.evidence = _evidence()
    return fake


@pytest.fixture
def client(settings: GroveApiSettings, service: _FakeService) -> TestClient:
    return TestClient(create_app(settings, service, validate_responses=True))


def _auth(token: str = API_KEY) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# authentication and scope
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token-but-long-enough"},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": API_KEY},
    ],
)
def test_missing_or_wrong_token_is_401_with_error_envelope(client, headers):
    response = client.get("/kbs", headers=headers)

    assert response.status_code == 401
    payload = response.json()
    assert payload["error"]["code"] == "unauthorized"
    assert payload["error"]["request_id"].startswith("req_")
    assert payload["error"]["retry_after_seconds"] is None


def test_scope_hides_existence_behind_404_not_403(client):
    """A kb outside the token's scope must be indistinguishable from absent."""
    out_of_scope = client.get("/kbs/9100", headers=_auth())
    never_existed = client.get("/kbs/does-not-exist", headers=_auth())

    assert out_of_scope.status_code == 404
    assert never_existed.status_code == 404
    assert out_of_scope.json()["error"]["code"] == "not_found"
    assert (
        out_of_scope.json()["error"]["message"]
        == never_existed.json()["error"]["message"]
    )


def test_contract_is_served_without_a_token(client, monkeypatch, tmp_path):
    """`/openapi.json` returns the authored contract, not a generated one.

    FastAPI's generated spec is disabled so the repository file stays the single
    source of truth. A client developer still has to be able to fetch it, so it
    is public -- and it must list the same paths the service actually serves.
    """
    import shutil

    source = pathlib.Path(__file__).resolve().parents[3] / "grove-openapi.yaml"
    if not source.is_file():
        pytest.skip("grove-openapi.yaml not present in this checkout")
    target = tmp_path / "contract.yaml"
    shutil.copyfile(source, target)
    monkeypatch.setenv("GROVE_CONTRACT_PATH", str(target))

    response = client.get("/openapi.json")

    assert response.status_code == 200
    spec = response.json()
    assert "/kbs/{kb_id}/search" in spec["paths"]
    assert len(spec["paths"]) == 15
    # Serving the spec must not open the data endpoints.
    assert client.get("/kbs").status_code == 401


def test_contract_missing_is_404_with_a_pointer(client, monkeypatch, tmp_path):
    monkeypatch.setenv("GROVE_CONTRACT_PATH", str(tmp_path / "absent.yaml"))

    response = client.get("/openapi.json")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert "grove-openapi.yaml" in response.json()["error"]["message"]


def test_health_needs_no_token(client, service):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# GET /kbs
# ---------------------------------------------------------------------------


def test_list_returns_only_scoped_summaries(client):
    response = client.get("/kbs", headers=_auth())

    assert response.status_code == 200
    payload = response.json()
    assert [item["kb_id"] for item in payload["items"]] == ["2", "5"]
    assert payload["next_cursor"] is None
    assert validate_payload("KbList", payload) == []


def test_list_filters_by_state(client, service, settings):
    service.descriptors["5"] = _descriptor_stub(settings, "5", state="rebuilding")

    response = client.get("/kbs?state=rebuilding", headers=_auth())

    assert [item["kb_id"] for item in response.json()["items"]] == ["5"]


def test_list_paginates_with_an_opaque_cursor(client):
    first = client.get("/kbs?limit=1", headers=_auth()).json()
    assert [item["kb_id"] for item in first["items"]] == ["2"]
    assert first["next_cursor"]

    second = client.get(
        f"/kbs?limit=1&cursor={first['next_cursor']}", headers=_auth()
    ).json()
    assert [item["kb_id"] for item in second["items"]] == ["5"]
    assert second["next_cursor"] is None


def test_malformed_cursor_is_invalid_request(client):
    response = client.get("/kbs?cursor=not-a-cursor", headers=_auth())

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


# ---------------------------------------------------------------------------
# GET /kbs/{kb_id} and ETag
# ---------------------------------------------------------------------------


def test_descriptor_matches_the_schema(client):
    response = client.get("/kbs/2", headers=_auth())

    assert response.status_code == 200
    body = response.json()
    assert validate_payload("KbDescriptor", body) == []
    assert body["etag"] == response.headers["ETag"]
    assert response.headers["Cache-Control"] == "private, must-revalidate"


def test_matching_if_none_match_returns_304_without_body(client):
    first = client.get("/kbs/2", headers=_auth())
    etag = first.headers["ETag"]

    second = client.get("/kbs/2", headers={**_auth(), "If-None-Match": etag})

    assert second.status_code == 304
    assert second.content == b""
    assert second.headers["ETag"] == etag


def test_stale_if_none_match_returns_the_body(client):
    response = client.get(
        "/kbs/2", headers={**_auth(), "If-None-Match": 'W/"kb-2-v1-000000"'}
    )

    assert response.status_code == 200
    assert response.json()["kb_id"] == "2"


def test_weak_validator_from_the_header_matches(client):
    """``If-None-Match`` may arrive without the ``W/`` prefix."""
    etag = client.get("/kbs/2", headers=_auth()).headers["ETag"]
    strong = etag[2:] if etag.startswith("W/") else etag

    response = client.get("/kbs/2", headers={**_auth(), "If-None-Match": strong})

    assert response.status_code == 304


def test_faiss_backend_does_not_grant_direct_vector_access(settings, service):
    """A faiss leg is a local file: path B cannot reach it, so it is not granted."""
    descriptor = service.descriptors["2"]

    assert descriptor.body["vectors"]["backend"] == "faiss"
    assert descriptor.body["vectors"]["endpoint"] is None
    assert "vector" not in descriptor.body["access"]["granted_legs"]


# ---------------------------------------------------------------------------
# POST /kbs/{kb_id}/search
# ---------------------------------------------------------------------------


def test_search_returns_ranked_chunks(client):
    response = client.post(
        "/kbs/2/search", headers=_auth(), json={"query": "退货的运费由谁承担？"}
    )

    assert response.status_code == 200
    body = response.json()
    assert validate_payload("SearchResponse", body) == []
    assert [chunk["rank"] for chunk in body["results"]] == [1, 2]
    assert body["results"][0]["score"] > body["results"][1]["score"]
    assert body["kb_version"] == 7


def test_search_rejects_top_k_above_the_cap(client):
    response = client.post(
        "/kbs/2/search", headers=_auth(), json={"query": "x", "top_k": MAX_TOP_K + 1}
    )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert error["details"]["field"] == "top_k"


def test_search_rejects_an_empty_query(client):
    response = client.post("/kbs/2/search", headers=_auth(), json={"query": "  "})

    assert response.status_code == 400
    assert response.json()["error"]["details"]["field"] == "query"


def test_search_rejects_unknown_request_fields(client):
    response = client.post(
        "/kbs/2/search",
        headers=_auth(),
        json={"query": "x", "vectors": [0.1, 0.2]},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_search_refuses_include_vectors_instead_of_returning_nulls(client):
    response = client.post(
        "/kbs/2/search",
        headers=_auth(),
        json={"query": "x", "include": {"vectors": True}},
    )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert error["details"]["field"] == "include.vectors"


def test_search_rejects_an_unadvertised_metadata_filter(client):
    response = client.post(
        "/kbs/2/search",
        headers=_auth(),
        json={"query": "x", "filters": {"metadata": {"collection": "kh_index_2"}}},
    )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert error["details"]["unsupported"] == ["metadata"]


def test_search_rejects_a_mode_the_kb_does_not_offer(client, service, settings):
    service.descriptors["5"] = _descriptor_stub(settings, "5", rerank=False)

    response = client.post(
        "/kbs/5/search", headers=_auth(), json={"query": "x", "mode": "vector_rerank"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["details"]["field"] == "mode"


def test_search_answers_409_when_expected_version_is_stale(client):
    response = client.post(
        "/kbs/2/search", headers=_auth(), json={"query": "x", "expected_version": 3}
    )

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "kb_version_stale"
    assert error["details"] == {"expected_version": 3, "current_version": 7}


def test_search_answers_503_while_rebuilding(client, service, settings):
    service.descriptors["5"] = _descriptor_stub(
        settings, "5", state="rebuilding", point_count=10
    )

    response = client.post("/kbs/5/search", headers=_auth(), json={"query": "x"})

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "kb_rebuilding"
    assert error["retry_after_seconds"] == 60
    assert response.headers["Retry-After"] == "60"


def test_search_answers_503_when_the_kb_holds_no_vectors(client, service, settings):
    service.descriptors["5"] = _descriptor_stub(
        settings, "5", state="degraded", point_count=0
    )

    response = client.post("/kbs/5/search", headers=_auth(), json={"query": "x"})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "kb_not_ready"


# ---------------------------------------------------------------------------
# POST /kbs/{kb_id}/chat
# ---------------------------------------------------------------------------


def test_chat_returns_a_grounded_answer_with_citations(client):
    response = client.post("/kbs/2/chat", headers=_auth(), json={"query": "保外维修怎么收费？"})

    assert response.status_code == 200
    body = response.json()
    assert validate_payload("ChatResponse", body) == []
    assert body["grounded"] is True
    assert [citation["index"] for citation in body["citations"]] == [1]
    assert body["citations"][0]["chunk_id"] == "vec_1"
    assert body["model"] == "qwen3.8-27b"
    assert body["degraded"] is False


def test_chat_marks_an_unsupported_question_as_not_grounded(client, service):
    service.answer = "NO_ANSWER"

    body = client.post("/kbs/2/chat", headers=_auth(), json={"query": "火星有多远？"}).json()

    assert body["grounded"] is False
    assert body["citations"] == []
    assert "NO_ANSWER" not in body["answer"]


def test_chat_includes_context_only_when_asked(client, service):
    without = client.post(
        "/kbs/2/chat", headers=_auth(), json={"query": "保修多久？"}
    ).json()
    assert without["citations"][0]["text"] is None

    service.answer = "电池保修两年 [1]。"
    with_context = client.post(
        "/kbs/2/chat",
        headers=_auth(),
        json={"query": "保修多久？", "include_context": True},
    ).json()
    assert with_context["citations"][0]["text"]


def test_chat_drops_citation_markers_past_the_evidence(client, service):
    service.answer = "答案引用了一个不存在的来源 [9]。"

    body = client.post("/kbs/2/chat", headers=_auth(), json={"query": "保修多久？"}).json()

    # The out-of-range marker cannot become a citation, and with no usable
    # marker the evidence set stands as the provenance.
    assert [citation["index"] for citation in body["citations"]] == [1, 2]


def test_chat_is_503_when_answer_synthesis_is_not_configured(settings):
    """Without GROVE_CHAT_*, /chat must say so instead of answering blind."""
    unconfigured = GroveApiSettings(
        api_key=API_KEY, qdrant_url="http://q.test:6333", graph_host="g.test"
    )
    fake = _FakeService(unconfigured)
    fake.descriptors["2"] = _descriptor_stub(unconfigured, "2")
    fake.evidence = _evidence()
    client = TestClient(create_app(unconfigured, fake))

    response = client.post("/kbs/2/chat", headers=_auth(), json={"query": "x"})

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "upstream_unavailable"
    assert "GROVE_CHAT_API_BASE" in error["message"]
    assert "GROVE_CHAT_MODEL" in error["message"]


# ---------------------------------------------------------------------------
# ontology endpoints
# ---------------------------------------------------------------------------


def test_ontology_versions_lists_the_current_version(client):
    response = client.get("/kbs/2/ontology/versions", headers=_auth())

    assert response.status_code == 200
    body = response.json()
    assert validate_payload("OntologyVersionList", body) == []
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["is_current"] is True
    assert item["class_count"] == 3
    assert item["property_count"] == 3
    assert item["source"] == "generated"


def test_ontology_version_is_404_without_an_ontology(client):
    response = client.get("/kbs/5/ontology/versions/current", headers=_auth())

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_ontology_turtle_keeps_every_class_distinct(client):
    """The defect this serialiser exists for: 3 Chinese-labelled classes stay 3."""
    version = client.get("/kbs/2/ontology/versions", headers=_auth()).json()["items"][
        0
    ]["version_id"]

    response = client.get(f"/kbs/2/ontology/versions/{version}", headers=_auth())

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/turtle")
    turtle = response.text
    for name in ("ReturnRequest", "TimeWindow", "ShippingFee"):
        assert f":{name} a owl:Class" in turtle
    assert "rdfs:domain :ReturnRequest" in turtle
    assert "rdfs:range :TimeWindow" in turtle
    assert turtle.count("a owl:Class") == 3


def test_ontology_current_alias_serves_the_stored_version(client):
    response = client.get("/kbs/2/ontology/versions/current", headers=_auth())

    assert response.status_code == 200
    assert response.text.strip()


def test_unknown_ontology_version_is_404(client):
    response = client.get("/kbs/2/ontology/versions/ov_deadbeef", headers=_auth())

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_unavailable_ontology_format_is_406(client):
    version = client.get("/kbs/2/ontology/versions", headers=_auth()).json()["items"][
        0
    ]["version_id"]

    response = client.get(
        f"/kbs/2/ontology/versions/{version}?format=ttl", headers=_auth()
    )

    assert response.status_code == 406
    assert response.json()["error"]["code"] == "invalid_request"


# ---------------------------------------------------------------------------
# /health
# ---------------------------------------------------------------------------


def test_health_reports_each_dependency_separately(client, service):
    service.health_result = (
        {
            "status": "degraded",
            "version": "test",
            "commit": "abc1234",
            "checks": {
                "qdrant": "ok",
                "falkordb": "error",
                "ontology": "ok",
                "chat": "disabled",
            },
        },
        200,
    )

    response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert validate_payload("HealthStatus", body) == []
    assert body["checks"]["falkordb"] == "error"
    assert body["commit"] == "abc1234"


def test_health_is_503_when_a_required_dependency_is_down(client, service):
    service.health_result = (
        {
            "status": "error",
            "version": "test",
            "commit": "abc1234",
            "checks": {"qdrant": "error", "falkordb": "ok"},
        },
        503,
    )

    response = client.get("/health")

    assert response.status_code == 503
    assert response.json()["status"] == "error"


def _stub_health_side_legs(monkeypatch, qdrant_probe) -> None:
    """Keep the real ``health()`` local: no database, graph, reranker or qdrant."""
    from ktem.api import service as service_module

    monkeypatch.setattr(service_module, "list_index_rows", list)
    monkeypatch.setattr(service_module, "_probe_falkordb", lambda settings: "ok")
    monkeypatch.setattr(service_module, "_probe_reranker", lambda settings: "ok")
    monkeypatch.setattr(service_module, "_probe_qdrant", qdrant_probe)


def test_health_disables_qdrant_when_the_backend_is_not_qdrant(monkeypatch):
    """A leftover KH_SEMANTICA_QDRANT_URL must not make a faiss deployment say ok."""
    probed: list[Any] = []
    _stub_health_side_legs(monkeypatch, lambda settings: probed.append(settings))
    settings = GroveApiSettings(
        api_key=API_KEY,
        vector_backend="faiss",
        qdrant_url="http://qdrant.test:6333",
        qdrant_api_key="placeholder-key",
        graph_host="falkordb.test",
    )

    body, status = KnowledgeBaseService(settings).health()

    assert body["checks"]["qdrant"] == "disabled"
    assert probed == []
    assert status == 200
    assert validate_payload("HealthStatus", body) == []


def test_health_probes_qdrant_when_the_backend_is_qdrant(monkeypatch):
    probed: list[str | None] = []
    _stub_health_side_legs(
        monkeypatch, lambda settings: probed.append(settings.qdrant_url) or "ok"
    )
    settings = GroveApiSettings(
        api_key=API_KEY,
        vector_backend="qdrant",
        qdrant_url="http://qdrant.test:6333",
        graph_host="falkordb.test",
    )

    body, status = KnowledgeBaseService(settings).health()

    assert body["checks"]["qdrant"] == "ok"
    assert probed == ["http://qdrant.test:6333"]
    assert status == 200
    assert validate_payload("HealthStatus", body) == []


def test_health_reports_build_version_and_commit(monkeypatch):
    _stub_health_side_legs(monkeypatch, lambda settings: "ok")
    settings = GroveApiSettings(
        api_key=API_KEY,
        vector_backend="faiss",
        graph_host="falkordb.test",
        service_version="grove-v0.3.10",
        service_commit="0176029",
    )

    body, status = KnowledgeBaseService(settings).health()

    assert status == 200
    assert body["version"] == "grove-v0.3.10"
    assert body["commit"] == "0176029"
    assert validate_payload("HealthStatus", body) == []


# ---------------------------------------------------------------------------
# ontology serialisation
# ---------------------------------------------------------------------------


def test_normalize_resolves_iris_from_name_not_label():
    document = ontology_serializer.normalize_ontology(ONTOLOGY)

    assert document.class_count == 3
    assert document.class_iris() == [
        "https://grove.example.org/ontology/aftersales/ReturnRequest",
        "https://grove.example.org/ontology/aftersales/TimeWindow",
        "https://grove.example.org/ontology/aftersales/ShippingFee",
    ]
    assert "退货申请" not in " ".join(document.class_iris())


def test_turtle_round_trips_through_rdflib():
    problems = ontology_serializer.verify_round_trip(ONTOLOGY)

    assert problems == [], problems


def test_turtle_round_trip_survives_class_names_with_no_ascii():
    """A Chinese ``name`` must hash to its own IRI, never collapse onto one."""
    ontology = {
        "name": "中文本体",
        "base_uri": "https://example.org/zh/",
        "classes": [
            {"name": "退货申请", "label": "退货申请"},
            {"name": "时限", "label": "时限"},
            {"name": "运费", "label": "运费"},
        ],
        "properties": [{"name": "受时限约束", "domain": ["退货申请"], "range": ["时限"]}],
    }

    document = ontology_serializer.normalize_ontology(ontology)
    iris = document.class_iris()

    assert len(set(iris)) == 3
    assert ontology_serializer.verify_round_trip(ontology) == []


def test_round_trip_reports_collapsed_classes():
    """The check must fail loudly on the Semantica defect, not pass vacuously."""
    from ktem.api import ontology as module

    original = module.write_turtle
    module.write_turtle = lambda document: (
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
        "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
        "@prefix : <https://grove.example.org/ontology/aftersales/> .\n"
        ':Entity a owl:Class ; rdfs:label "退货申请" .\n'
    )
    try:
        problems = module.verify_round_trip(ONTOLOGY)
    finally:
        module.write_turtle = original

    assert any("collapsed" in problem for problem in problems), problems


def test_ontology_digest_is_content_addressed():
    first = ontology_serializer.ontology_digest(ONTOLOGY)
    again = ontology_serializer.ontology_digest(ONTOLOGY)
    changed = dict(ONTOLOGY)
    changed["version"] = "2026-12-08"

    assert first == again
    assert first != ontology_serializer.ontology_digest(changed)
    assert first.startswith("ov_")


def test_json_form_is_the_stored_document():
    document = ontology_serializer.normalize_ontology(ONTOLOGY)

    assert document.name == ONTOLOGY["name"]
    assert document.base_uri.endswith("/")
    assert document.competency_questions == ("退货的运费由谁承担？",)


# ---------------------------------------------------------------------------
# contract tables
# ---------------------------------------------------------------------------


def test_every_error_code_has_a_documented_status():
    assert set(ERROR_CODES) == set(HTTP_STATUS_FOR_CODE)
    for code in RETRYABLE_CODES:
        assert HTTP_STATUS_FOR_CODE[code] == 503 or code == "rate_limited"


def test_retry_after_is_only_carried_for_transient_codes():
    transient = error_payload("kb_rebuilding", "m", "req_1", 60, None)
    permanent = error_payload("not_found", "m", "req_1", 60, None)

    assert transient["error"]["retry_after_seconds"] == 60
    assert permanent["error"]["retry_after_seconds"] is None


def test_error_response_header_and_body_agree():
    response = error_response(
        GroveError("kb_rebuilding", "rebuilding", retry_after_seconds=42),
        "req_abc",
    )

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "42"
    body = json.loads(bytes(response.body))
    assert validate_payload("ErrorEnvelope", body) == []
    assert body["error"]["request_id"] == "req_abc"


def test_unknown_error_code_cannot_be_constructed():
    with pytest.raises(ValueError):
        GroveError("teapot", "not a contract code")


def test_grove_error_survives_leaving_a_write_transaction(kb_store_db):
    """Regression: from Python 3.11 ``contextlib`` assigns ``exc.__traceback__``
    when an exception leaves a ``with`` block. A frozen ``GroveError`` refused
    that assignment, so every conflict raised inside ``_write_transaction``
    surfaced as a ``FrozenInstanceError`` (a 500 instead of the contract's 409)."""
    from ktem.api.index_store import _write_transaction

    error = GroveError("conflict", "a knowledge base with this name already exists")

    with pytest.raises(GroveError) as excinfo, _write_transaction():
        raise error

    assert excinfo.value is error
    assert error.__traceback__ is not None


def test_validator_rejects_unknown_and_missing_fields():
    problems = validate_payload(
        "KbSummary",
        {
            "kb_id": "2",
            "name": "库",
            "state": "ready",
            "created_at": "2026-01-01T00:00:00+08:00",
            "updated_at": "2026-01-01T00:00:00+08:00",
            "version": 1,
            "surprise": True,
        },
    )

    assert any("surprise" in str(problem) for problem in problems)


def test_validator_rejects_a_boolean_where_an_integer_is_required():
    problems = validate_payload(
        "KbSummary",
        {
            "kb_id": "2",
            "name": "库",
            "state": "ready",
            "created_at": "2026-01-01T00:00:00+08:00",
            "updated_at": "2026-01-01T00:00:00+08:00",
            "version": True,
        },
    )

    assert any("version" in str(problem) for problem in problems)


def test_validator_rejects_a_timestamp_without_offset():
    problems = validate_payload(
        "KbSummary",
        {
            "kb_id": "2",
            "name": "库",
            "state": "ready",
            "created_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00+08:00",
            "version": 1,
        },
    )

    assert any("created_at" in str(problem) for problem in problems)


def test_summary_projection_matches_the_kb_summary_schema(service):
    summary = summarize(service.descriptors["2"])

    assert validate_payload("KbSummary", summary) == []


# ---------------------------------------------------------------------------
# descriptor building against a real (temporary) index database
# ---------------------------------------------------------------------------


@pytest.fixture
def index_db(tmp_path, monkeypatch) -> Path:
    """A real SQLite database with the ``ktem__index`` row shape."""
    path = tmp_path / "sql.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE ktem__index (id INTEGER PRIMARY KEY, name TEXT, "
        "index_type TEXT, config JSON)"
    )
    connection.execute(
        "INSERT INTO ktem__index VALUES (?, ?, ?, ?)",
        (
            4242,
            "测试知识库",
            "ktem.index.file.semantica.SemanticaFileIndex",
            json.dumps(
                {
                    "obie_ontology": json.dumps(ONTOLOGY, ensure_ascii=False),
                    "obie_business_scenario": "电动自行车售后",
                },
                ensure_ascii=False,
            ),
        ),
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("GROVE_INDEX_DB", str(path))
    return path


def _offline_settings(
    tmp_path: Path, *, vector_backend: str = "qdrant", **overrides: Any
) -> GroveApiSettings:
    """Settings whose legs are local files only, so nothing is contacted."""
    return GroveApiSettings(
        api_key=API_KEY,
        vector_backend=vector_backend,
        qdrant_url="http://127.0.0.1:1",  # refused immediately; see monkeypatch
        graph_host="127.0.0.1",
        graph_port=1,
        **overrides,
    )


def test_version_counter_advances_once_per_content_change(
    index_db: Path, tmp_path: Path, monkeypatch
):
    """``version`` is a counter: it moves when the content moves, and only then."""
    monkeypatch.setattr(
        "ktem.api.descriptor.qdrant_collection_facts", lambda *a, **k: None
    )
    monkeypatch.setattr("ktem.api.descriptor.faiss_store_facts", lambda path: None)
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", lambda *a, **k: 0)
    monkeypatch.setattr(
        "ktem.api.descriptor._source_timestamps", lambda kb_id: (None, None)
    )
    settings = _offline_settings(tmp_path)

    first = build_descriptor(settings, _row(4242))
    again = build_descriptor(settings, _row(4242))

    assert first.version == 1
    assert again.version == 1
    assert first.etag == again.etag

    # Change something the descriptor describes.
    _set_config(4242, {"grove_description": "新的描述"})
    changed = build_descriptor(settings, _row(4242))

    assert changed.version > first.version
    assert changed.etag != first.etag


def _row(kb_id: int):
    from ktem.api.index_store import load_index_row

    row = load_index_row(str(kb_id))
    assert row is not None
    return row


def _set_config(kb_id: int, extra: dict[str, Any]) -> None:
    from ktem.api.index_store import write_index_config

    write_index_config(str(kb_id), extra)


def test_descriptor_reports_the_stored_ontology(index_db: Path, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "ktem.api.descriptor.qdrant_collection_facts", lambda *a, **k: None
    )
    monkeypatch.setattr("ktem.api.descriptor.faiss_store_facts", lambda path: None)
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", lambda *a, **k: 0)
    settings = _offline_settings(tmp_path)

    descriptor = build_descriptor(settings, _row(4242))

    assert validate_payload("KbDescriptor", descriptor.body) == []
    ontology_block = descriptor.body["ontology"]
    assert ontology_block["enabled"] is True
    assert ontology_block["class_count"] == 3
    assert ontology_block["property_count"] == 3
    assert ontology_block["definition_url"].startswith(
        "/kbs/4242/ontology/versions/ov_"
    )
    # No vectors and no graph nodes: the honest state is degraded, not ready.
    assert descriptor.body["state"] == "degraded"
    assert descriptor.body["description"] == "电动自行车售后"


def test_migration_pending_when_stored_dimension_differs(
    index_db: Path, tmp_path, monkeypatch
):
    """Vectors from another embedding model are a *migration*, not a usable KB."""
    from ktem.api.index_store import VectorLegFacts

    monkeypatch.setattr(
        "ktem.api.descriptor.qdrant_collection_facts", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "ktem.api.descriptor.faiss_store_facts",
        lambda path: VectorLegFacts(
            backend="faiss",
            endpoint=None,
            collection="kh_index_4242",
            dimension=2560,  # built by a different model than the 512-dim one
            distance="cosine",
            point_count=10,
        ),
    )
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", lambda *a, **k: 10)
    settings = _offline_settings(
        tmp_path, vector_backend="faiss", embedding_dimension=512
    )

    descriptor = build_descriptor(settings, _row(4242))

    assert descriptor.body["state"] == "migration_pending"
    assert "512" in descriptor.body["state_reason"]


def test_migration_is_not_judged_when_the_dimension_is_unknown(
    index_db: Path, tmp_path, monkeypatch
):
    """A remote model whose dimension is unconfigured must not be guessed at."""
    from ktem.api.index_store import VectorLegFacts

    monkeypatch.setattr(
        "ktem.api.descriptor.qdrant_collection_facts", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "ktem.api.descriptor.faiss_store_facts",
        lambda path: VectorLegFacts(
            backend="faiss",
            endpoint=None,
            collection="kh_index_4242",
            dimension=2560,
            distance="cosine",
            point_count=10,
        ),
    )
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", lambda *a, **k: 10)
    settings = _offline_settings(
        tmp_path,
        vector_backend="faiss",
        embedding_provider="api",
        embedding_dimension=None,
    )

    descriptor = build_descriptor(settings, _row(4242))

    assert descriptor.body["state"] == "ready"


def _unexpected_fact_probe(*args: Any, **kwargs: Any):
    raise AssertionError("the non-configured vector backend must not be probed")


def test_qdrant_backend_reports_null_vectors_when_collection_is_absent(
    index_db: Path, tmp_path: Path, monkeypatch
):
    """No collection on the configured qdrant: null vectors, no vector grant."""
    seen: list[str] = []

    def _missing_collection(settings, collection):
        seen.append(collection)
        return None

    monkeypatch.setattr(
        "ktem.api.descriptor.qdrant_collection_facts", _missing_collection
    )
    monkeypatch.setattr("ktem.api.descriptor.faiss_store_facts", _unexpected_fact_probe)
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", lambda *a, **k: 0)
    settings = _offline_settings(tmp_path, vector_backend="qdrant")

    descriptor = build_descriptor(settings, _row(4242))

    assert seen == ["kh_index_4242"]
    assert descriptor.vectors is None
    assert descriptor.body["vectors"] is None
    assert "vector" not in descriptor.body["access"]["granted_legs"]
    assert descriptor.body["access"]["direct_access_allowed"] is True
    assert descriptor.body["state"] == "degraded"
    assert descriptor.body["state_reason"] == (
        "vector leg not found for collection kh_index_4242"
    )
    assert validate_payload("KbDescriptor", descriptor.body) == []
    with pytest.raises(GroveError) as excinfo:
        retrieval_gate(descriptor, settings)
    assert excinfo.value.code == "kb_not_ready"


def test_qdrant_backend_reports_measured_collection_facts(
    index_db: Path, tmp_path: Path, monkeypatch
):
    from ktem.api.index_store import VectorLegFacts

    seen: dict[str, Any] = {}

    def _facts(settings_arg, collection):
        seen["settings"] = settings_arg
        seen["collection"] = collection
        return VectorLegFacts(
            backend="qdrant",
            endpoint="http://qdrant.test:6333",
            collection=collection,
            dimension=2560,
            distance="cosine",
            point_count=5,
            graph_name="kh_index_4242",
        )

    def _graph(settings_arg, graph_name):
        seen["graph_name"] = graph_name
        return 7

    monkeypatch.setattr("ktem.api.descriptor.qdrant_collection_facts", _facts)
    monkeypatch.setattr("ktem.api.descriptor.faiss_store_facts", _unexpected_fact_probe)
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", _graph)
    settings = _offline_settings(tmp_path, vector_backend="qdrant")

    descriptor = build_descriptor(settings, _row(4242))

    assert seen["settings"] is settings
    assert seen["collection"] == "kh_index_4242"
    assert seen["graph_name"] == "kh_index_4242"
    assert descriptor.body["vectors"] == {
        "backend": "qdrant",
        "endpoint": "http://qdrant.test:6333",
        "collection": "kh_index_4242",
        "dimension": 2560,
        "distance": "cosine",
        "point_count": 5,
    }
    assert "vector" in descriptor.body["access"]["granted_legs"]
    assert "graph" in descriptor.body["access"]["granted_legs"]
    assert descriptor.body["graph"]["graph_name"] == "kh_index_4242"
    assert descriptor.body["state"] == "ready"
    assert validate_payload("KbDescriptor", descriptor.body) == []


def test_faiss_backend_reports_null_vectors_when_store_dir_is_absent(
    index_db: Path, tmp_path: Path, monkeypatch
):
    from theflow.settings import settings as flowsettings

    monkeypatch.setattr(flowsettings, "KH_USER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        flowsettings, "KH_GROVE_EMBEDDING_PROVIDER", "local", raising=False
    )
    monkeypatch.setattr(
        "ktem.api.descriptor.qdrant_collection_facts", _unexpected_fact_probe
    )
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", lambda *a, **k: 0)
    settings = _offline_settings(tmp_path, vector_backend="faiss")

    descriptor = build_descriptor(settings, _row(4242))

    assert descriptor.vectors is None
    assert descriptor.body["vectors"] is None
    assert "vector" not in descriptor.body["access"]["granted_legs"]
    assert descriptor.body["state"] == "degraded"
    assert descriptor.body["state_reason"] == (
        "vector leg not found for collection kh_index_4242"
    )
    assert validate_payload("KbDescriptor", descriptor.body) == []


def test_faiss_backend_reports_measured_store_facts(
    index_db: Path, tmp_path: Path, monkeypatch
):
    from theflow.settings import settings as flowsettings

    store_dir = tmp_path / "semantica" / "kh_index_4242"
    store_dir.mkdir(parents=True)
    (store_dir / "store_data.json").write_text(
        json.dumps({"dimension": 768}), encoding="utf-8"
    )
    (store_dir / "index.bin.meta.json").write_text(
        json.dumps({"vector_ids": ["a", "b", "c"]}), encoding="utf-8"
    )
    monkeypatch.setattr(flowsettings, "KH_USER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        flowsettings, "KH_GROVE_EMBEDDING_PROVIDER", "local", raising=False
    )
    monkeypatch.setattr(
        "ktem.api.descriptor.qdrant_collection_facts", _unexpected_fact_probe
    )
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", lambda *a, **k: 4)
    settings = _offline_settings(tmp_path, vector_backend="faiss")

    descriptor = build_descriptor(settings, _row(4242))

    assert descriptor.body["vectors"] == {
        "backend": "faiss",
        "endpoint": None,
        "collection": "kh_index_4242",
        "dimension": 768,
        "distance": "cosine",
        "point_count": 3,
    }
    assert "vector" not in descriptor.body["access"]["granted_legs"]
    assert descriptor.body["access"]["direct_access_allowed"] is True
    assert descriptor.body["state"] == "ready"
    assert validate_payload("KbDescriptor", descriptor.body) == []


@pytest.mark.parametrize("backend", ["sqlite", "weaviate"])
def test_unwired_backend_reports_null_vectors(
    index_db: Path, tmp_path: Path, monkeypatch, backend: str
):
    monkeypatch.setattr(
        "ktem.api.descriptor.qdrant_collection_facts", _unexpected_fact_probe
    )
    monkeypatch.setattr("ktem.api.descriptor.faiss_store_facts", _unexpected_fact_probe)
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", lambda *a, **k: 0)
    settings = _offline_settings(tmp_path, vector_backend=backend)

    descriptor = build_descriptor(settings, _row(4242))

    assert descriptor.body["vectors"] is None
    assert "vector" not in descriptor.body["access"]["granted_legs"]
    assert descriptor.body["state"] == "degraded"
    assert validate_payload("KbDescriptor", descriptor.body) == []


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------


def test_settings_default_and_read_max_upload_bytes(monkeypatch):
    assert GroveApiSettings().max_upload_bytes == 50 * 1024 * 1024

    monkeypatch.setenv("GROVE_MAX_UPLOAD_BYTES", "1048576")

    assert GroveApiSettings.from_env().max_upload_bytes == 1048576


def test_settings_use_grove_version_and_commit_env(monkeypatch):
    monkeypatch.setenv("GROVE_VERSION", "grove-v0.3.10")
    monkeypatch.setenv("GROVE_COMMIT", "0176029abcdef")

    settings = GroveApiSettings.from_env()

    assert settings.service_version == "grove-v0.3.10"
    assert settings.service_commit == "0176029"


def test_settings_ignore_the_old_placeholder_version(monkeypatch):
    from ktem.api import config as config_module

    monkeypatch.setenv("GROVE_VERSION", "1.0.0")
    monkeypatch.setenv("GROVE_COMMIT", "0176029")
    monkeypatch.setattr(
        config_module, "_detect_version", lambda: "grove-v0.3.9-1-g0176029"
    )

    settings = GroveApiSettings.from_env()

    assert settings.service_version == "grove-v0.3.9-1-g0176029"
    assert settings.service_version != "1.0.0"


def test_detect_version_prefers_git_describe(monkeypatch):
    from ktem.api import config as config_module

    monkeypatch.setattr(
        config_module,
        "_git_output",
        lambda args: "grove-v0.3.9-2-gabc1234-dirty",
    )

    assert config_module._detect_version() == "grove-v0.3.9-2-gabc1234-dirty"


def test_detect_version_falls_back_to_package_metadata(monkeypatch):
    from importlib import metadata

    from ktem.api import config as config_module

    monkeypatch.setattr(config_module, "_git_output", lambda args: "")
    monkeypatch.setattr(metadata, "version", lambda name: "0.0.1")

    assert config_module._detect_version() == "0.0.1"


def test_detect_version_falls_back_to_dev_without_git_or_metadata(monkeypatch):
    from importlib import metadata

    from ktem.api import config as config_module

    monkeypatch.setattr(config_module, "_git_output", lambda args: "")

    def missing(name: str) -> str:
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", missing)

    assert config_module._detect_version() == "dev"


def test_resolve_version_appends_short_commit_when_detected(monkeypatch):
    from ktem.api import config as config_module

    monkeypatch.delenv("GROVE_VERSION", raising=False)
    monkeypatch.setenv("GROVE_COMMIT", "abc1234def")
    monkeypatch.setattr(config_module, "_detect_version", lambda: "0.0.1")

    assert config_module._resolve_version() == "0.0.1+abc1234"


def test_resolve_commit_falls_back_to_git_short_head(monkeypatch):
    from ktem.api import config as config_module

    monkeypatch.delenv("GROVE_COMMIT", raising=False)
    monkeypatch.setattr(config_module, "_git_output", lambda args: "fedcba9876543210")

    assert config_module._resolve_commit() == "fedcba9"


def test_default_version_is_never_the_old_placeholder():
    assert GroveApiSettings().service_version != "1.0.0"


def test_settings_refuse_to_serve_without_a_token():
    settings = GroveApiSettings(api_key="", qdrant_url="http://q:6333", graph_host="g")

    assert any("GROVE_API_KEY" in problem for problem in settings.problems())


def test_settings_refuse_a_short_token():
    settings = GroveApiSettings(
        api_key="short", qdrant_url="http://q:6333", graph_host="g"
    )

    assert any("short" in problem for problem in settings.problems())


def test_settings_report_missing_chat_variables():
    settings = GroveApiSettings(api_key=API_KEY, chat_model="m")

    assert settings.chat_configured is False
    assert settings.chat_missing_settings == [
        "GROVE_CHAT_API_BASE",
        "GROVE_CHAT_API_KEY",
    ]


def test_storage_credential_is_a_kind_never_a_value():
    settings = GroveApiSettings(api_key=API_KEY, qdrant_api_key="super-secret")

    assert settings.storage_credential_kind == "api_key"
    assert "super-secret" not in settings.storage_credential_kind


def test_settings_refuse_to_serve_without_a_vector_backend():
    settings = GroveApiSettings(
        api_key=API_KEY, qdrant_url="http://q:6333", graph_host="g"
    )

    problems = [p for p in settings.problems() if "GROVE_VECTOR_BACKEND" in p]
    assert len(problems) == 1
    assert "empty" in problems[0]


def test_settings_refuse_an_unknown_vector_backend():
    settings = GroveApiSettings(
        api_key=API_KEY,
        qdrant_url="http://q:6333",
        graph_host="g",
        vector_backend="chroma",
    )

    problems = [p for p in settings.problems() if "GROVE_VECTOR_BACKEND" in p]
    assert len(problems) == 1
    assert "chroma" in problems[0]
    for name in ("faiss", "qdrant", "sqlite", "weaviate"):
        assert name in problems[0]


def test_settings_accept_a_whitelisted_vector_backend():
    settings = GroveApiSettings(
        api_key=API_KEY,
        qdrant_url="http://q:6333",
        graph_host="g",
        vector_backend="qdrant",
    )

    assert settings.problems() == []


def test_settings_refuse_whitelisted_backends_not_wired():
    from ktem.api.config import VECTOR_BACKENDS, WIRED_BACKENDS

    unwired = sorted(set(VECTOR_BACKENDS) - set(WIRED_BACKENDS))
    assert "sqlite" in unwired
    for backend in unwired:
        settings = GroveApiSettings(
            api_key=API_KEY,
            qdrant_url="http://q:6333",
            graph_host="g",
            vector_backend=backend,
        )

        problems = [p for p in settings.problems() if "GROVE_VECTOR_BACKEND" in p]
        assert len(problems) == 1
        assert backend in problems[0]
        assert "whitelisted but not wired" in problems[0]
        assert "faiss" in problems[0]
        assert "qdrant" in problems[0]


def test_wired_backends_match_the_vector_backend_module():
    from ktem.api.config import WIRED_BACKENDS as api_wired
    from ktem.index.file.semantica.vector_backend import WIRED_BACKENDS

    assert api_wired == WIRED_BACKENDS


def _vector_backend_module():
    from ktem.index.file.semantica import vector_backend

    return vector_backend


def _clear_vector_backend_setting(monkeypatch) -> None:
    """No ambient ``GROVE_VECTOR_BACKEND`` from the environment or ``.env``."""
    from theflow.settings import settings as flowsettings

    monkeypatch.delenv("GROVE_VECTOR_BACKEND", raising=False)
    monkeypatch.setattr(flowsettings, "GROVE_VECTOR_BACKEND", "", raising=False)


def test_vector_backend_name_requires_the_variable(monkeypatch):
    vector_backend = _vector_backend_module()
    _clear_vector_backend_setting(monkeypatch)

    with pytest.raises(ValueError) as excinfo:
        vector_backend.vector_backend_name()

    assert "GROVE_VECTOR_BACKEND" in str(excinfo.value)


def test_vector_backend_name_rejects_an_unknown_value(monkeypatch):
    vector_backend = _vector_backend_module()
    _clear_vector_backend_setting(monkeypatch)
    monkeypatch.setenv("GROVE_VECTOR_BACKEND", "chroma")

    with pytest.raises(ValueError) as excinfo:
        vector_backend.vector_backend_name()

    message = str(excinfo.value)
    assert "chroma" in message
    for name in vector_backend.supported_vector_backends():
        assert name in message


def test_vector_backend_name_prefers_the_environment(monkeypatch):
    """Environment beats ``.env`` (flowsettings), and both are accepted."""
    from theflow.settings import settings as flowsettings

    vector_backend = _vector_backend_module()
    _clear_vector_backend_setting(monkeypatch)
    monkeypatch.setattr(flowsettings, "GROVE_VECTOR_BACKEND", "faiss", raising=False)

    assert vector_backend.vector_backend_name() == "faiss"

    monkeypatch.setenv("GROVE_VECTOR_BACKEND", "qdrant")
    assert vector_backend.vector_backend_name() == "qdrant"


def test_vector_backend_name_is_one_of_the_supported_backends():
    vector_backend = _vector_backend_module()

    wanted = (
        "faiss",
        "inmemory",
        "milvus",
        "pgvector",
        "pinecone",
        "qdrant",
        "sqlite",
        "weaviate",
    )
    listed = tuple(vector_backend.VECTOR_BACKENDS)
    returned = vector_backend.supported_vector_backends()
    assert listed == wanted
    assert returned == wanted
    assert vector_backend.collection_name_for("2") == "kh_index_2"
    assert vector_backend.collection_name_for(5) == "kh_index_5"


def test_vector_backends_match_semantica_supported_backends():
    """The whitelist is semantica's, and the API copy must not drift from it."""
    import importlib

    from ktem.api.config import VECTOR_BACKENDS as api_whitelist
    from ktem.index.file.semantica.syspath import ensure_semantica_importable
    from ktem.index.file.semantica.vector_backend import VECTOR_BACKENDS

    if not ensure_semantica_importable():
        pytest.skip("semantica sidecar venv not present")
    # The sidecar lives on sys.path only after ensure_semantica_importable(), so
    # the import is dynamic and the static analyser cannot resolve it.
    try:
        vector_store = importlib.import_module("semantica.vector_store")
    except ImportError as exc:  # pragma: no cover - sidecar broken
        pytest.skip(f"semantica not importable: {exc}")
    supported = set(vector_store.VectorStore.SUPPORTED_BACKENDS)

    assert set(VECTOR_BACKENDS) == supported
    assert set(api_whitelist) == supported


def _clear_qdrant_settings(monkeypatch) -> None:
    """No ambient Qdrant connection from the environment or ``.env``."""
    from theflow.settings import settings as flowsettings

    monkeypatch.delenv("KH_SEMANTICA_QDRANT_URL", raising=False)
    monkeypatch.delenv("KH_SEMANTICA_QDRANT_API_KEY", raising=False)
    monkeypatch.setattr(flowsettings, "KH_SEMANTICA_QDRANT_URL", "", raising=False)
    monkeypatch.setattr(flowsettings, "KH_SEMANTICA_QDRANT_API_KEY", "", raising=False)


class _FixedEmbedder:
    """Injected embedder: proves the seam is used without loading a model."""

    def __init__(self, dimension: int):
        self.dimension = dimension

    def generate_embeddings(self, text):
        return [1.0] * self.dimension


def _fake_qdrant_vector_store(monkeypatch, captured: dict[str, Any]):
    """Replace semantica's VectorStore so the qdrant branch never dials out."""
    import importlib

    vsv = importlib.import_module("semantica.vector_store.vector_store")

    class _FakeVectorStore:
        def __init__(self, backend=None, config=None):
            captured["backend"] = backend
            captured["config"] = config
            # Read through the module the factory substitutes, like the real
            # constructor does, so the test sees the injected embedder.
            captured["injected_embedder"] = vsv.EmbeddingGenerator()
            self._backend_store = None

    monkeypatch.setattr(vsv, "VectorStore", _FakeVectorStore)
    return vsv


def test_build_vector_store_fails_when_the_backend_is_unset(monkeypatch):
    vector_backend = _vector_backend_module()
    _clear_vector_backend_setting(monkeypatch)

    with pytest.raises(ValueError, match="GROVE_VECTOR_BACKEND"):
        vector_backend.build_vector_store(
            collection_name="kh_index_1", dimension=8, embedder=_FixedEmbedder(8)
        )


def test_build_vector_store_rejects_an_unknown_backend(monkeypatch):
    vector_backend = _vector_backend_module()
    _clear_vector_backend_setting(monkeypatch)
    monkeypatch.setenv("GROVE_VECTOR_BACKEND", "chroma")

    with pytest.raises(ValueError, match="chroma") as excinfo:
        vector_backend.build_vector_store(
            collection_name="kh_index_1", dimension=8, embedder=_FixedEmbedder(8)
        )

    assert "GROVE_VECTOR_BACKEND" in str(excinfo.value)


def test_build_vector_store_refuses_whitelisted_backends_not_wired(monkeypatch):
    """White-listed != wired: an unwired backend must not fall back to faiss."""
    vector_backend = _vector_backend_module()
    unwired = set(vector_backend.VECTOR_BACKENDS) - set(vector_backend.WIRED_BACKENDS)
    assert unwired
    assert set(vector_backend.WIRED_BACKENDS) <= set(vector_backend.VECTOR_BACKENDS)

    for name in sorted(unwired):
        _clear_vector_backend_setting(monkeypatch)
        monkeypatch.setenv("GROVE_VECTOR_BACKEND", name)
        with pytest.raises(NotImplementedError) as excinfo:
            vector_backend.build_vector_store(
                collection_name="kh_index_1", dimension=8, embedder=_FixedEmbedder(8)
            )
        message = str(excinfo.value)
        assert name in message
        assert "whitelisted" in message
        assert "not wired" in message


def test_build_vector_store_builds_faiss_with_the_injected_embedder(monkeypatch):
    import importlib

    from ktem.index.file.semantica.syspath import ensure_semantica_importable

    if not ensure_semantica_importable():
        pytest.skip("semantica sidecar venv not present")
    vector_backend = _vector_backend_module()
    _clear_vector_backend_setting(monkeypatch)
    monkeypatch.setenv("GROVE_VECTOR_BACKEND", "faiss")
    vsv = importlib.import_module("semantica.vector_store.vector_store")
    original_generator = vsv.EmbeddingGenerator
    embedder = _FixedEmbedder(8)

    store = vector_backend.build_vector_store(
        collection_name="kh_index_3", dimension=8, embedder=embedder
    )

    assert store.backend == "faiss"
    assert store.dimension == 8
    assert store.embedder is embedder
    assert vsv.EmbeddingGenerator is original_generator


def test_build_vector_store_builds_qdrant_from_the_deployment(monkeypatch):
    from ktem.index.file.semantica.syspath import ensure_semantica_importable

    if not ensure_semantica_importable():
        pytest.skip("semantica sidecar venv not present")
    vector_backend = _vector_backend_module()
    _clear_vector_backend_setting(monkeypatch)
    _clear_qdrant_settings(monkeypatch)
    monkeypatch.setenv("GROVE_VECTOR_BACKEND", "qdrant")
    monkeypatch.setenv("KH_SEMANTICA_QDRANT_URL", "http://qdrant.invalid:6333")
    captured: dict[str, Any] = {}
    _fake_qdrant_vector_store(monkeypatch, captured)
    embedder = _FixedEmbedder(8)

    store = vector_backend.build_vector_store(
        collection_name="kh_index_7", dimension=8, embedder=embedder
    )

    assert store is not None
    assert captured["backend"] == "qdrant"
    assert captured["config"] == {
        "url": "http://qdrant.invalid:6333",
        "collection_name": "kh_index_7",
        "dimension": 8,
    }
    assert captured["injected_embedder"] is embedder

    monkeypatch.setenv("KH_SEMANTICA_QDRANT_API_KEY", "placeholder-key")
    captured.clear()
    vector_backend.build_vector_store(
        collection_name="kh_index_7", dimension=8, embedder=embedder
    )
    assert captured["config"]["api_key"] == "placeholder-key"


def test_qdrant_store_config_requires_the_url(monkeypatch):
    vector_backend = _vector_backend_module()
    _clear_qdrant_settings(monkeypatch)

    with pytest.raises(ValueError, match="KH_SEMANTICA_QDRANT_URL"):
        vector_backend.qdrant_store_config("kh_index_1", 8)


def _fake_pipelines_store(monkeypatch):
    """Replace semantica's VectorStore for ``pipelines._get_vector_store``."""
    import importlib

    from ktem.index.file.semantica import pipelines

    if not pipelines.ensure_semantica_importable():
        pytest.skip("semantica sidecar venv not present")
    vsv = importlib.import_module("semantica.vector_store.vector_store")
    created: list[Any] = []

    class _FakeStore:
        def __init__(self, backend=None, config=None):
            self.backend = backend
            self.config = config or {}
            self.dimension = self.config.get("dimension", 0)
            self.embedder = None
            self.loads: list[str] = []
            self.saves: list[str] = []
            self._backend_store = None
            created.append(self)

        def load(self, path):
            self.loads.append(path)

        def save(self, path):
            self.saves.append(path)

    monkeypatch.setattr(vsv, "VectorStore", _FakeStore)
    monkeypatch.setattr(pipelines, "_semantica_stores", {})
    monkeypatch.setattr(pipelines, "_semantica_verified_stores", set())
    monkeypatch.setattr(pipelines, "_build_embedder", lambda: (_FixedEmbedder(8), 8))
    return pipelines, created


def test_get_vector_store_persists_only_on_faiss(monkeypatch, tmp_path):
    from theflow.settings import settings as flowsettings

    pipelines, created = _fake_pipelines_store(monkeypatch)
    _clear_vector_backend_setting(monkeypatch)
    _clear_qdrant_settings(monkeypatch)
    monkeypatch.setenv("KH_SEMANTICA_QDRANT_URL", "http://qdrant.invalid:6333")
    monkeypatch.setattr(flowsettings, "KH_USER_DATA_DIR", str(tmp_path))

    # qdrant: no local directory is loaded or written, and the store is cached
    monkeypatch.setenv("GROVE_VECTOR_BACKEND", "qdrant")
    qdrant_store = pipelines._get_vector_store("kh_index_42")
    assert pipelines._get_vector_store("kh_index_42") is qdrant_store
    assert qdrant_store.backend == "qdrant"
    assert qdrant_store.config["collection_name"] == "kh_index_42"
    assert qdrant_store.loads == []
    pipelines._persist_vector_store(qdrant_store, "kh_index_42")
    assert qdrant_store.saves == []
    assert not Path(pipelines.semantica_store_dir("kh_index_42")).exists()

    # faiss: loads the saved store when its dimension matches, and saves back
    monkeypatch.setenv("GROVE_VECTOR_BACKEND", "faiss")
    store_path = Path(pipelines.semantica_store_dir("kh_index_43"))
    store_path.mkdir(parents=True)
    (store_path / "store_data.json").write_text('{"dimension": 8}')
    faiss_store = pipelines._get_vector_store("kh_index_43")
    assert faiss_store.backend == "faiss"
    assert faiss_store.loads == [str(store_path)]
    pipelines._persist_vector_store(faiss_store, "kh_index_43")
    assert faiss_store.saves == [str(store_path)]
    # the two backends never share a cache entry for the same collection
    assert len(created) == 2


def test_local_embedding_defaults_match_the_pipeline():
    """The dimension here decides ``migration_pending``; it must not drift."""
    from ktem.api.config import LOCAL_EMBEDDING_DIM, LOCAL_EMBEDDING_MODEL
    from ktem.index.file.semantica.pipelines import (
        SEMANTICA_EMBEDDING_DIM,
        SEMANTICA_EMBEDDING_MODEL,
    )

    assert LOCAL_EMBEDDING_DIM == SEMANTICA_EMBEDDING_DIM
    assert LOCAL_EMBEDDING_MODEL == SEMANTICA_EMBEDDING_MODEL


def test_schemas_cover_every_response_the_service_emits():
    """Guards the validator itself: a missing table would silently pass everything."""
    for name in (
        "HealthStatus",
        "KbList",
        "KbSummary",
        "KbDescriptor",
        "SearchResponse",
        "ChatResponse",
        "OntologyVersionList",
        "ErrorEnvelope",
        "SearchRequest",
        "ChatRequest",
    ):
        assert name in SCHEMAS


# ---------------------------------------------------------------------------
# v2 auth, tokens and permissions
# ---------------------------------------------------------------------------


@pytest.fixture
def token_db(tmp_path, monkeypatch) -> Path:
    """Index database with the two knowledge bases the token tests reference."""
    path = tmp_path / "sql.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE ktem__index (id INTEGER PRIMARY KEY, name TEXT, "
        "index_type TEXT, config JSON)"
    )
    for kb_id in (2, 5):
        connection.execute(
            "INSERT INTO ktem__index VALUES (?, ?, ?, ?)",
            (
                kb_id,
                f"知识库 {kb_id}",
                "ktem.index.file.semantica.SemanticaFileIndex",
                "{}",
            ),
        )
    connection.commit()
    connection.close()
    monkeypatch.setenv("GROVE_INDEX_DB", str(path))
    return path


@pytest.fixture
def admin_settings() -> GroveApiSettings:
    """Unscoped bootstrap admin: ``GROVE_KB_IDS`` is empty, so it can manage tokens."""
    return GroveApiSettings(
        api_key=API_KEY,
        vector_backend="qdrant",
        qdrant_url="http://qdrant.test:6333",
        graph_host="falkordb.test",
    )


@pytest.fixture
def admin_service(admin_settings: GroveApiSettings) -> _FakeService:
    fake = _FakeService(admin_settings)
    fake.descriptors["2"] = _descriptor_stub(admin_settings, "2", ontology=ONTOLOGY)
    fake.descriptors["5"] = _descriptor_stub(
        admin_settings, "5", backend="qdrant", graph_enabled=False
    )
    fake.evidence = _evidence()
    return fake


@pytest.fixture
def admin_client(
    admin_settings: GroveApiSettings, admin_service: _FakeService, token_db: Path
) -> TestClient:
    return TestClient(
        create_app(admin_settings, admin_service, validate_responses=True)
    )


def _issue_token(client: TestClient, **body: Any):
    payload: dict[str, Any] = {"name": "客服应用", "role": "reader"}
    payload.update(body)
    return client.post("/auth/tokens", headers=_auth(), json=payload)


def test_whoami_reports_the_bootstrap_token(admin_client):
    response = admin_client.get("/auth/whoami", headers=_auth())

    assert response.status_code == 200
    body = response.json()
    assert validate_payload("WhoAmI", body) == []
    assert body == {
        "token_id": "bootstrap",
        "name": "GROVE_API_KEY",
        "role": "admin",
        "kb_ids": None,
        "bootstrap": True,
    }


def test_whoami_reports_a_scoped_bootstrap_token(client):
    """With ``GROVE_KB_IDS`` set the bootstrap token is a scoped admin."""
    response = client.get("/auth/whoami", headers=_auth())

    assert response.status_code == 200
    body = response.json()
    assert validate_payload("WhoAmI", body) == []
    assert body["kb_ids"] == ["2", "5"]
    assert body["bootstrap"] is True


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/auth/whoami"),
        ("get", "/auth/tokens"),
        ("post", "/auth/tokens"),
        ("delete", "/auth/tokens/tok_7f2a11"),
    ],
)
def test_auth_endpoints_require_a_token(admin_client, method, path):
    response = getattr(admin_client, method)(path)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


def test_issue_token_returns_the_plaintext_exactly_once(admin_client, token_db):
    response = _issue_token(admin_client, kb_ids=["2"])

    assert response.status_code == 201
    issued = response.json()
    assert validate_payload("TokenIssued", issued) == []
    assert issued["token_id"].startswith("tok_")
    assert issued["token"].startswith("grv_")
    assert issued["kb_ids"] == ["2"]

    # Only the digest is stored, never the plaintext.
    connection = sqlite3.connect(token_db)
    row = connection.execute(
        "SELECT token_name, role, kb_ids, token_hash FROM grove__api_tokens "
        "WHERE token_id = ?",
        (issued["token_id"],),
    ).fetchone()
    connection.close()
    assert row == (
        "客服应用",
        "reader",
        json.dumps(["2"]),
        hashlib.sha256(issued["token"].encode("utf-8")).hexdigest(),
    )
    assert row[3] != issued["token"]

    listing = admin_client.get("/auth/tokens", headers=_auth())
    assert listing.status_code == 200
    assert validate_payload("TokenList", listing.json()) == []
    assert issued["token"] not in listing.text
    assert [item["token_id"] for item in listing.json()["items"]] == [
        issued["token_id"]
    ]
    assert "token" not in listing.json()["items"][0]


def test_issued_token_authenticates_with_its_identity(admin_client):
    issued = _issue_token(admin_client, role="writer", kb_ids=["5"]).json()

    whoami = admin_client.get("/auth/whoami", headers=_auth(issued["token"]))
    assert whoami.status_code == 200
    assert validate_payload("WhoAmI", whoami.json()) == []
    assert whoami.json() == {
        "token_id": issued["token_id"],
        "name": "客服应用",
        "role": "writer",
        "kb_ids": ["5"],
        "bootstrap": False,
    }

    listed = admin_client.get("/kbs", headers=_auth(issued["token"]))
    assert listed.status_code == 200
    assert [item["kb_id"] for item in listed.json()["items"]] == ["5"]


def test_kb_ids_null_grants_every_knowledge_base(admin_client):
    issued = _issue_token(admin_client, name="文档同步任务", role="writer", kb_ids=None)
    assert issued.status_code == 201
    assert issued.json()["kb_ids"] is None
    token = issued.json()["token"]

    listed = admin_client.get("/kbs", headers=_auth(token))
    assert [item["kb_id"] for item in listed.json()["items"]] == ["2", "5"]
    whoami = admin_client.get("/auth/whoami", headers=_auth(token))
    assert whoami.json()["kb_ids"] is None


def test_create_token_rejects_unknown_or_empty_kb_ids(admin_client):
    unknown = _issue_token(admin_client, kb_ids=["999"])
    assert unknown.status_code == 400
    error = unknown.json()["error"]
    assert error["code"] == "invalid_request"
    assert error["details"]["field"] == "kb_ids"
    assert error["details"]["missing"] == ["999"]

    empty = _issue_token(admin_client, kb_ids=[])
    assert empty.status_code == 400
    assert empty.json()["error"]["details"]["field"] == "kb_ids"


def test_create_token_validates_name_and_role(admin_client):
    blank_name = _issue_token(admin_client, name="  ")
    assert blank_name.status_code == 400
    assert blank_name.json()["error"]["details"]["field"] == "name"

    bad_role = _issue_token(admin_client, role="owner")
    assert bad_role.status_code == 400
    assert bad_role.json()["error"]["code"] == "invalid_request"


def test_scoped_admin_cannot_manage_tokens(client):
    """The scoped bootstrap token gets 403 unscoped_admin_required everywhere."""
    for method, path, kwargs in (
        ("post", "/auth/tokens", {"json": {"name": "x", "role": "reader"}}),
        ("get", "/auth/tokens", {}),
        ("delete", "/auth/tokens/tok_7f2a11", {}),
    ):
        response = getattr(client, method)(path, headers=_auth(), **kwargs)

        assert response.status_code == 403
        error = response.json()["error"]
        assert error["code"] == "forbidden"
        assert error["details"]["reason"] == "unscoped_admin_required"


def test_managed_reader_and_scoped_admin_cannot_manage_tokens(admin_client):
    reader = _issue_token(admin_client, role="reader").json()["token"]
    scoped_admin = _issue_token(admin_client, role="admin", kb_ids=["2"]).json()[
        "token"
    ]

    for token in (reader, scoped_admin):
        response = admin_client.get("/auth/tokens", headers=_auth(token))

        assert response.status_code == 403
        error = response.json()["error"]
        assert error["code"] == "forbidden"
        assert error["details"]["reason"] == "unscoped_admin_required"


def test_revoked_token_answers_401_immediately(admin_client):
    issued = _issue_token(admin_client).json()
    token = issued["token"]
    assert admin_client.get("/kbs", headers=_auth(token)).status_code == 200

    revoked = admin_client.delete(f"/auth/tokens/{issued['token_id']}", headers=_auth())

    assert revoked.status_code == 204
    assert revoked.content == b""
    assert admin_client.get("/kbs", headers=_auth(token)).status_code == 401
    assert admin_client.get("/auth/whoami", headers=_auth(token)).status_code == 401
    listing = admin_client.get("/auth/tokens", headers=_auth()).json()
    assert listing["items"] == []


def test_revoking_the_calling_token_is_allowed(admin_client):
    issued = _issue_token(admin_client, role="admin", kb_ids=None).json()

    response = admin_client.delete(
        f"/auth/tokens/{issued['token_id']}", headers=_auth(issued["token"])
    )

    assert response.status_code == 204
    assert admin_client.get("/kbs", headers=_auth(issued["token"])).status_code == 401


def test_bootstrap_token_cannot_be_revoked(admin_client):
    response = admin_client.delete("/auth/tokens/bootstrap", headers=_auth())

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "conflict"
    assert error["details"] == {"reason": "bootstrap_token"}
    # The bootstrap token keeps working.
    assert admin_client.get("/kbs", headers=_auth()).status_code == 200


def test_revoke_unknown_token_is_404(admin_client):
    response = admin_client.delete("/auth/tokens/tok_missing", headers=_auth())

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_token_list_paginates_with_a_cursor(admin_client):
    first = _issue_token(admin_client, name="一").json()
    second = _issue_token(admin_client, name="二").json()

    page = admin_client.get("/auth/tokens?limit=1", headers=_auth()).json()
    assert len(page["items"]) == 1
    assert page["items"][0]["token_id"] == second["token_id"]
    assert page["next_cursor"]

    rest = admin_client.get(
        f"/auth/tokens?limit=1&cursor={page['next_cursor']}", headers=_auth()
    ).json()
    assert len(rest["items"]) == 1
    assert rest["items"][0]["token_id"] == first["token_id"]
    assert rest["next_cursor"] is None


def test_scope_is_checked_before_role():
    """An out-of-scope kb is 404 even when the role is also insufficient."""
    identity = Identity("tok_x", "x", "reader", ("2",), False)

    with pytest.raises(GroveError) as out_of_scope:
        authorize(identity, kb_id="5", minimum_role="writer")
    assert out_of_scope.value.code == "not_found"

    with pytest.raises(GroveError) as wrong_role:
        authorize(identity, kb_id="2", minimum_role="writer")
    assert wrong_role.value.code == "forbidden"


def test_scoped_reader_cannot_probe_out_of_scope_kbs(admin_client):
    token = _issue_token(admin_client, role="reader", kb_ids=["2"]).json()["token"]

    assert admin_client.get("/kbs/2", headers=_auth(token)).status_code == 200
    out_of_scope = admin_client.get("/kbs/5", headers=_auth(token))
    absent = admin_client.get("/kbs/9100", headers=_auth(token))

    assert out_of_scope.status_code == 404
    assert absent.status_code == 404
    assert out_of_scope.json()["error"]["message"] == (
        absent.json()["error"]["message"]
    )


def test_descriptor_reports_index_type_and_doc_count(
    index_db: Path, tmp_path, monkeypatch
):
    connection = sqlite3.connect(index_db)
    connection.execute("CREATE TABLE index__4242__source (id INTEGER PRIMARY KEY)")
    connection.execute("INSERT INTO index__4242__source VALUES (1), (2), (3)")
    connection.commit()
    connection.close()
    monkeypatch.setattr(
        "ktem.api.descriptor.qdrant_collection_facts", lambda *a, **k: None
    )
    monkeypatch.setattr("ktem.api.descriptor.faiss_store_facts", lambda path: None)
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", lambda *a, **k: 0)
    monkeypatch.setattr(
        "ktem.api.descriptor._source_timestamps", lambda kb_id: (None, None)
    )
    settings = _offline_settings(tmp_path)

    descriptor = build_descriptor(settings, _row(4242))

    assert descriptor.body["schema_version"] == "2"
    assert descriptor.body["index_type"] == "semantica"
    assert descriptor.body["doc_count"] == 3
    assert validate_payload("KbDescriptor", descriptor.body) == []


def test_error_codes_cover_the_v2_additions():
    for code, status in (
        ("forbidden", 403),
        ("conflict", 409),
        ("payload_too_large", 413),
        ("unsupported_media_type", 415),
        ("upstream_unavailable", 503),
    ):
        assert HTTP_STATUS_FOR_CODE[code] == status
        assert code in ERROR_CODES
    assert frozenset({"kb_rebuilding", "kb_not_ready", "rate_limited"}) == (
        RETRYABLE_CODES
    )


# ---------------------------------------------------------------------------
# KB create / update / delete (API-V2 Stage 2)
# ---------------------------------------------------------------------------


class _RecordingRunner:
    """Synchronous stand-in for ``KbTaskRunner`` used by the KB CRUD tests."""

    def __init__(self):
        self.provisioned: list[str] = []
        self.deleted: list[str] = []
        self.provision_error: Exception | None = None
        self.delete_error: Exception | None = None

    def provision(self, row):
        if self.provision_error is not None:
            raise self.provision_error
        self.provisioned.append(str(row.kb_id))

    def delete(self, row):
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(str(row.kb_id))

    def index_file(self, row, file_record) -> int:
        return 0

    def delete_file(self, row, file_record) -> None:
        return None


@pytest.fixture
def kb_store_db(tmp_path, monkeypatch) -> Path:
    """A fresh index database with only ``ktem__index``."""
    path = tmp_path / "kb_store.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE ktem__index (id INTEGER PRIMARY KEY, "
        "name VARCHAR NOT NULL UNIQUE, index_type VARCHAR NOT NULL, config JSON)"
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("GROVE_INDEX_DB", str(path))
    return path


def _kb_runtime_client(kb_scope: tuple[str, ...] = ()):
    settings = GroveApiSettings(
        api_key=API_KEY,
        kb_scope=kb_scope,
        vector_backend="faiss",
        graph_host="",
        validate_responses=True,
        kb_worker_enabled=False,
    )
    service = KnowledgeBaseService(settings)
    runner = _RecordingRunner()
    service.worker.runner = runner
    client = TestClient(create_app(settings, service, validate_responses=True))
    return client, service, runner, settings


@pytest.fixture
def kb_env(kb_store_db, monkeypatch):
    """KB CRUD client against a real temp DB, with the measurement legs stubbed."""
    monkeypatch.setattr("ktem.api.descriptor.faiss_store_facts", lambda path: None)
    monkeypatch.setattr(
        "ktem.api.descriptor.qdrant_collection_facts", lambda *a, **k: None
    )
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", lambda *a, **k: 0)
    monkeypatch.setattr(
        "ktem.api.descriptor._source_timestamps", lambda kb_id: (None, None)
    )

    def build(
        kb_scope: tuple[str, ...] = (),
    ) -> tuple[TestClient, KnowledgeBaseService, _RecordingRunner, GroveApiSettings]:
        return _kb_runtime_client(kb_scope)

    return build


def _kb_row(kb_store_db: Path, kb_id: str):
    connection = sqlite3.connect(kb_store_db)
    try:
        row = connection.execute(
            "SELECT name, index_type, config FROM ktem__index WHERE id = ?",
            (int(kb_id),),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return row[0], row[1], json.loads(row[2])


def test_create_kb_returns_201_provisioning_and_worker_finishes(kb_env, kb_store_db):
    client, service, runner, settings = kb_env()

    response = client.post(
        "/kbs", headers=_auth(), json={"name": "新品资料库", "description": "规格"}
    )

    assert response.status_code == 201
    body = response.json()
    assert validate_payload("KbDescriptor", body) == []
    kb_id = body["kb_id"]
    assert body["state"] == "provisioning"
    assert body["name"] == "新品资料库"
    assert body["description"] == "规格"
    assert body["index_type"] == "semantica"
    assert response.headers["Location"] == f"/kbs/{kb_id}"
    assert response.headers["Retry-After"] == "2"

    name, index_type, config = _kb_row(kb_store_db, kb_id)
    assert name == "新品资料库"
    assert index_type == "ktem.index.file.semantica.SemanticaFileIndex"
    assert config["grove_provisioning"] is True
    assert config["grove_index_type"] == "semantica"
    assert config["grove_created_at"]
    assert config["grove_description"] == "规格"

    during = client.get(f"/kbs/{kb_id}", headers=_auth())
    assert during.status_code == 200
    assert during.json()["state"] == "provisioning"

    assert service.worker.run_once() == 1
    assert runner.provisioned == [kb_id]
    _, _, config = _kb_row(kb_store_db, kb_id)
    assert "grove_provisioning" not in config

    after = client.get(f"/kbs/{kb_id}", headers=_auth())
    assert after.status_code == 200
    assert after.json()["state"] != "provisioning"
    assert validate_payload("KbDescriptor", after.json()) == []


def test_create_kb_collection_flavour_maps_to_file_index(kb_env, kb_store_db):
    client, _, _, _ = kb_env()

    response = client.post(
        "/kbs",
        headers=_auth(),
        json={"name": "纯文件集合", "index_type": "collection"},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["index_type"] == "collection"
    assert body["description"] is None
    _, index_type, config = _kb_row(kb_store_db, body["kb_id"])
    assert index_type == "ktem.index.file.FileIndex"
    assert config["grove_index_type"] == "collection"


def test_create_kb_name_is_unique_including_deleting_rows(kb_env):
    client, service, _, _ = kb_env()
    created = client.post("/kbs", headers=_auth(), json={"name": "重复库"})
    assert created.status_code == 201
    kb_id = created.json()["kb_id"]

    duplicate = client.post("/kbs", headers=_auth(), json={"name": "重复库"})
    assert duplicate.status_code == 409
    error = duplicate.json()["error"]
    assert error["code"] == "conflict"
    assert error["details"] == {"field": "name", "reason": "name_taken"}

    accepted = client.delete(f"/kbs/{kb_id}", headers=_auth())
    assert accepted.status_code == 202
    while_deleting = client.post("/kbs", headers=_auth(), json={"name": "重复库"})
    assert while_deleting.status_code == 409
    assert while_deleting.json()["error"]["details"]["reason"] == "name_taken"

    service.worker.run_once()
    recreated = client.post("/kbs", headers=_auth(), json={"name": "重复库"})
    assert recreated.status_code == 201


def test_create_kb_rejects_invalid_bodies(kb_env):
    client, _, _, _ = kb_env()

    missing = client.post("/kbs", headers=_auth(), json={})
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "invalid_request"
    assert missing.json()["error"]["details"]["field"] == "name"

    blank = client.post("/kbs", headers=_auth(), json={"name": "   "})
    assert blank.status_code == 400
    assert blank.json()["error"]["details"]["field"] == "name"

    too_long = client.post("/kbs", headers=_auth(), json={"name": "x" * 121})
    assert too_long.status_code == 400
    assert too_long.json()["error"]["details"]["field"] == "name"

    long_description = client.post(
        "/kbs", headers=_auth(), json={"name": "ok", "description": "y" * 2001}
    )
    assert long_description.status_code == 400
    assert long_description.json()["error"]["details"]["field"] == "description"

    unknown = client.post("/kbs", headers=_auth(), json={"name": "ok", "owner": "me"})
    assert unknown.status_code == 400
    assert unknown.json()["error"]["code"] == "invalid_request"

    bad_flavour = client.post(
        "/kbs", headers=_auth(), json={"name": "ok", "index_type": "other"}
    )
    assert bad_flavour.status_code == 400


def test_create_kb_requires_unscoped_admin(kb_env, admin_client):
    scoped_client, _, _, _ = kb_env(kb_scope=("2",))

    scoped = scoped_client.post("/kbs", headers=_auth(), json={"name": "x"})
    assert scoped.status_code == 403
    error = scoped.json()["error"]
    assert error["code"] == "forbidden"
    assert error["details"]["reason"] == "unscoped_admin_required"

    reader = _issue_token(admin_client, role="reader").json()["token"]
    scoped_admin = _issue_token(admin_client, role="admin", kb_ids=["2"]).json()[
        "token"
    ]
    for token in (reader, scoped_admin):
        response = admin_client.post(
            "/kbs", headers=_auth(token), json={"name": "token-kb"}
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "forbidden"


def test_patch_and_delete_check_scope_before_role(client, admin_client):
    out_of_scope_patch = client.patch("/kbs/9100", headers=_auth(), json={"name": "x"})
    out_of_scope_delete = client.delete("/kbs/9100", headers=_auth())
    assert out_of_scope_patch.status_code == 404
    assert out_of_scope_delete.status_code == 404
    assert out_of_scope_patch.json()["error"]["code"] == "not_found"

    reader = _issue_token(admin_client, role="reader", kb_ids=["2"]).json()["token"]
    in_scope_patch = admin_client.patch(
        "/kbs/2", headers=_auth(reader), json={"name": "x"}
    )
    in_scope_delete = admin_client.delete("/kbs/2", headers=_auth(reader))
    assert in_scope_patch.status_code == 403
    assert in_scope_delete.status_code == 403
    assert in_scope_patch.json()["error"]["code"] == "forbidden"

    # Out of scope for a scoped reader: 404, never 403 (write endpoints too).
    assert (
        admin_client.patch(
            "/kbs/5", headers=_auth(reader), json={"name": "x"}
        ).status_code
        == 404
    )
    assert admin_client.delete("/kbs/5", headers=_auth(reader)).status_code == 404


def test_patch_renames_clears_description_and_bumps_version(kb_env, kb_store_db):
    client, _, _, _ = kb_env()
    created = client.post(
        "/kbs", headers=_auth(), json={"name": "旧名字", "description": "旧描述"}
    ).json()
    kb_id = created["kb_id"]
    version_before = created["version"]

    renamed = client.patch(f"/kbs/{kb_id}", headers=_auth(), json={"name": "新名字"})
    assert renamed.status_code == 200
    body = renamed.json()
    assert validate_payload("KbDescriptor", body) == []
    assert body["name"] == "新名字"
    assert body["description"] == "旧描述"
    assert body["version"] > version_before
    assert renamed.headers["ETag"] == body["etag"]
    assert _kb_row(kb_store_db, kb_id)[0] == "新名字"

    cleared = client.patch(f"/kbs/{kb_id}", headers=_auth(), json={"description": None})
    assert cleared.status_code == 200
    assert cleared.json()["description"] is None
    assert cleared.json()["name"] == "新名字"
    assert cleared.json()["version"] > body["version"]
    assert client.get(f"/kbs/{kb_id}", headers=_auth()).json()["description"] is None

    other = client.post("/kbs", headers=_auth(), json={"name": "别的库"})
    assert other.status_code == 201
    clash = client.patch(f"/kbs/{kb_id}", headers=_auth(), json={"name": "别的库"})
    assert clash.status_code == 409
    assert clash.json()["error"]["details"] == {
        "field": "name",
        "reason": "name_taken",
    }
    assert _kb_row(kb_store_db, kb_id)[0] == "新名字"


def test_patch_expected_version_conflict_and_success(kb_env, kb_store_db):
    client, _, _, _ = kb_env()
    created = client.post("/kbs", headers=_auth(), json={"name": "并发库"}).json()
    kb_id = created["kb_id"]
    current = client.get(f"/kbs/{kb_id}", headers=_auth()).json()["version"]

    stale = client.patch(
        f"/kbs/{kb_id}",
        headers=_auth(),
        json={"name": "新并发库", "expected_version": current + 5},
    )
    assert stale.status_code == 409
    error = stale.json()["error"]
    assert error["code"] == "kb_version_stale"
    assert error["details"] == {
        "expected_version": current + 5,
        "current_version": current,
    }
    assert _kb_row(kb_store_db, kb_id)[0] == "并发库"

    empty = client.patch(f"/kbs/{kb_id}", headers=_auth(), json={})
    assert empty.status_code == 400
    assert empty.json()["error"]["code"] == "invalid_request"

    ok = client.patch(
        f"/kbs/{kb_id}",
        headers=_auth(),
        json={"name": "新并发库", "expected_version": current},
    )
    assert ok.status_code == 200
    assert ok.json()["name"] == "新并发库"
    assert ok.json()["version"] > current


def test_delete_kb_flow_is_async_idempotent_and_hides_data_plane(kb_env, kb_store_db):
    client, service, runner, _ = kb_env()
    created = client.post("/kbs", headers=_auth(), json={"name": "待删库"}).json()
    kb_id = created["kb_id"]
    service.worker.run_once()

    accepted = client.delete(f"/kbs/{kb_id}", headers=_auth())
    assert accepted.status_code == 202
    deletion = accepted.json()
    assert validate_payload("KbDeletion", deletion) == []
    assert deletion == {"kb_id": kb_id, "state": "deleting"}
    assert accepted.headers["Location"] == f"/kbs/{kb_id}"
    assert accepted.headers["Retry-After"] == "2"

    _, _, config = _kb_row(kb_store_db, kb_id)
    assert config["grove_deleting"] is True
    assert config["grove_deleting_since"]
    # State is still visible on the control plane while teardown is pending.
    during = client.get(f"/kbs/{kb_id}", headers=_auth())
    assert during.status_code == 200
    assert during.json()["state"] == "deleting"
    assert validate_payload("KbDescriptor", during.json()) == []
    listing = client.get("/kbs", headers=_auth()).json()
    assert [item["state"] for item in listing["items"]] == ["deleting"]
    filtered = client.get("/kbs?state=deleting", headers=_auth()).json()
    assert [item["kb_id"] for item in filtered["items"]] == [kb_id]

    # Data plane and writes answer 404 while deleting.
    search = client.post(f"/kbs/{kb_id}/search", headers=_auth(), json={"query": "x"})
    assert search.status_code == 404
    assert search.json()["error"]["code"] == "not_found"
    chat = client.post(f"/kbs/{kb_id}/chat", headers=_auth(), json={"query": "x"})
    assert chat.status_code == 404
    patch = client.patch(f"/kbs/{kb_id}", headers=_auth(), json={"name": "改名"})
    assert patch.status_code == 404

    again = client.delete(f"/kbs/{kb_id}", headers=_auth())
    assert again.status_code == 202
    assert again.json() == {"kb_id": kb_id, "state": "deleting"}

    # Worker tears down: row disappears, GET 404, DELETE 404.
    assert service.worker.run_once() == 1
    assert runner.deleted == [kb_id]
    gone = client.get(f"/kbs/{kb_id}", headers=_auth())
    assert gone.status_code == 404
    assert gone.json()["error"]["code"] == "not_found"
    assert client.get("/kbs", headers=_auth()).json()["items"] == []
    assert client.delete(f"/kbs/{kb_id}", headers=_auth()).status_code == 404
    assert (
        client.post(
            f"/kbs/{kb_id}/search", headers=_auth(), json={"query": "x"}
        ).status_code
        == 404
    )
    assert service.worker.run_once() == 0


def test_delete_unknown_kb_is_404(kb_env):
    client, _, _, _ = kb_env()

    response = client.delete("/kbs/424242", headers=_auth())

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_state_priority_and_gates():
    from ktem.api.descriptor import kb_state
    from ktem.api.index_store import IndexRow, VectorLegFacts

    settings = GroveApiSettings(
        api_key=API_KEY, vector_backend="qdrant", embedding_dimension=512
    )
    vectors = VectorLegFacts(
        backend="qdrant",
        endpoint="http://qdrant.test:6333",
        collection="kh_index_9",
        dimension=512,
        distance="cosine",
        point_count=4,
    )

    def row(config: dict):
        return IndexRow(
            kb_id="9",
            name="x",
            index_type="ktem.index.file.semantica.SemanticaFileIndex",
            config=config,
        )

    all_flags = {
        "grove_deleting": True,
        "grove_provisioning": True,
        "grove_rebuilding": True,
    }
    assert kb_state(settings, row(all_flags), vectors, 4, None).state == "deleting"
    assert (
        kb_state(
            settings,
            row({"grove_provisioning": True, "grove_rebuilding": True}),
            vectors,
            4,
            None,
        ).state
        == "provisioning"
    )
    assert (
        kb_state(settings, row({"grove_rebuilding": True}), vectors, 4, None).state
        == "rebuilding"
    )
    mismatched = VectorLegFacts(
        backend="qdrant",
        endpoint=None,
        collection="kh_index_9",
        dimension=2560,
        distance="cosine",
        point_count=4,
    )
    assert (
        kb_state(settings, row({}), mismatched, 4, "graph down").state
        == "migration_pending"
    )
    assert kb_state(settings, row({}), None, 0, None).state == "degraded"
    assert kb_state(settings, row({}), vectors, 0, None).state == "degraded"
    assert kb_state(settings, row({}), vectors, 4, None).state == "ready"


def test_deleting_descriptor_skips_leg_measurement(kb_store_db, monkeypatch):
    settings = GroveApiSettings(
        api_key=API_KEY,
        vector_backend="qdrant",
        qdrant_url="http://qdrant.test:6333",
        graph_host="falkordb.test",
    )
    connection = sqlite3.connect(kb_store_db)
    connection.execute(
        "INSERT INTO ktem__index VALUES (7, '待删', ?, ?)",
        (
            "ktem.index.file.semantica.SemanticaFileIndex",
            json.dumps(
                {
                    "grove_deleting": True,
                    "grove_deleting_since": "2026-12-01T00:00:00+08:00",
                }
            ),
        ),
    )
    connection.commit()
    connection.close()

    def _must_not_probe(*args, **kwargs):
        raise AssertionError("deleting descriptors must not measure legs")

    monkeypatch.setattr("ktem.api.descriptor.qdrant_collection_facts", _must_not_probe)
    monkeypatch.setattr("ktem.api.descriptor.faiss_store_facts", _must_not_probe)
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", _must_not_probe)

    from ktem.api.descriptor import build_descriptor
    from ktem.api.index_store import load_index_row

    stored = load_index_row("7")
    assert stored is not None
    descriptor = build_descriptor(settings, stored)
    assert descriptor.state == "deleting"
    assert descriptor.body["vectors"] is None
    assert validate_payload("KbDescriptor", descriptor.body) == []

    stub_delete = _descriptor_stub(settings, "7", state="deleting")
    from ktem.api.descriptor import retrieval_gate

    with pytest.raises(GroveError) as deleting:
        retrieval_gate(stub_delete, settings)
    assert deleting.value.code == "not_found"
    stub_provisioning = _descriptor_stub(settings, "7", state="provisioning")
    with pytest.raises(GroveError) as provisioning:
        retrieval_gate(stub_provisioning, settings)
    assert provisioning.value.code == "kb_not_ready"
    assert provisioning.value.retry_after_seconds == 2


def test_worker_recovers_pending_tasks_and_retries_failures(kb_store_db):
    settings = GroveApiSettings(api_key=API_KEY, kb_worker_enabled=False)
    connection = sqlite3.connect(kb_store_db)
    rows = [
        (1, "provisioning", json.dumps({"grove_provisioning": True})),
        (2, "deleting", json.dumps({"grove_deleting": True})),
        (
            3,
            "both",
            json.dumps({"grove_provisioning": True, "grove_deleting": True}),
        ),
    ]
    for kb_id, name, config in rows:
        connection.execute(
            "INSERT INTO ktem__index VALUES (?, ?, ?, ?)",
            (kb_id, name, "ktem.index.file.FileIndex", config),
        )
    connection.commit()
    connection.close()

    runner = _RecordingRunner()
    worker = KbWorker(settings, runner=runner, poll_seconds=0.1)

    assert worker.run_once() == 3
    assert sorted(runner.provisioned) == ["1"]
    assert sorted(runner.deleted) == ["2", "3"]
    assert _kb_row(kb_store_db, "1")[2] == {}
    assert worker.run_once() == 0

    # A failing task leaves its flag set for the next pass (idempotent retry).
    connection = sqlite3.connect(kb_store_db)
    connection.execute(
        "INSERT INTO ktem__index VALUES (4, 'retry', ?, ?)",
        ("ktem.index.file.FileIndex", json.dumps({"grove_provisioning": True})),
    )
    connection.commit()
    connection.close()
    runner.provision_error = RuntimeError("storage down")
    assert worker.run_once() == 0
    assert _kb_row(kb_store_db, "4")[2] == {"grove_provisioning": True}
    runner.provision_error = None
    assert worker.run_once() == 1
    assert "grove_provisioning" not in _kb_row(kb_store_db, "4")[2]


def test_default_runner_creates_and_removes_tables_and_storage(
    kb_store_db, tmp_path, monkeypatch
):
    from theflow.settings import settings as flowsettings

    monkeypatch.setenv("GROVE_VECTOR_BACKEND", "faiss")
    monkeypatch.setattr(flowsettings, "KH_USER_DATA_DIR", str(tmp_path / "user_data"))
    monkeypatch.setattr(
        flowsettings,
        "KH_FILESTORAGE_PATH",
        str(tmp_path / "user_data" / "files"),
    )
    settings = GroveApiSettings(api_key=API_KEY, vector_backend="faiss")
    row = create_index_row(
        name="runner-test",
        index_type="ktem.index.file.FileIndex",
        config={"grove_provisioning": True},
    )
    runner = KbTaskRunner(settings)

    runner.provision(row)
    connection = sqlite3.connect(kb_store_db)
    tables = {
        name
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    connection.close()
    assert {
        f"index__{row.kb_id}__source",
        f"index__{row.kb_id}__index",
        f"index__{row.kb_id}__group",
    } <= tables
    assert (tmp_path / "user_data" / "files" / f"index_{row.kb_id}").is_dir()

    # Simulate artifacts owned by the vector leg and file metadata.
    semantica = tmp_path / "user_data" / "semantica"
    (semantica / f"kh_index_{row.kb_id}").mkdir(parents=True)
    (semantica / f"index_{row.kb_id}").mkdir(parents=True)
    connection = sqlite3.connect(kb_store_db)
    connection.execute(
        "CREATE TABLE grove__files (file_id TEXT PRIMARY KEY, kb_id TEXT)"
    )
    connection.execute("INSERT INTO grove__files VALUES ('f1', ?)", (row.kb_id,))
    connection.execute(
        f"INSERT INTO index__{row.kb_id}__source (id) VALUES ('s1')"  # noqa: S608
    )
    connection.commit()
    connection.close()

    runner.delete(row)

    connection = sqlite3.connect(kb_store_db)
    remaining = {
        name
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    file_rows = connection.execute("SELECT COUNT(*) FROM grove__files").fetchone()[0]
    connection.close()
    assert not (
        remaining
        & {
            f"index__{row.kb_id}__source",
            f"index__{row.kb_id}__index",
            f"index__{row.kb_id}__group",
        }
    )
    assert file_rows == 0
    assert not (tmp_path / "user_data" / "files" / f"index_{row.kb_id}").exists()
    assert not (semantica / f"kh_index_{row.kb_id}").exists()
    assert not (semantica / f"index_{row.kb_id}").exists()


def test_default_runner_provision_and_delete_evict_vector_store_cache_and_files(
    kb_store_db, tmp_path, monkeypatch
):
    from ktem.index.file.semantica import pipelines
    from theflow.settings import settings as flowsettings

    monkeypatch.setenv("GROVE_VECTOR_BACKEND", "faiss")
    monkeypatch.setattr(flowsettings, "KH_USER_DATA_DIR", str(tmp_path / "user_data"))
    monkeypatch.setattr(
        flowsettings,
        "KH_FILESTORAGE_PATH",
        str(tmp_path / "user_data" / "files"),
    )
    settings = GroveApiSettings(api_key=API_KEY, vector_backend="faiss")
    row = create_index_row(
        name="runner-reuse-test",
        index_type="ktem.index.file.semantica.SemanticaFileIndex",
        config={"grove_provisioning": True},
    )
    collection = f"kh_index_{row.kb_id}"
    cache = {("qdrant", collection): object(), ("qdrant", "kh_index_2"): object()}
    verified = {("qdrant", collection)}
    monkeypatch.setattr(pipelines, "_semantica_stores", cache)
    monkeypatch.setattr(pipelines, "_semantica_verified_stores", verified)
    connection = sqlite3.connect(kb_store_db)
    connection.execute(
        "CREATE TABLE grove__files (file_id TEXT PRIMARY KEY, kb_id TEXT)"
    )
    connection.execute("INSERT INTO grove__files VALUES ('stale', ?)", (row.kb_id,))
    connection.execute("INSERT INTO grove__files VALUES ('other', '2')")
    connection.commit()
    connection.close()

    runner = KbTaskRunner(settings)
    runner.provision(row)

    # A reused kb id must not inherit the old files or vector-store client.
    assert ("qdrant", collection) not in cache
    assert ("qdrant", "kh_index_2") in cache
    assert ("qdrant", collection) not in verified
    connection = sqlite3.connect(kb_store_db)
    rows = [
        tuple(row)
        for row in connection.execute(
            "SELECT file_id, kb_id FROM grove__files ORDER BY file_id"
        )
    ]
    connection.close()
    assert rows == [("other", "2")]

    suffixed = ("faiss", f"{collection}--api-model")
    cache[suffixed] = object()
    runner.delete(row)
    assert suffixed not in cache


def test_kb_worker_settings_default_to_enabled_with_env_override(monkeypatch):
    monkeypatch.delenv("GROVE_KB_WORKER", raising=False)
    monkeypatch.delenv("GROVE_KB_WORKER_POLL_SECONDS", raising=False)
    default = GroveApiSettings.from_env()
    assert default.kb_worker_enabled is True
    assert default.kb_worker_poll_seconds == 2

    monkeypatch.setenv("GROVE_KB_WORKER", "false")
    monkeypatch.setenv("GROVE_KB_WORKER_POLL_SECONDS", "7")
    disabled = GroveApiSettings.from_env()
    assert disabled.kb_worker_enabled is False
    assert disabled.kb_worker_poll_seconds == 7


# ---------------------------------------------------------------------------
# document management + upload + async indexing (API-V2 Stage 3)
# ---------------------------------------------------------------------------


class _FileRunner(_RecordingRunner):
    """Runner double adding the two file-queue operations to lifecycle ones."""

    def __init__(self):
        super().__init__()
        self.indexed: list[tuple[str, Any, bool, bytes | None]] = []
        self.index_attempts = 0
        self.deleted_files: list[tuple[str, str]] = []
        self.index_result = 3
        self.index_error: Exception | None = None
        self.delete_file_error: Exception | None = None

    def index_file(self, row, file_record) -> int:
        from ktem.api.worker import upload_path

        self.index_attempts += 1
        if self.index_error is not None:
            raise self.index_error
        path = upload_path(str(row.kb_id), file_record.file_id, file_record.file_name)
        data = path.read_bytes() if path.exists() else None
        self.indexed.append((str(row.kb_id), file_record, path.exists(), data))
        return self.index_result

    def delete_file(self, row, file_record) -> None:
        if self.delete_file_error is not None:
            raise self.delete_file_error
        self.deleted_files.append((str(row.kb_id), file_record.file_id))


@pytest.fixture
def file_env(kb_store_db, tmp_path, monkeypatch):
    """Real service against a temp DB and temp storage, with legs stubbed ready."""
    from ktem.api.index_store import VectorLegFacts
    from theflow.settings import settings as flowsettings

    monkeypatch.setattr(flowsettings, "KH_USER_DATA_DIR", str(tmp_path / "user_data"))
    monkeypatch.setattr(
        flowsettings,
        "KH_FILESTORAGE_PATH",
        str(tmp_path / "user_data" / "files"),
    )

    def _faiss_facts(path):
        collection = path.name.split("--", 1)[0]
        return VectorLegFacts(
            backend="faiss",
            endpoint=None,
            collection=collection,
            dimension=512,
            distance="cosine",
            point_count=4,
            graph_name=collection,
        )

    monkeypatch.setattr("ktem.api.descriptor.faiss_store_facts", _faiss_facts)
    monkeypatch.setattr(
        "ktem.api.descriptor.qdrant_collection_facts", lambda *a, **k: None
    )
    monkeypatch.setattr("ktem.api.descriptor.graph_facts", lambda *a, **k: 4)
    monkeypatch.setattr(
        "ktem.api.descriptor._source_timestamps", lambda kb_id: (None, None)
    )

    def build(
        kb_scope: tuple[str, ...] = (),
        max_upload_bytes: int = 1024 * 1024,
        embedding_dimension: int | None = 512,
    ):
        settings = GroveApiSettings(
            api_key=API_KEY,
            kb_scope=kb_scope,
            vector_backend="faiss",
            embedding_dimension=embedding_dimension,
            max_upload_bytes=max_upload_bytes,
            kb_worker_enabled=False,
            validate_responses=True,
        )
        service = KnowledgeBaseService(settings)
        runner = _FileRunner()
        service.worker.runner = runner
        client = TestClient(create_app(settings, service, validate_responses=True))
        return client, service, runner, settings

    return build


def _insert_kb_row(kb_store_db: Path, kb_id: str, config: dict | None = None) -> None:
    connection = sqlite3.connect(kb_store_db)
    connection.execute(
        "INSERT INTO ktem__index (id, name, index_type, config) VALUES (?, ?, ?, ?)",
        (
            int(kb_id),
            f"知识库 {kb_id}",
            "ktem.index.file.semantica.SemanticaFileIndex",
            json.dumps(config or {}),
        ),
    )
    connection.commit()
    connection.close()


def _upload_files(
    name="示例文档.md", data=b"# title\n\nbody", content_type="text/markdown"
):
    if content_type is None:
        return {"file": (name, data)}
    return {"file": (name, data, content_type)}


def _grove_file_rows(kb_store_db: Path) -> list[tuple]:
    connection = sqlite3.connect(kb_store_db)
    try:
        try:
            return connection.execute(
                "SELECT file_id, kb_id, file_name, content_type, size_bytes, "
                "status, status_reason, chunk_count, created_at, updated_at, "
                "indexed_at FROM grove__files ORDER BY created_at, file_id"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        connection.close()


def test_list_files_paginates_and_hides_out_of_scope(file_env, kb_store_db):
    from ktem.api.index_store import create_file_record

    _insert_kb_row(kb_store_db, "2")
    _insert_kb_row(kb_store_db, "5")
    for index in range(3):
        create_file_record(
            file_id=f"file-{index}",
            kb_id="2",
            file_name=f"文档{index}.md",
            content_type="text/markdown",
            size_bytes=10 + index,
            created_at=f"2026-12-1{index}T09:00:00+08:00",
        )
    create_file_record(
        file_id="other-file",
        kb_id="5",
        file_name="elsewhere.md",
        content_type="text/markdown",
        size_bytes=4,
        created_at="2026-12-11T09:00:00+08:00",
    )
    client, _, _, _ = file_env(kb_scope=("2",))

    first = client.get("/kbs/2/files?limit=2", headers=_auth())
    assert first.status_code == 200
    body = first.json()
    assert validate_payload("FileList", body) == []
    assert body["kb_id"] == "2"
    assert [item["file_id"] for item in body["items"]] == ["file-0", "file-1"]
    assert body["next_cursor"]

    second = client.get(
        f"/kbs/2/files?limit=2&cursor={body['next_cursor']}", headers=_auth()
    )
    assert second.status_code == 200
    second_body = second.json()
    assert [item["file_id"] for item in second_body["items"]] == ["file-2"]
    assert second_body["next_cursor"] is None
    assert validate_payload("FileObject", second_body["items"][0]) == []

    out_of_scope = client.get("/kbs/5/files", headers=_auth())
    absent = client.get("/kbs/999/files", headers=_auth())
    assert out_of_scope.status_code == 404
    assert absent.status_code == 404
    assert out_of_scope.json()["error"]["message"] == absent.json()["error"]["message"]

    malformed = client.get("/kbs/2/files?cursor=not-a-cursor", headers=_auth())
    assert malformed.status_code == 400
    assert malformed.json()["error"]["details"]["field"] == "cursor"


def test_upload_requires_writer_and_checks_scope_before_role(file_env, kb_store_db):
    _insert_kb_row(kb_store_db, "2")
    _insert_kb_row(kb_store_db, "5")
    client, _, _, _ = file_env(kb_scope=())
    issued = client.post(
        "/auth/tokens",
        headers=_auth(),
        json={"name": "客服只读", "role": "reader", "kb_ids": ["2"]},
    )
    assert issued.status_code == 201
    reader_token = issued.json()["token"]

    forbidden = client.post(
        "/kbs/2/files", headers=_auth(reader_token), files=_upload_files()
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "forbidden"

    out_of_scope = client.post(
        "/kbs/5/files", headers=_auth(reader_token), files=_upload_files()
    )
    assert out_of_scope.status_code == 404
    assert out_of_scope.json()["error"]["code"] == "not_found"

    out_of_scope_delete = client.delete(
        "/kbs/5/files/any-file", headers=_auth(reader_token)
    )
    assert out_of_scope_delete.status_code == 404

    reader_delete = client.delete("/kbs/2/files/any-file", headers=_auth(reader_token))
    assert reader_delete.status_code == 403
    assert _grove_file_rows(kb_store_db) == []


def test_upload_202_then_worker_marks_ready_with_chunk_count(file_env, kb_store_db):
    from ktem.api.worker import upload_path

    _insert_kb_row(kb_store_db, "2")
    client, service, runner, _ = file_env()

    response = client.post("/kbs/2/files", headers=_auth(), files=_upload_files())
    assert response.status_code == 202
    accepted = response.json()
    assert validate_payload("FileObject", accepted) == []
    assert accepted["file_name"] == "示例文档.md"
    assert accepted["content_type"] == "text/markdown"
    assert accepted["size_bytes"] == len(b"# title\n\nbody")
    assert accepted["status"] == "pending"
    assert accepted["status_reason"] is None
    assert accepted["chunk_count"] == 0
    assert accepted["indexed_at"] is None
    assert response.headers["Location"] == f"/kbs/2/files/{accepted['file_id']}"
    assert response.headers["Retry-After"] == "2"

    stored = upload_path("2", accepted["file_id"], "示例文档.md")
    assert stored.is_file()
    assert stored.read_bytes() == b"# title\n\nbody"

    during = client.get(f"/kbs/2/files/{accepted['file_id']}", headers=_auth())
    assert during.status_code == 200
    assert during.json()["status"] == "pending"
    assert validate_payload("FileObject", during.json()) == []

    runner.index_result = 7
    assert service.worker.run_once() == 1
    assert len(runner.indexed) == 1
    kb_id, record, existed, data = runner.indexed[0]
    assert kb_id == "2"
    assert record.file_id == accepted["file_id"]
    assert existed is True
    assert data == b"# title\n\nbody"

    after = client.get(f"/kbs/2/files/{accepted['file_id']}", headers=_auth())
    assert after.status_code == 200
    ready = after.json()
    assert ready["status"] == "ready"
    assert ready["chunk_count"] == 7
    assert ready["status_reason"] is None
    assert ready["indexed_at"]
    assert validate_payload("FileObject", ready) == []

    listed = client.get("/kbs/2/files", headers=_auth()).json()
    assert [item["file_id"] for item in listed["items"]] == [accepted["file_id"]]
    descriptor = client.get("/kbs/2", headers=_auth()).json()
    assert descriptor["doc_count"] == 1


def test_failed_indexing_is_terminal_with_reason(file_env, kb_store_db):
    _insert_kb_row(kb_store_db, "2")
    client, service, runner, _ = file_env()
    created = client.post("/kbs/2/files", headers=_auth(), files=_upload_files()).json()

    runner.index_error = RuntimeError("no extractable text: image-only PDF")
    assert service.worker.run_once() == 0

    failed = client.get(f"/kbs/2/files/{created['file_id']}", headers=_auth()).json()
    assert failed["status"] == "failed"
    assert "no extractable text" in failed["status_reason"]
    assert failed["chunk_count"] == 0
    assert failed["indexed_at"] is None
    assert validate_payload("FileObject", failed) == []

    runner.index_error = None
    assert service.worker.run_once() == 0
    assert runner.index_attempts == 1
    assert runner.indexed == []


def test_upload_over_max_bytes_is_413_without_writing(file_env, kb_store_db):
    _insert_kb_row(kb_store_db, "2")
    client, _, _, _ = file_env(max_upload_bytes=10)

    response = client.post(
        "/kbs/2/files",
        headers=_auth(),
        files=_upload_files("big.md", b"12345678901", "text/markdown"),
    )

    assert response.status_code == 413
    error = response.json()["error"]
    assert error["code"] == "payload_too_large"
    assert error["details"]["max_bytes"] == 10
    assert _grove_file_rows(kb_store_db) == []


def test_upload_unsupported_media_type_is_415_before_storage(file_env, kb_store_db):
    _insert_kb_row(kb_store_db, "2")
    client, _, _, _ = file_env()

    by_suffix = client.post(
        "/kbs/2/files",
        headers=_auth(),
        files=_upload_files("malware.exe", b"MZ", "application/octet-stream"),
    )
    assert by_suffix.status_code == 415
    error = by_suffix.json()["error"]
    assert error["code"] == "unsupported_media_type"
    assert error["details"]["content_type"] == "application/octet-stream"

    by_mismatch = client.post(
        "/kbs/2/files",
        headers=_auth(),
        files=_upload_files("notes.md", b"# hi", "image/png"),
    )
    assert by_mismatch.status_code == 415
    assert by_mismatch.json()["error"]["details"]["content_type"] == "image/png"
    assert _grove_file_rows(kb_store_db) == []


def test_upload_state_gates_answer_503_404_and_accept_an_empty_kb(
    file_env, kb_store_db, monkeypatch
):
    _insert_kb_row(kb_store_db, "10", {"grove_provisioning": True})
    _insert_kb_row(kb_store_db, "11", {"grove_rebuilding": True})
    _insert_kb_row(kb_store_db, "12", {"grove_deleting": True})
    _insert_kb_row(kb_store_db, "13")
    client, _, _, _ = file_env()

    provisioning = client.post("/kbs/10/files", headers=_auth(), files=_upload_files())
    assert provisioning.status_code == 503
    assert provisioning.json()["error"]["code"] == "kb_not_ready"
    assert provisioning.headers["Retry-After"] == "2"

    rebuilding = client.post("/kbs/11/files", headers=_auth(), files=_upload_files())
    assert rebuilding.status_code == 503
    assert rebuilding.json()["error"]["code"] == "kb_rebuilding"
    assert rebuilding.headers["Retry-After"] == "60"

    deleting = client.post("/kbs/12/files", headers=_auth(), files=_upload_files())
    assert deleting.status_code == 404
    assert deleting.json()["error"]["code"] == "not_found"

    # Recently-created empty kb: provisioning is cleared, no vector leg yet ->
    # degraded. That is the state the first upload arrives in, so file writes
    # are accepted; search/chat still refuse until vectors exist.
    monkeypatch.setattr("ktem.api.descriptor.faiss_store_facts", lambda path: None)
    no_vectors = client.post("/kbs/13/files", headers=_auth(), files=_upload_files())
    assert no_vectors.status_code == 202
    assert no_vectors.json()["status"] == "pending"
    assert no_vectors.json()["chunk_count"] == 0
    unknown_delete = client.delete("/kbs/13/files/does-not-exist", headers=_auth())
    assert unknown_delete.status_code == 404
    assert unknown_delete.json()["error"]["code"] == "not_found"
    blocked_search = client.post("/kbs/13/search", headers=_auth(), json={"query": "x"})
    assert blocked_search.status_code == 503
    assert blocked_search.json()["error"]["code"] == "kb_not_ready"


def test_upload_to_fresh_empty_kb_then_indexing_reaches_ready(
    file_env, kb_store_db, monkeypatch
):
    from ktem.api.index_store import VectorLegFacts

    _insert_kb_row(kb_store_db, "2")
    client, service, runner, _ = file_env()
    facts: dict[str, Any] = {"value": None}
    monkeypatch.setattr(
        "ktem.api.descriptor.faiss_store_facts", lambda path: facts["value"]
    )

    before = client.get("/kbs/2", headers=_auth()).json()
    assert before["state"] == "degraded"
    assert before["vectors"] is None

    response = client.post("/kbs/2/files", headers=_auth(), files=_upload_files())
    assert response.status_code == 202
    accepted = response.json()
    assert accepted["status"] == "pending"
    assert accepted["chunk_count"] == 0

    runner.index_result = 3
    facts["value"] = VectorLegFacts(
        backend="faiss",
        endpoint=None,
        collection="kh_index_2",
        dimension=512,
        distance="cosine",
        point_count=3,
        graph_name="kh_index_2",
    )
    assert service.worker.run_once() == 1

    indexed = client.get(f"/kbs/2/files/{accepted['file_id']}", headers=_auth()).json()
    assert indexed["status"] == "ready"
    assert indexed["chunk_count"] == 3
    after = client.get("/kbs/2", headers=_auth()).json()
    assert after["state"] == "ready"
    assert after["vectors"]["point_count"] == 3
    assert after["doc_count"] == 1


def test_upload_migration_pending_is_kb_not_ready(file_env, kb_store_db, monkeypatch):
    from ktem.api.index_store import VectorLegFacts

    _insert_kb_row(kb_store_db, "2")
    client, _, _, _ = file_env(embedding_dimension=512)
    monkeypatch.setattr(
        "ktem.api.descriptor.faiss_store_facts",
        lambda path: VectorLegFacts(
            backend="faiss",
            endpoint=None,
            collection=path.name,
            dimension=256,
            distance="cosine",
            point_count=4,
            graph_name=path.name,
        ),
    )

    response = client.post("/kbs/2/files", headers=_auth(), files=_upload_files())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "kb_not_ready"


def test_delete_file_is_synchronous_204_and_repeat_is_404(file_env, kb_store_db):
    from ktem.api.worker import upload_path

    _insert_kb_row(kb_store_db, "2")
    client, service, runner, _ = file_env()
    created = client.post("/kbs/2/files", headers=_auth(), files=_upload_files()).json()
    stored = upload_path("2", created["file_id"], created["file_name"])
    assert stored.is_file()

    deleted = client.delete(f"/kbs/2/files/{created['file_id']}", headers=_auth())
    assert deleted.status_code == 204
    assert deleted.content == b""
    assert runner.deleted_files == [("2", created["file_id"])]
    assert not stored.exists()
    assert _grove_file_rows(kb_store_db) == []
    assert (
        client.get(f"/kbs/2/files/{created['file_id']}", headers=_auth()).status_code
        == 404
    )
    assert (
        client.delete(f"/kbs/2/files/{created['file_id']}", headers=_auth()).status_code
        == 404
    )
    assert (
        client.delete("/kbs/2/files/missing-file", headers=_auth()).status_code == 404
    )

    # Ready file deletion after a worker pass follows the same path.
    service.worker.runner.delete_file_error = None
    second = client.post(
        "/kbs/2/files", headers=_auth(), files=_upload_files("b.md", b"second")
    ).json()
    assert service.worker.run_once() == 1
    assert (
        client.delete(f"/kbs/2/files/{second['file_id']}", headers=_auth()).status_code
        == 204
    )
    assert ("2", second["file_id"]) in runner.deleted_files


def test_reuploading_the_same_filename_creates_a_second_file(file_env, kb_store_db):
    """Re-uploading the same filename/bytes is a new, independent file."""
    _insert_kb_row(kb_store_db, "2")
    client, service, runner, _ = file_env()
    runner.index_result = 5

    accepted = [
        client.post("/kbs/2/files", headers=_auth(), files=_upload_files())
        for _ in range(2)
    ]
    assert [response.status_code for response in accepted] == [202, 202]
    first_id, second_id = (response.json()["file_id"] for response in accepted)
    assert first_id != second_id
    assert [response.json()["file_name"] for response in accepted] == [
        "示例文档.md",
        "示例文档.md",
    ]

    assert service.worker.run_once() == 2
    rows = _grove_file_rows(kb_store_db)
    assert {row[0] for row in rows} == {first_id, second_id}
    assert {(row[2], row[5], row[7]) for row in rows} == {("示例文档.md", "ready", 5)}

    listed = client.get("/kbs/2/files", headers=_auth()).json()
    assert {item["file_id"] for item in listed["items"]} == {first_id, second_id}
    assert [item["status"] for item in listed["items"]] == ["ready", "ready"]
    assert client.get("/kbs/2", headers=_auth()).json()["doc_count"] == 2

    # Deleting one leaves the other upload untouched.
    assert client.delete(f"/kbs/2/files/{first_id}", headers=_auth()).status_code == 204
    remaining = client.get("/kbs/2/files", headers=_auth()).json()
    assert [item["file_id"] for item in remaining["items"]] == [second_id]
    assert remaining["items"][0]["status"] == "ready"
    assert client.get(f"/kbs/2/files/{first_id}", headers=_auth()).status_code == 404
    assert client.get("/kbs/2", headers=_auth()).json()["doc_count"] == 1


def _kb_source_table(db_path: Path, kb_id: str = "2"):
    """A ktem-DB engine holding one kb's ``index__{kb}__source`` table."""
    from sqlalchemy import JSON, Column, DateTime, Integer, String, create_engine
    from sqlalchemy.orm import declarative_base

    base = declarative_base()
    source = type(
        "Source",
        (base,),
        {
            "__tablename__": f"index__{kb_id}__source",
            "id": Column(String, primary_key=True),
            "name": Column(String, unique=True),
            "path": Column(String),
            "size": Column(Integer, default=0),
            "date_created": Column(DateTime(timezone=True)),
            "user": Column(String, default=""),
            "note": Column(JSON, default={}),
        },
    )
    engine = create_engine(f"sqlite:///{db_path}")
    base.metadata.create_all(engine)
    return engine, source


def test_store_uploaded_source_keeps_the_filename_and_unique_ledger_name(
    kb_store_db, tmp_path, monkeypatch
):
    """``Source.name`` is UNIQUE: the first upload keeps the plain filename, a
    repeated one gets the api file_id appended so both rows can coexist."""
    from types import SimpleNamespace

    from ktem.api.index_store import FileRecord
    from sqlalchemy.orm import Session

    engine, source = _kb_source_table(kb_store_db)
    monkeypatch.setattr("ktem.db.models.engine", engine)
    pipeline = SimpleNamespace(Source=source, FSPath=tmp_path / "files" / "index_2")
    upload = tmp_path / "uploads" / "policy.md"
    upload.parent.mkdir(parents=True)
    upload.write_bytes(b"# return policy\n")

    def record(file_id: str) -> FileRecord:
        return FileRecord(
            file_id=file_id,
            kb_id="2",
            file_name="policy.md",
            content_type="text/markdown",
            size_bytes=len(b"# return policy\n"),
            status="indexing",
            status_reason=None,
            chunk_count=0,
            created_at="2026-12-21T10:00:00+08:00",
            updated_at="2026-12-21T10:00:00+08:00",
            indexed_at=None,
        )

    runner = KbTaskRunner(GroveApiSettings(api_key=API_KEY, vector_backend="faiss"))
    runner._store_uploaded_source(pipeline, record("11111111-aaaa"), upload)
    runner._store_uploaded_source(pipeline, record("22222222-bbbb"), upload)

    with Session(engine) as session:
        names = dict(session.query(source.id, source.name).all())
    assert names == {
        "11111111-aaaa": "policy.md",
        "22222222-bbbb": "policy.md (22222222)",
    }

    # A row already holding the short variant pushes the next upload to the
    # full file_id, which still cannot collide.
    with Session(engine) as session:
        session.add(
            source(id="99999999-zzzz", name="policy.md (33333333)", path="h", size=1)
        )
        session.commit()
    runner._store_uploaded_source(pipeline, record("33333333-cccc"), upload)
    with Session(engine) as session:
        names = dict(session.query(source.id, source.name).all())
    assert names["33333333-cccc"] == "policy.md (33333333-cccc)"


def test_backfill_grove_files_from_sources_is_idempotent(file_env, kb_store_db):
    _insert_kb_row(kb_store_db, "2")
    connection = sqlite3.connect(kb_store_db)
    connection.execute(
        "CREATE TABLE index__2__source (id VARCHAR PRIMARY KEY, name VARCHAR, "
        "path VARCHAR, size INTEGER, date_created DATETIME, user VARCHAR, note JSON)"
    )
    connection.executemany(
        "INSERT INTO index__2__source (id, name, path, size, date_created) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            ("legacy-1", "旧文档一.md", "hash1", 100, "2026-12-01 09:00:00"),
            ("legacy-2", "旧文档二.pdf", "hash2", 200, "2026-12-02 09:00:00"),
        ],
    )
    connection.execute(
        "CREATE TABLE index__2__index (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "source_id VARCHAR, target_id VARCHAR, relation_type VARCHAR, user VARCHAR)"
    )
    connection.executemany(
        "INSERT INTO index__2__index (source_id, target_id, relation_type) "
        "VALUES (?, ?, ?)",
        [
            ("legacy-1", "chunk-1", "vector"),
            ("legacy-1", "chunk-1", "document"),
            ("legacy-1", "chunk-2", "vector"),
            ("legacy-2", "chunk-3", "document"),
        ],
    )
    connection.commit()
    connection.close()
    client, _, _, _ = file_env()

    first = client.get("/kbs/2/files", headers=_auth())
    assert first.status_code == 200
    items = first.json()["items"]
    assert validate_payload("FileList", first.json()) == []
    assert [item["file_id"] for item in items] == ["legacy-1", "legacy-2"]
    assert [item["status"] for item in items] == ["ready", "ready"]
    assert [item["chunk_count"] for item in items] == [2, 1]
    assert [item["file_name"] for item in items] == ["旧文档一.md", "旧文档二.pdf"]
    assert [item["size_bytes"] for item in items] == [100, 200]

    # A pending API upload adds a third row; doc_count counts every status and
    # a second read/backfill pass must not duplicate the legacy rows.
    uploaded = client.post(
        "/kbs/2/files", headers=_auth(), files=_upload_files("新文档.md", b"new")
    )
    assert uploaded.status_code == 202
    again = client.get("/kbs/2/files", headers=_auth()).json()
    assert len(again["items"]) == 3
    assert client.get("/kbs/2", headers=_auth()).json()["doc_count"] == 3
    rows = _grove_file_rows(kb_store_db)
    assert len(rows) == 3
    assert len({row[0] for row in rows}) == 3

    # Deleting a backfilled legacy file also drops its source row so the next
    # read's backfill cannot resurrect it.
    deleted = client.delete("/kbs/2/files/legacy-1", headers=_auth())
    assert deleted.status_code == 204
    remaining = client.get("/kbs/2/files", headers=_auth()).json()["items"]
    assert [item["file_id"] for item in remaining] == [
        "legacy-2",
        uploaded.json()["file_id"],
    ]
    assert client.get("/kbs/2/files/legacy-1", headers=_auth()).status_code == 404


def test_chunk_count_counts_each_chunk_once(kb_store_db):
    """A chunk holds one ``document`` row and one ``vector`` row in the ledger;
    only one of them may be counted."""
    from ktem.api.index_store import chunk_count_for_file

    connection = sqlite3.connect(kb_store_db)
    connection.execute(
        "CREATE TABLE index__2__index (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "source_id VARCHAR, target_id VARCHAR, relation_type VARCHAR, user VARCHAR)"
    )
    connection.executemany(
        "INSERT INTO index__2__index (source_id, target_id, relation_type) "
        "VALUES (?, ?, ?)",
        [
            ("file-1", "doc-1", "document"),
            ("file-1", "vec-1", "vector"),
            ("file-1", "doc-2", "document"),
            ("file-1", "vec-2", "vector"),
            ("file-docs-only", "doc-3", "document"),
        ],
    )
    connection.commit()
    connection.close()

    assert chunk_count_for_file("2", "file-1") == 2
    assert chunk_count_for_file("2", "file-docs-only") == 1
    assert chunk_count_for_file("2", "unknown-file") == 0


def test_recompute_ready_chunk_counts_repairs_doubled_rows_once(kb_store_db):
    from ktem.api.index_store import create_file_record, recompute_ready_chunk_counts

    _insert_kb_row(kb_store_db, "2")
    for index in range(4):
        create_file_record(
            file_id=f"file-{index}",
            kb_id="2",
            file_name=f"文档{index}.md",
            content_type="text/markdown",
            size_bytes=10,
            created_at="2026-12-21T09:00:00+08:00",
        )
    connection = sqlite3.connect(kb_store_db)
    connection.executemany(
        "UPDATE grove__files SET status = ?, chunk_count = ?, updated_at = ? "
        "WHERE file_id = ?",
        [
            ("ready", 2, "2026-12-21T09:05:00+08:00", "file-0"),
            ("ready", 6, "2026-12-21T09:05:00+08:00", "file-1"),
            ("pending", 0, "2026-12-21T09:05:00+08:00", "file-2"),
            ("failed", 4, "2026-12-21T09:06:00+08:00", "file-3"),
        ],
    )
    connection.execute(
        "CREATE TABLE index__2__index (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "source_id VARCHAR, target_id VARCHAR, relation_type VARCHAR, user VARCHAR)"
    )
    connection.executemany(
        "INSERT INTO index__2__index (source_id, target_id, relation_type) "
        "VALUES (?, ?, ?)",
        [
            ("file-0", "doc-1", "document"),
            ("file-0", "vec-1", "vector"),
            ("file-1", "doc-2", "document"),
            ("file-1", "vec-2", "vector"),
            ("file-1", "doc-3", "document"),
            ("file-1", "vec-3", "vector"),
            ("file-1", "doc-4", "document"),
            ("file-1", "vec-4", "vector"),
        ],
    )
    connection.commit()
    connection.close()

    assert recompute_ready_chunk_counts() == 2
    # Second pass finds nothing to change.
    assert recompute_ready_chunk_counts() == 0

    rows = {row[0]: row for row in _grove_file_rows(kb_store_db)}
    assert (rows["file-0"][5], rows["file-0"][7]) == ("ready", 1)
    assert (rows["file-1"][5], rows["file-1"][7]) == ("ready", 3)
    # Only chunk_count is written: status and timestamps stay as stored.
    assert rows["file-0"][9] == "2026-12-21T09:05:00+08:00"
    assert (rows["file-2"][5], rows["file-2"][7]) == ("pending", 0)
    assert (rows["file-3"][5], rows["file-3"][7]) == ("failed", 4)


def test_api_startup_recomputes_doubled_ready_chunk_counts(file_env, kb_store_db):
    from ktem.api.index_store import create_file_record

    _insert_kb_row(kb_store_db, "2")
    created = create_file_record(
        file_id="legacy-row",
        kb_id="2",
        file_name="演示文档.md",
        content_type="text/markdown",
        size_bytes=42,
        created_at="2026-12-21T09:00:00+08:00",
    )
    connection = sqlite3.connect(kb_store_db)
    connection.execute(
        "UPDATE grove__files SET status = 'ready', chunk_count = 2, "
        "indexed_at = '2026-12-21T09:00:05+08:00' WHERE file_id = ?",
        (created.file_id,),
    )
    connection.execute(
        "CREATE TABLE index__2__index (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "source_id VARCHAR, target_id VARCHAR, relation_type VARCHAR, user VARCHAR)"
    )
    connection.executemany(
        "INSERT INTO index__2__index (source_id, target_id, relation_type) "
        "VALUES (?, ?, ?)",
        [("legacy-row", "doc-1", "document"), ("legacy-row", "vec-1", "vector")],
    )
    connection.commit()
    connection.close()

    client, _, _, _ = file_env()
    with client:  # entering the client runs the app's startup passes
        files = client.get("/kbs/2/files", headers=_auth()).json()
    assert [item["chunk_count"] for item in files["items"]] == [1]
    assert [item["status"] for item in files["items"]] == ["ready"]


def test_file_worker_recovers_interrupted_indexing(kb_store_db, tmp_path):
    from ktem.api.index_store import create_file_record

    _insert_kb_row(kb_store_db, "2")
    settings = GroveApiSettings(
        api_key=API_KEY, vector_backend="faiss", kb_worker_enabled=False
    )
    created = create_file_record(
        file_id="interrupted-file",
        kb_id="2",
        file_name="doc.md",
        content_type="text/markdown",
        size_bytes=3,
        created_at="2026-12-11T09:00:00+08:00",
    )
    # Simulate a crash after the row was claimed for indexing.
    from ktem.api.index_store import claim_pending_file

    assert claim_pending_file(created.file_id, "2026-12-11T09:00:01+08:00")
    connection = sqlite3.connect(kb_store_db)
    assert (
        connection.execute(
            "SELECT status FROM grove__files WHERE file_id = ?",
            (created.file_id,),
        ).fetchone()[0]
        == "indexing"
    )
    connection.close()

    runner = _FileRunner()
    runner.index_result = 4
    worker = KbWorker(settings, runner=runner, poll_seconds=0.1)

    assert worker.run_once() == 1
    assert len(runner.indexed) == 1
    row = (
        sqlite3.connect(kb_store_db)
        .execute(
            "SELECT status, chunk_count, indexed_at FROM grove__files "
            "WHERE file_id = ?",
            (created.file_id,),
        )
        .fetchone()
    )
    assert row[0] == "ready"
    assert row[1] == 4
    assert row[2]


def test_file_worker_recovers_interrupted_indexing_on_startup_once(
    kb_store_db,
):
    from ktem.api.index_store import create_file_record, recover_interrupted_files

    _insert_kb_row(kb_store_db, "2")
    created = create_file_record(
        file_id="interrupted-2",
        kb_id="2",
        file_name="doc.md",
        content_type="text/markdown",
        size_bytes=3,
        created_at="2026-12-11T09:00:00+08:00",
    )
    connection = sqlite3.connect(kb_store_db)
    connection.execute(
        "UPDATE grove__files SET status = 'indexing' WHERE file_id = ?",
        (created.file_id,),
    )
    connection.commit()
    connection.close()

    assert recover_interrupted_files("2026-12-11T10:00:00+08:00") == 1
    row = (
        sqlite3.connect(kb_store_db)
        .execute(
            "SELECT status, updated_at FROM grove__files WHERE file_id = ?",
            (created.file_id,),
        )
        .fetchone()
    )
    assert row == ("pending", "2026-12-11T10:00:00+08:00")


# ---------------------------------------------------------------------------
# ontology write + version history (API-V2 Stage 4)
# ---------------------------------------------------------------------------

#: The replacement document imported through PUT: fewer classes than ONTOLOGY so
#: the descriptor's counts and the version label visibly change.
IMPORTED_ONTOLOGY = {
    "name": "AftersalesPolicy",
    "base_uri": "https://grove.example.org/ontology/aftersales/",
    "version": "2026-12-19",
    "classes": [
        {"name": "ReturnRequest", "label": "退货申请", "comment": "客户提交的退货请求"},
        {"name": "TimeWindow", "label": "时限"},
    ],
    "properties": [
        {
            "name": "hasReturnWindow",
            "label": "退货期限",
            "domain": ["ReturnRequest"],
            "range": ["TimeWindow"],
        }
    ],
    "competency_questions": ["退货期限是多少天？"],
}


def _legacy_ontology_config() -> dict[str, Any]:
    return {
        "obie_ontology": json.dumps(ONTOLOGY, ensure_ascii=False),
        "obie_ontology_updated_at": "2026-11-30T16:20:00+08:00",
    }


def test_put_ontology_appends_version_and_advances_descriptor(file_env, kb_store_db):
    _insert_kb_row(kb_store_db, "2", _legacy_ontology_config())
    client, service, runner, _ = file_env()

    before = client.get("/kbs/2", headers=_auth())
    assert before.status_code == 200
    before_body = before.json()
    assert before_body["state"] == "ready"
    old_version_id = before_body["ontology"]["current_version_id"]
    assert old_version_id.startswith("ov_")
    legacy_list = client.get("/kbs/2/ontology/versions", headers=_auth()).json()
    assert validate_payload("OntologyVersionList", legacy_list) == []
    assert [item["version_id"] for item in legacy_list["items"]] == [old_version_id]
    assert legacy_list["items"][0]["source"] == "generated"
    assert legacy_list["items"][0]["is_current"] is True

    response = client.put("/kbs/2/ontology", headers=_auth(), json=IMPORTED_ONTOLOGY)

    assert response.status_code == 201
    summary = response.json()
    assert validate_payload("OntologyVersionSummary", summary) == []
    assert summary["source"] == "imported"
    assert summary["version_label"] == "2026-12-19"
    assert summary["is_current"] is True
    assert summary["class_count"] == 2
    assert summary["property_count"] == 1
    new_version_id = summary["version_id"]
    assert new_version_id.startswith("ov_")
    assert new_version_id != old_version_id
    assert response.headers["Location"] == f"/kbs/2/ontology/versions/{new_version_id}"
    assert response.headers["ETag"]

    after = client.get("/kbs/2", headers=_auth())
    assert after.status_code == 200
    after_body = after.json()
    assert validate_payload("KbDescriptor", after_body) == []
    assert after_body["version"] > before_body["version"]
    assert after_body["etag"] != before_body["etag"]
    assert response.headers["ETag"] == after_body["etag"]
    ontology = after_body["ontology"]
    assert ontology["current_version_id"] == new_version_id
    assert ontology["version_label"] == "2026-12-19"
    assert ontology["class_count"] == 2
    assert ontology["property_count"] == 1
    assert ontology["definition_url"] == (f"/kbs/2/ontology/versions/{new_version_id}")

    listing = client.get("/kbs/2/ontology/versions", headers=_auth()).json()
    assert validate_payload("OntologyVersionList", listing) == []
    assert [item["version_id"] for item in listing["items"]] == [
        new_version_id,
        old_version_id,
    ]
    assert [item["is_current"] for item in listing["items"]] == [True, False]
    assert [item["source"] for item in listing["items"]] == [
        "imported",
        "generated",
    ]

    got_new = client.get(
        f"/kbs/2/ontology/versions/{new_version_id}?format=json", headers=_auth()
    )
    assert got_new.status_code == 200
    assert got_new.json() == IMPORTED_ONTOLOGY
    assert got_new.headers["ETag"] == f'W/"{new_version_id}"'
    got_old = client.get(
        f"/kbs/2/ontology/versions/{old_version_id}?format=json", headers=_auth()
    )
    assert got_old.status_code == 200
    assert got_old.json() == ONTOLOGY
    assert got_old.headers["ETag"] == f'W/"{old_version_id}"'
    current = client.get(
        "/kbs/2/ontology/versions/current?format=json", headers=_auth()
    )
    assert current.status_code == 200
    assert current.json() == IMPORTED_ONTOLOGY
    turtle = client.get(f"/kbs/2/ontology/versions/{new_version_id}", headers=_auth())
    assert turtle.status_code == 200
    assert turtle.headers["content-type"].startswith("text/turtle")
    assert ":ReturnRequest a owl:Class" in turtle.text

    _, _, config = _kb_row(kb_store_db, "2")
    assert json.loads(config["obie_ontology"]) == IMPORTED_ONTOLOGY
    assert config["grove_ontology_current_version_id"] == new_version_id
    versions = config["grove_ontology_versions"]
    assert [item["version_id"] for item in versions] == [
        old_version_id,
        new_version_id,
    ]
    assert [item["source"] for item in versions] == ["generated", "imported"]
    assert versions[1]["version_label"] == "2026-12-19"
    assert versions[1]["document"] == IMPORTED_ONTOLOGY

    # Only the definition changed: no re-extraction task is queued.
    assert service.worker.run_once() == 0
    assert runner.indexed == []


def test_put_ontology_if_match_mismatch_is_409_and_writes_nothing(
    file_env, kb_store_db
):
    _insert_kb_row(kb_store_db, "2")
    client, _, _, _ = file_env()
    before = client.get("/kbs/2", headers=_auth())
    etag = before.headers["ETag"]
    stale = 'W/"kb-2-v0-000000"'

    response = client.put(
        "/kbs/2/ontology",
        headers={**_auth(), "If-Match": stale},
        json=IMPORTED_ONTOLOGY,
    )

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "kb_version_stale"
    assert error["details"] == {"expected": stale, "actual": etag}
    assert client.get("/kbs/2/ontology/versions", headers=_auth()).json()["items"] == []
    _, _, config = _kb_row(kb_store_db, "2")
    assert "obie_ontology" not in config
    assert "grove_ontology_versions" not in config

    ok = client.put(
        "/kbs/2/ontology",
        headers={**_auth(), "If-Match": etag},
        json=IMPORTED_ONTOLOGY,
    )
    assert ok.status_code == 201
    assert ok.json()["source"] == "imported"
    after = client.get("/kbs/2", headers=_auth()).json()
    assert after["version"] > before.json()["version"]
    assert after["etag"] == ok.headers["ETag"]


def test_put_ontology_rejects_invalid_documents_with_details_field(
    file_env, kb_store_db
):
    _insert_kb_row(kb_store_db, "2")
    client, _, _, _ = file_env()
    before = client.get("/kbs/2", headers=_auth()).json()
    assert before["state"] == "ready"

    missing = client.put("/kbs/2/ontology", headers=_auth(), json={"name": "x"})
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "invalid_request"
    assert missing.json()["error"]["details"]["field"] == "base_uri"

    bad_class = client.put(
        "/kbs/2/ontology",
        headers=_auth(),
        json={**IMPORTED_ONTOLOGY, "classes": [{"label": "no name"}]},
    )
    assert bad_class.status_code == 400
    assert bad_class.json()["error"]["code"] == "invalid_request"
    assert bad_class.json()["error"]["details"]["field"] == "classes[0].name"

    not_object = client.put("/kbs/2/ontology", headers=_auth(), json=["x"])
    assert not_object.status_code == 400
    assert not_object.json()["error"]["code"] == "invalid_request"

    assert client.get("/kbs/2/ontology/versions", headers=_auth()).json()["items"] == []
    after = client.get("/kbs/2", headers=_auth()).json()
    assert after["version"] == before["version"]
    assert after["etag"] == before["etag"]


def test_put_ontology_requires_admin_and_checks_scope_before_role(
    file_env, kb_store_db
):
    _insert_kb_row(kb_store_db, "2")
    _insert_kb_row(kb_store_db, "5")
    client, _, _, _ = file_env(kb_scope=())
    reader = client.post(
        "/auth/tokens",
        headers=_auth(),
        json={"name": "只读", "role": "reader", "kb_ids": ["2"]},
    ).json()["token"]
    writer = client.post(
        "/auth/tokens",
        headers=_auth(),
        json={"name": "可写", "role": "writer", "kb_ids": ["2"]},
    ).json()["token"]

    for token in (reader, writer):
        forbidden = client.put(
            "/kbs/2/ontology", headers=_auth(token), json=IMPORTED_ONTOLOGY
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["error"]["code"] == "forbidden"
        out_of_scope = client.put(
            "/kbs/5/ontology", headers=_auth(token), json=IMPORTED_ONTOLOGY
        )
        assert out_of_scope.status_code == 404
        assert out_of_scope.json()["error"]["code"] == "not_found"

    missing = client.put("/kbs/999/ontology", headers=_auth(), json=IMPORTED_ONTOLOGY)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    assert client.get("/kbs/2/ontology/versions", headers=_auth()).json()["items"] == []


def test_put_ontology_state_gates_answer_503_and_404(file_env, kb_store_db):
    _insert_kb_row(kb_store_db, "10", {"grove_provisioning": True})
    _insert_kb_row(kb_store_db, "11", {"grove_rebuilding": True})
    _insert_kb_row(kb_store_db, "12", {"grove_deleting": True})
    client, _, _, _ = file_env()

    provisioning = client.put(
        "/kbs/10/ontology", headers=_auth(), json=IMPORTED_ONTOLOGY
    )
    assert provisioning.status_code == 503
    assert provisioning.json()["error"]["code"] == "kb_not_ready"
    assert provisioning.headers["Retry-After"] == "2"

    rebuilding = client.put("/kbs/11/ontology", headers=_auth(), json=IMPORTED_ONTOLOGY)
    assert rebuilding.status_code == 503
    assert rebuilding.json()["error"]["code"] == "kb_rebuilding"
    assert rebuilding.headers["Retry-After"] == "60"

    deleting = client.put("/kbs/12/ontology", headers=_auth(), json=IMPORTED_ONTOLOGY)
    assert deleting.status_code == 404
    assert deleting.json()["error"]["code"] == "not_found"
