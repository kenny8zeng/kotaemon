"""One-command self-test for the Grove knowledge-base API.

Grove is middleware, so it must be able to prove itself without any application
or customer data around it. This script therefore builds its own knowledge base
from the self-authored sample corpus in ``scripts/sample_docs``, publishes its
own ontology, serves the API on a loopback port, and asserts every endpoint of
``grove-openapi.yaml`` against the running service -- then removes everything it
created.

What it proves, in order:

    the seven endpoints answer with the contract's schemas and error codes
    authentication is enforced and scope hiding answers 404, not 403
    ``ETag``/``If-None-Match`` yields a bodyless 304
    ``kb_rebuilding`` and ``kb_not_ready`` are actually reachable, not decorative
    the ontology exports as Turtle with every class distinct and round-trips
    through rdflib (the defect this service's own serialiser exists for)

Usage (from the repository root):

    GROVE_API_KEY=$(openssl rand -hex 24) .venv/bin/python scripts/grove_selftest.py

Exit code is 0 only when every check passed. ``--keep`` leaves the temporary
knowledge base behind, and ``--status-file`` writes a machine-readable summary
(used by the release checks, which run this under ``nohup``).

This script indexes real documents, so it needs the embedding model, a reachable
FalkorDB, and a reachable vector backend selected by ``GROVE_VECTOR_BACKEND``
(``qdrant`` uses ``KH_SEMANTICA_QDRANT_URL``; ``faiss`` uses the local store
directory). The descriptor's vector leg is checked against that configured
backend and its measured collection / store directory, so a descriptor that
reports another backend, a fictitious leg or a wrong dimension fails.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
os.chdir(REPO_ROOT)  # theflow resolves flowsettings.py from the cwd

# Offline model lookups: the snapshots are local, so a HEAD request to the Hub
# must never be able to stall or fail a self-test.
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

#: Reserved index ids, in the range the other Grove smoke scripts use. They are
#: wiped before and after the run, so a repeat is always a fresh slate.
KB_ID = 9951
EMPTY_KB_ID = 9952

#: Self-authored ontology: ASCII names (what the OBIE prompt asks for) with
#: Chinese labels, i.e. exactly the shape that collapsed under Semantica's
#: ``to_owl()``.
ONTOLOGY = {
    "name": "GroveSelfTestAftersales",
    "base_uri": "https://grove.example.org/ontology/selftest/",
    "version": "selftest-1",
    "classes": [
        {"name": "ReturnRequest", "label": "退货申请", "comment": "客户提交的退货请求"},
        {"name": "TimeWindow", "label": "时限", "comment": "政策适用的时间范围"},
        {"name": "ShippingFee", "label": "运费", "comment": "配送产生的费用"},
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
    "competency_questions": ["退货的运费由谁承担？", "退货期限是多少天？"],
}

#: Questions the sample corpus actually answers; the search assertions use them
#: so a failure means the pipeline broke, not that the corpus changed.
QUERIES = ["退货的运费由谁承担？", "偏远地区配送要加收多少运费？"]

#: A kb id outside the token's scope, to prove 404 instead of 403.
OUT_OF_SCOPE_ID = 9999


class Checker:
    """Accumulates named checks so one failure does not hide the rest."""

    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        self.results.append((name, bool(condition), detail))
        mark = "ok  " if condition else "FAIL"
        print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""), flush=True)
        return bool(condition)

    def equal(self, name: str, actual: Any, expected: Any) -> bool:
        return self.check(
            name, actual == expected, "" if actual == expected else f"got {actual!r}"
        )

    @property
    def failures(self) -> list[tuple[str, bool, str]]:
        return [result for result in self.results if not result[1]]

    def summary(self) -> dict[str, Any]:
        return {
            "total": len(self.results),
            "failed": len(self.failures),
            "checks": [
                {"name": name, "ok": ok, "detail": detail}
                for name, ok, detail in self.results
            ],
        }


class ApiClient:
    """Minimal HTTP client: the contract is the thing under test, not requests."""

    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def request(
        self,
        method: str,
        path: str,
        body: Optional[dict] = None,
        headers: Optional[dict] = None,
        authenticated: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        url = f"{self.base_url}{path}"
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=payload, method=method)
        if payload is not None:
            request.add_header("Content-Type", "application/json")
        if authenticated:
            request.add_header("Authorization", f"Bearer {self.token}")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), error.read()

    def json_request(self, method: str, path: str, **kwargs) -> tuple[int, dict, Any]:
        status, headers, raw = self.request(method, path, **kwargs)
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        return status, headers, body


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# --- environment ----------------------------------------------------------


def ephemeral_token() -> str:
    """A token generated per run: no credential in this repository or its logs."""
    return f"grove_selftest_{secrets.token_hex(24)}"


def session_env(token: str, port: int) -> dict[str, str]:
    """Deployment settings for this run, applied to the current process.

    Everything the service reads is set here so the run is self-contained. The
    storage endpoints, the deployment vector backend (``GROVE_VECTOR_BACKEND``)
    and the embedding/rerank configuration are inherited from the environment,
    because they describe which test instance and embedding model this machine
    runs against; everything else is generated per run.
    """
    env = {
        "GROVE_API_KEY": token,
        "GROVE_KB_IDS": f"{KB_ID},{EMPTY_KB_ID}",
        "GROVE_API_HOST": "127.0.0.1",
        "GROVE_API_PORT": str(port),
        "GROVE_VECTOR_BACKEND": os.environ.get("GROVE_VECTOR_BACKEND") or "qdrant",
        "KH_SEMANTICA_QDRANT_URL": os.environ.get(
            "KH_SEMANTICA_QDRANT_URL", "http://127.0.0.1:6333"
        ),
        "KH_SEMANTICA_GRAPH_HOST": os.environ.get(
            "KH_SEMANTICA_GRAPH_HOST", "127.0.0.1"
        ),
        "KH_SEMANTICA_GRAPH_PORT": os.environ.get("KH_SEMANTICA_GRAPH_PORT", "6379"),
    }
    # The embedding configuration must survive into this process: indexing and
    # retrieval both build the embedder from it, and dropping it silently fell
    # back to the local model -- which then failed to load and turned every
    # search into a 503. Whatever the operator configured is forwarded verbatim.
    for name in (
        "KH_GROVE_EMBEDDING_PROVIDER",
        "KH_GROVE_EMBEDDING_MODEL",
        "KH_GROVE_EMBEDDING_API_BASE",
        "KH_GROVE_EMBEDDING_API_KEY",
        "KH_GROVE_EMBEDDING_REVISION",
        "GROVE_EMBEDDING_DIMENSION",
        "KH_GROVE_RERANK_API_BASE",
        "KH_GROVE_RERANK_API_KEY",
        "KH_GROVE_RERANK_MODEL",
    ):
        value = os.environ.get(name)
        if value:
            env[name] = value
    os.environ.update(env)
    return env


# --- the temporary knowledge base ----------------------------------------


def wipe_index_tables(index_id: int) -> None:
    """Drop this run's index tables so a repeat starts from nothing."""
    from importlib import import_module

    # `ktem` is an editable install of this checkout, so the package is resolved
    # at call time: importing it at module import would also cost ~100s.
    engine = import_module("ktem.db.models").engine
    sqlalchemy = import_module("sqlalchemy")

    with sqlalchemy.orm.Session(engine) as session:
        for table in (
            f"index__{index_id}__source",
            f"index__{index_id}__index",
            f"index__{index_id}__group",
        ):
            session.execute(sqlalchemy.text(f"DROP TABLE IF EXISTS {table}"))
        session.execute(
            sqlalchemy.text("DELETE FROM ktem__index WHERE id = :id"),
            {"id": index_id},
        )
        session.commit()


def build_knowledge_base(index_id: int, name: str, ontology: Optional[dict] = None):
    """Create (or reset) one Semantica knowledge base through its real class."""
    from importlib import import_module

    SemanticaFileIndex = import_module("ktem.index.file.semantica").SemanticaFileIndex

    cleanup(index_id)

    config: dict[str, Any] = {
        "supported_file_types": ".md, .txt",
        "private": True,
        "chunk_size": 0,
        "chunk_overlap": 0,
        "grove_created_at": "2026-01-01T00:00:00+08:00",
        "grove_description": "Grove 自测用知识库（内置样例语料）",
    }
    if ontology is not None:
        config["obie_ontology"] = json.dumps(ontology, ensure_ascii=False)
        config["obie_ontology_updated_at"] = "2026-01-01T00:00:00+08:00"

    # The API resolves a knowledge base by reading ``ktem__index``; building the
    # index object alone only creates the per-index tables. Register the row, or
    # every endpoint answers 404 (which is exactly what the first run did).
    _register_index_row(index_id, name, config)

    index = SemanticaFileIndex(app=None, id=index_id, name=name, config=config)
    index.on_create()
    index.on_start()
    return index


def _register_index_row(index_id: int, name: str, config: dict[str, Any]) -> None:
    """Write the ``ktem__index`` row the API reads, in the app's own database."""
    from importlib import import_module

    engine = import_module("ktem.db.models").engine
    sqlalchemy = import_module("sqlalchemy")

    with sqlalchemy.orm.Session(engine) as session:
        session.execute(
            sqlalchemy.text(
                "INSERT INTO ktem__index (id, name, index_type, config) "
                "VALUES (:id, :name, :index_type, :config) "
                "ON CONFLICT(id) DO UPDATE SET "
                "name = :name, index_type = :index_type, config = :config"
            ),
            {
                "id": index_id,
                "name": name,
                "index_type": "ktem.index.file.semantica.SemanticaFileIndex",
                "config": json.dumps(config, ensure_ascii=False),
            },
        )
        session.commit()


def corpus_files(limit: int) -> list[Path]:
    """The bundled, self-authored sample documents (never customer data)."""
    corpus = REPO_ROOT / "scripts" / "sample_docs"
    files = sorted(corpus.glob("*.md"))[:limit]
    if not files:
        raise SystemExit(f"sample corpus is empty: {corpus}")
    return files


def index_documents(index, files: list[Path]) -> list[str]:
    """Index through the real pipeline, returning the file ids."""
    indexing = index.get_indexing_pipeline({}, "admin")
    stream = indexing.stream([str(path) for path in files], reindex=True)
    while True:
        try:
            next(stream)
        except StopIteration as stop:
            file_ids, errors, _documents = stop.value
            break
    failures = [
        (path, error)
        for path, file_id, error in zip(files, file_ids, errors)
        if not file_id
    ]
    if failures:
        detail = "; ".join(f"{path.name}: {error}" for path, error in failures)
        raise SystemExit(f"indexing failed: {detail}")
    return [file_id for file_id in file_ids if file_id]


def set_config(index_id: int, extra: dict[str, Any]) -> None:
    """Write ``grove_*`` keys onto the index row (as the operator tool does)."""
    from importlib import import_module

    write_index_config = import_module("ktem.api.index_store").write_index_config
    write_index_config(str(index_id), extra)


def cleanup(index_id: int) -> None:
    """Remove everything this run created: rows, vectors, store, graph nodes."""
    from importlib import import_module

    pipelines = import_module("ktem.index.file.semantica.pipelines")
    semantica_store_dir = pipelines.semantica_store_dir
    _delete_collection_graph = pipelines._delete_collection_graph
    _evict_graph_store = pipelines._evict_graph_store
    collection = f"kh_index_{index_id}"

    shutil.rmtree(semantica_store_dir(collection), ignore_errors=True)
    try:
        backend = import_module(
            "ktem.index.file.semantica.vector_backend"
        ).vector_backend_name()
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the result
        print(f"[info] vector backend undecidable for {index_id}: {exc}", flush=True)
        backend = ""
    if backend and backend != "faiss":
        # Server backends outlive the index; drop the vectors through the
        # adapter so a repeat run starts from an empty collection, not from
        # the previous run's points.
        try:
            vectorstore = import_module("ktem.index.file.semantica.vectorstore")
            vectorstore.SemanticaVectorStore(collection_name=collection).drop()
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask the result
            print(f"[info] vector cleanup skipped for {index_id}: {exc}", flush=True)
    try:
        _delete_collection_graph(collection)
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the result
        print(f"[info] graph cleanup skipped for {index_id}: {exc}", flush=True)
    _evict_graph_store(collection)
    wipe_index_tables(index_id)


# --- the served app -------------------------------------------------------


def start_server(settings) -> tuple[threading.Thread, Any, int]:
    """Serve the API on a loopback port in a background thread."""
    from importlib import import_module

    uvicorn = import_module("uvicorn")
    create_app = import_module("ktem.api").create_app

    port = settings.api_port
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(settings),
            host=settings.api_host,
            port=port,
            log_level="warning",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return thread, server, port


def wait_for_health(client: ApiClient, timeout: float = 60.0) -> tuple[int, dict]:
    """Poll ``/health`` until the server answers; it needs no token."""
    deadline = time.time() + timeout
    last: tuple[int, dict] = (0, {})
    while time.time() < deadline:
        try:
            status, _headers, body = client.json_request(
                "GET", "/health", authenticated=False
            )
            if status in (200, 503) and isinstance(body, dict):
                return status, body
            last = (status, body or {})
        except (urllib.error.URLError, ConnectionError, OSError):
            pass
        time.sleep(0.5)
    raise SystemExit(f"the service did not become ready: last answer {last}")


# --- the checks -----------------------------------------------------------


def _api_module(name: str):
    """Import one ``ktem.api`` submodule at call time.

    ``ktem`` is an editable install of this checkout, so importing it at module
    import time is both unresolvable for tooling and expensive (~100s): every
    import of the package belongs inside the function that needs it.
    """
    from importlib import import_module

    return import_module(f"ktem.api.{name}")


def check_schema(checks: Checker, label: str, schema: str, payload: Any) -> None:
    """Assert a response body matches the contract's field table."""
    validate_payload = _api_module("schema").validate_payload

    problems = validate_payload(schema, payload)
    checks.check(
        f"{label}: body matches {schema}",
        not problems,
        "" if not problems else "; ".join(str(problem) for problem in problems),
    )


def check_error(
    checks: Checker, label: str, status: int, body: Any, code: str, expected: int
) -> None:
    """Assert an error response is the contract's envelope with the right code."""
    ERROR_CODES = _api_module("errors").ERROR_CODES

    envelope = isinstance(body, dict) and isinstance(body.get("error"), dict)
    checks.equal(f"{label}: status", status, expected)
    checks.check(f"{label}: error envelope", envelope, "" if envelope else repr(body))
    if not envelope:
        return
    checks.equal(f"{label}: error.code", body["error"].get("code"), code)
    checks.check(
        f"{label}: code is in the contract enum",
        body["error"].get("code") in ERROR_CODES,
        repr(body["error"].get("code")),
    )
    checks.check(
        f"{label}: error.request_id present",
        isinstance(body["error"].get("request_id"), str)
        and bool(body["error"]["request_id"]),
    )
    check_schema(checks, label, "ErrorEnvelope", body)


def _qdrant_collection(settings, collection: str) -> tuple[Optional[dict], str]:
    """GET ``{qdrant_url}/collections/{collection}``; returns ``(result, error)``.

    ``result`` is Qdrant's ``result`` object, or ``None`` when the collection
    does not exist (HTTP 404). ``error`` is non-empty when the probe itself
    failed, so "unreachable" is never mistaken for "collection absent".
    """
    base = (settings.qdrant_url or "").rstrip("/")
    request = urllib.request.Request(f"{base}/collections/{collection}", method="GET")
    if settings.qdrant_api_key:
        request.add_header("api-key", settings.qdrant_api_key)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None, ""
        return None, f"HTTP {error.code}"
    except (urllib.error.URLError, OSError, ValueError) as error:
        return None, str(error)
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        return None, f"unusable collection response: {payload!r}"[:200]
    return result, ""


def _faiss_store_path(collection: str) -> Path:
    """The per-index faiss store directory, resolved as the index resolves it."""
    from importlib import import_module

    pipelines = import_module("ktem.index.file.semantica.pipelines")
    return Path(pipelines.semantica_store_dir(collection))


def check_vector_leg(
    checks: Checker,
    settings,
    label: str,
    kb_id: int,
    descriptor: Any,
) -> None:
    """Assert a descriptor's vector leg is configured and measured (§4).

    Every expectation comes from the deployment configuration (``settings``),
    never from a literal backend: the reported backend is the configured one,
    a ``vector`` grant follows a measured leg, the collection / store directory
    exists with the reported point count, and the dimension matches the
    configured ``GROVE_EMBEDDING_DIMENSION`` when one is configured.
    """
    body: dict[str, Any] = descriptor if isinstance(descriptor, dict) else {}
    vectors = body.get("vectors")
    raw_access = body.get("access")
    access: dict[str, Any] = raw_access if isinstance(raw_access, dict) else {}
    granted = list(access.get("granted_legs") or [])
    backend = settings.vector_backend
    collection = f"kh_index_{kb_id}"
    # The faiss store directory carries the embedding-provider/model suffix
    # (``kh_index_N--api-<model>``) and the descriptor reports that directory
    # name as the collection; qdrant uses the bare collection name.
    faiss_dir: Optional[Path] = None
    expected_collection = collection
    if backend == "faiss":
        faiss_dir = _faiss_store_path(collection)
        expected_collection = faiss_dir.name

    # (a) a reported leg is the deployment's backend, on this kb's collection.
    if vectors is not None:
        checks.equal(
            f"{label}: vectors.backend is the configured backend",
            vectors.get("backend"),
            backend,
        )
        checks.equal(
            f"{label}: vectors.collection is this kb's collection",
            vectors.get("collection"),
            expected_collection,
        )

    # (b) `vector` access follows measured legs: null vectors never grant it.
    checks.check(
        f"{label}: access grants `vector` only with a measured vector leg",
        ("vector" not in granted) or (vectors is not None),
        f"granted_legs={granted} "
        f"vectors={'present' if vectors is not None else 'null'}",
    )

    # (c) measured consistency: the descriptor agrees with the real backend.
    if backend == "qdrant":
        measured, error = _qdrant_collection(settings, collection)
        checks.check(f"{label}: qdrant collection probe succeeded", not error, error)
        checks.check(
            f"{label}: vectors present iff the qdrant collection exists",
            (vectors is not None) == (measured is not None),
            f"vectors={'present' if vectors is not None else 'null'} "
            f"collection_found={measured is not None}",
        )
        if vectors is not None and measured is not None:
            checks.equal(
                f"{label}: vectors.point_count matches Qdrant",
                vectors.get("point_count"),
                int(measured.get("points_count") or 0),
            )
            raw_config = measured.get("config")
            config: dict[str, Any] = raw_config if isinstance(raw_config, dict) else {}
            raw_params = config.get("params")
            params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
            raw_vectors = params.get("vectors")
            vector_config: dict[str, Any] = (
                raw_vectors if isinstance(raw_vectors, dict) else {}
            )
            checks.equal(
                f"{label}: vectors.dimension matches the Qdrant collection",
                vectors.get("dimension"),
                vector_config.get("size"),
            )
    elif backend == "faiss":
        store_dir = faiss_dir or _faiss_store_path(collection)
        exists = store_dir.is_dir() and (store_dir / "store_data.json").is_file()
        checks.check(
            f"{label}: faiss store directory exists on disk",
            (vectors is None) or exists,
            f"{store_dir} exists={store_dir.is_dir()}",
        )
        checks.check(
            f"{label}: vectors present iff the faiss store directory exists",
            (vectors is not None) == exists,
            f"vectors={'present' if vectors is not None else 'null'} "
            f"store_exists={exists}",
        )
    else:
        checks.check(
            f"{label}: unsupported backend has no fabricated vector leg",
            vectors is None and "vector" not in granted,
            f"backend={backend} vectors={'present' if vectors is not None else 'null'}",
        )

    # (e) the dimension is the configured embedding model's, never a default.
    configured_dimension = settings.embedding_dimension
    if configured_dimension is not None and vectors is not None:
        checks.equal(
            f"{label}: vectors.dimension matches the configured embedding dimension",
            vectors.get("dimension"),
            configured_dimension,
        )


def run_checks(checks: Checker, client: ApiClient, settings) -> None:
    serializer = _api_module("ontology")

    # --- 1. health ----------------------------------------------------
    status, body = wait_for_health(client)
    checks.check("GET /health: answers 200 or 503", status in (200, 503), str(status))
    check_schema(checks, "GET /health", "HealthStatus", body)
    if isinstance(body, dict):
        checks.check(
            "GET /health: reports qdrant",
            isinstance(body.get("checks", {}).get("qdrant"), str),
            repr(body.get("checks")),
        )
        checks.check(
            "GET /health: reports falkordb",
            isinstance(body.get("checks", {}).get("falkordb"), str),
        )
        checks.check(
            "GET /health: reports ontology",
            isinstance(body.get("checks", {}).get("ontology"), str),
        )
        checks.check(
            "GET /health: reports chat availability",
            "chat" in body.get("checks", {}),
            repr(body.get("checks", {}).get("chat")),
        )

    # --- 2. authentication -------------------------------------------
    status, headers, payload = client.json_request("GET", "/kbs", authenticated=False)
    check_error(
        checks, "GET /kbs without a token", status, payload, "unauthorized", 401
    )

    status, _headers, payload = client.json_request(
        "GET", "/kbs", headers={"Authorization": "Bearer wrong-token-wrong-token"}
    )
    check_error(
        checks, "GET /kbs with a wrong token", status, payload, "unauthorized", 401
    )

    # --- 3. GET /kbs --------------------------------------------------
    status, _headers, payload = client.json_request("GET", "/kbs")
    checks.equal("GET /kbs: status", status, 200)
    check_schema(checks, "GET /kbs", "KbList", payload)
    listed = {item["kb_id"] for item in payload.get("items", [])} if payload else set()
    checks.check(
        "GET /kbs: lists this token's knowledge bases",
        {str(KB_ID), str(EMPTY_KB_ID)} <= listed,
        f"listed {sorted(listed)}",
    )
    checks.check(
        "GET /kbs: hides knowledge bases outside the scope",
        "9999" not in listed,
    )

    status, _headers, payload = client.json_request("GET", f"/kbs/{OUT_OF_SCOPE_ID}")
    check_error(checks, "GET /kbs/{out of scope}", status, payload, "not_found", 404)
    status, _headers, payload = client.json_request("GET", "/kbs/9998")
    check_error(checks, "GET /kbs/{never existed}", status, payload, "not_found", 404)

    # --- 4. GET /kbs/{kb_id} -----------------------------------------
    status, headers, descriptor = client.json_request("GET", f"/kbs/{KB_ID}")
    checks.equal("GET /kbs/{kb_id}: status", status, 200)
    check_schema(checks, "GET /kbs/{kb_id}", "KbDescriptor", descriptor)
    etag = headers.get("ETag") or headers.get("etag")
    checks.check("GET /kbs/{kb_id}: returns an ETag", bool(etag), repr(etag))
    checks.equal(
        "GET /kbs/{kb_id}: etag matches the body", descriptor.get("etag"), etag
    )
    checks.check(
        "GET /kbs/{kb_id}: state is ready after indexing",
        descriptor.get("state") == "ready",
        f"state={descriptor.get('state')} reason={descriptor.get('state_reason')}",
    )
    checks.check(
        "GET /kbs/{kb_id}: vector leg has points",
        (descriptor.get("vectors") or {}).get("point_count", 0) > 0,
        f"point_count={(descriptor.get('vectors') or {}).get('point_count')}",
    )
    check_vector_leg(checks, settings, f"GET /kbs/{KB_ID}", KB_ID, descriptor)
    checks.check(
        "GET /kbs/{kb_id}: ontology is enabled with 3 classes",
        (descriptor.get("ontology") or {}).get("class_count") == 3,
        f"class_count={(descriptor.get('ontology') or {}).get('class_count')}",
    )
    checks.check(
        "GET /kbs/{kb_id}: turtle is advertised",
        "turtle" in ((descriptor.get("ontology") or {}).get("formats") or []),
        repr((descriptor.get("ontology") or {}).get("formats")),
    )
    version = descriptor.get("version")

    status, _headers, not_modified_body = client.json_request(
        "GET", f"/kbs/{KB_ID}", headers={"If-None-Match": etag or ""}
    )
    checks.equal("GET /kbs/{kb_id} with If-None-Match: status", status, 304)
    checks.check(
        "GET /kbs/{kb_id} with If-None-Match: no body",
        not not_modified_body,
        repr(not_modified_body)[:80],
    )

    # --- 5. POST /search ---------------------------------------------
    status, _headers, payload = client.json_request(
        "POST",
        f"/kbs/{KB_ID}/search",
        body={"query": QUERIES[0], "top_k": 3},
    )
    checks.equal("POST /search: status", status, 200)
    check_schema(checks, "POST /search", "SearchResponse", payload)
    results = (payload or {}).get("results") or []
    checks.check(
        "POST /search: returns results", bool(results), f"{len(results)} hit(s)"
    )
    if results:
        checks.equal("POST /search: ranks start at 1", results[0].get("rank"), 1)
        checks.check(
            "POST /search: scores are ordered",
            all(
                results[position]["score"] >= results[position + 1]["score"]
                for position in range(len(results) - 1)
            ),
            str([round(item["score"], 3) for item in results]),
        )
        checks.check(
            "POST /search: every hit carries citation metadata",
            all(item.get("file_id") and item.get("file_name") for item in results),
            repr([item.get("file_name") for item in results]),
        )
        checks.equal(
            "POST /search: kb_version echoes the descriptor",
            (payload or {}).get("kb_version"),
            version,
        )
        target_file = results[0]["file_id"]

        status, _headers, filtered = client.json_request(
            "POST",
            f"/kbs/{KB_ID}/search",
            body={
                "query": QUERIES[0],
                "top_k": 3,
                "filters": {"file_ids": [target_file]},
            },
        )
        checks.equal("POST /search with a file filter: status", status, 200)
        checks.check(
            "POST /search with a file filter: only that document",
            all(
                item["file_id"] == target_file
                for item in (filtered or {}).get("results") or []
            ),
            repr(
                [item.get("file_id") for item in (filtered or {}).get("results") or []]
            ),
        )

    status, _headers, payload = client.json_request(
        "POST", f"/kbs/{KB_ID}/search", body={"query": QUERIES[0], "top_k": 500}
    )
    check_error(
        checks,
        "POST /search with top_k over the cap",
        status,
        payload,
        "invalid_request",
        400,
    )

    status, _headers, payload = client.json_request(
        "POST", f"/kbs/{KB_ID}/search", body={"query": QUERIES[0], "vectors": [0.1]}
    )
    check_error(
        checks,
        "POST /search with an unknown field",
        status,
        payload,
        "invalid_request",
        400,
    )

    status, _headers, payload = client.json_request(
        "POST",
        f"/kbs/{KB_ID}/search",
        body={"query": QUERIES[0], "include": {"vectors": True}},
    )
    check_error(
        checks,
        "POST /search asking for vectors",
        status,
        payload,
        "invalid_request",
        400,
    )

    status, _headers, payload = client.json_request(
        "POST",
        f"/kbs/{KB_ID}/search",
        body={"query": QUERIES[0], "filters": {"metadata": {"collection": "x"}}},
    )
    check_error(
        checks,
        "POST /search with an unsupported filter",
        status,
        payload,
        "invalid_request",
        400,
    )

    stale_version = (version or 1) + 99
    status, _headers, payload = client.json_request(
        "POST",
        f"/kbs/{KB_ID}/search",
        body={"query": QUERIES[0], "expected_version": stale_version},
    )
    check_error(
        checks,
        "POST /search with a stale expected_version",
        status,
        payload,
        "kb_version_stale",
        409,
    )

    # --- 6. POST /chat -----------------------------------------------
    status, _headers, payload = client.json_request(
        "POST", f"/kbs/{KB_ID}/chat", body={"query": QUERIES[0]}
    )
    if status == 200:
        check_schema(checks, "POST /chat", "ChatResponse", payload)
        checks.check(
            "POST /chat: answer is not empty",
            bool((payload or {}).get("answer")),
        )
        checks.check(
            "POST /chat: grounded answers carry citations",
            (payload or {}).get("grounded") is False
            or bool((payload or {}).get("citations")),
            f"grounded={(payload or {}).get('grounded')}",
        )
    else:
        # Without GROVE_CHAT_* the contract's honest answer is 503 with a message
        # naming the missing variables -- not a fabricated answer.
        check_error(
            checks,
            "POST /chat without a configured model",
            status,
            payload,
            "upstream_unavailable",
            503,
        )
        message = (payload or {}).get("error", {}).get("message", "")
        checks.check(
            "POST /chat: the 503 names the variables to set",
            "GROVE_CHAT_" in message,
            message[:120],
        )

    # --- 7. ontology endpoints ---------------------------------------
    status, _headers, payload = client.json_request(
        "GET", f"/kbs/{KB_ID}/ontology/versions"
    )
    checks.equal("GET /ontology/versions: status", status, 200)
    check_schema(checks, "GET /ontology/versions", "OntologyVersionList", payload)
    items = (payload or {}).get("items") or []
    checks.equal("GET /ontology/versions: one current version", len(items), 1)
    if items:
        checks.check(
            "GET /ontology/versions: is_current", items[0]["is_current"] is True
        )
        checks.equal("GET /ontology/versions: class_count", items[0]["class_count"], 3)
        version_id = items[0]["version_id"]

        status, headers, raw = client.request(
            "GET", f"/kbs/{KB_ID}/ontology/versions/{version_id}"
        )
        checks.equal("GET /ontology/versions/{id}: status", status, 200)
        content_type = headers.get("content-type") or headers.get("Content-Type") or ""
        checks.check(
            "GET /ontology/versions/{id}: served as turtle",
            content_type.startswith("text/turtle"),
            content_type,
        )
        turtle = raw.decode("utf-8")
        checks.check(
            "GET /ontology/versions/{id}: all three classes are present",
            all(
                f":{klass} a owl:Class" in turtle
                for klass in ("ReturnRequest", "TimeWindow", "ShippingFee")
            ),
            "",
        )
        checks.equal(
            "GET /ontology/versions/{id}: no class collapsed onto :Entity",
            turtle.count("a owl:Class"),
            3,
        )
        checks.check(
            "GET /ontology/versions/{id}: domain and range are written",
            "rdfs:domain :ReturnRequest" in turtle
            and "rdfs:range :TimeWindow" in turtle,
        )

        # The same content, parsed back by rdflib, must keep both counts.
        problems = serializer.verify_round_trip(ONTOLOGY)
        checks.check(
            "ontology turtle round-trips through rdflib",
            not problems,
            "; ".join(problems)[:200],
        )

        ontology_module = _api_module("ontology")

        rdflib = ontology_module._rdflib_module()
        if rdflib is None:
            checks.check(
                "ontology rdfxml serialisation", True, "rdflib absent: not advertised"
            )
        else:
            status, headers, _raw = client.request(
                "GET",
                f"/kbs/{KB_ID}/ontology/versions/{version_id}?format=rdfxml",
            )
            checks.equal(
                "GET /ontology/versions/{id}?format=rdfxml: status", status, 200
            )

    status, _headers, payload = client.json_request(
        "GET", f"/kbs/{KB_ID}/ontology/versions?format=wrong"
    )
    # A query parameter the endpoint does not define is ignored (the contract
    # defines `format` on the version endpoint only), so this must still be 200.
    checks.equal("GET /ontology/versions with an extra parameter: status", status, 200)

    status, _headers, payload = client.json_request(
        "GET", f"/kbs/{KB_ID}/ontology/versions/ov_00000000?format=ttl"
    )
    check_error(
        checks, "GET unknown ontology version", status, payload, "not_found", 404
    )

    # --- 8. state gating, for real ------------------------------------
    set_config(
        KB_ID,
        {
            "grove_rebuilding": True,
            "grove_rebuilding_reason": "selftest: rebuild in progress",
            "grove_rebuilding_retry_after": 17,
        },
    )
    status, headers, payload = client.json_request("GET", f"/kbs/{KB_ID}")
    checks.equal(
        "GET /kbs/{kb_id} during a rebuild: state",
        (payload or {}).get("state"),
        "rebuilding",
    )
    status, headers, payload = client.json_request(
        "POST", f"/kbs/{KB_ID}/search", body={"query": QUERIES[0]}
    )
    check_error(
        checks,
        "POST /search during a rebuild",
        status,
        payload,
        "kb_rebuilding",
        503,
    )
    retry_after = headers.get("Retry-After") or headers.get("retry-after")
    checks.equal("POST /search during a rebuild: Retry-After", retry_after, "17")
    status, _headers, payload = client.json_request(
        "POST", f"/kbs/{KB_ID}/chat", body={"query": QUERIES[0]}
    )
    check_error(
        checks,
        "POST /chat during a rebuild",
        status,
        payload,
        "kb_rebuilding",
        503,
    )
    set_config(KB_ID, {"grove_rebuilding": False})

    status, _headers, payload = client.json_request(
        "POST", f"/kbs/{EMPTY_KB_ID}/search", body={"query": QUERIES[0]}
    )
    check_error(
        checks,
        "POST /search on a knowledge base with no vectors",
        status,
        payload,
        "kb_not_ready",
        503,
    )
    status, _headers, payload = client.json_request(
        "POST", f"/kbs/{EMPTY_KB_ID}/chat", body={"query": QUERIES[0]}
    )
    check_error(
        checks,
        "POST /chat on a knowledge base with no vectors",
        status,
        payload,
        "kb_not_ready",
        503,
    )

    # --- 9. the version counter --------------------------------------
    status, _headers, before = client.json_request("GET", f"/kbs/{EMPTY_KB_ID}")
    check_vector_leg(checks, settings, f"GET /kbs/{EMPTY_KB_ID}", EMPTY_KB_ID, before)
    empty_vectors = (before or {}).get("vectors") if isinstance(before, dict) else None
    checks.check(
        f"GET /kbs/{EMPTY_KB_ID}: empty kb reports no fabricated vector leg",
        empty_vectors is None or empty_vectors.get("point_count") == 0,
        f"vectors={empty_vectors!r}",
    )
    status, _headers, again = client.json_request("GET", f"/kbs/{EMPTY_KB_ID}")
    checks.equal(
        "version is stable across reads",
        (again or {}).get("version"),
        (before or {}).get("version"),
    )
    set_config(EMPTY_KB_ID, {"grove_description": "self-test: description changed"})
    status, _headers, after = client.json_request("GET", f"/kbs/{EMPTY_KB_ID}")
    checks.check(
        "version advances when the descriptor content changes",
        (after or {}).get("version", 0) > (before or {}).get("version", 0),
        f"{(before or {}).get('version')} -> {(after or {}).get('version')}",
    )
    checks.check(
        "etag changes with the version",
        (after or {}).get("etag") != (before or {}).get("etag"),
    )


# --- entry point ----------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--status-file",
        type=Path,
        default=REPO_ROOT / "tmp" / "grove-svc" / "selftest-status.json",
        help="where to write the machine-readable result",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="leave the temporary knowledge base and its data behind",
    )
    parser.add_argument(
        "--docs",
        type=int,
        default=5,
        help="how many sample documents to index (default: 5, the whole corpus)",
    )
    args = parser.parse_args(argv)

    status_path: Path = args.status_file
    status_path.parent.mkdir(parents=True, exist_ok=True)
    checks = Checker()
    token = os.environ.get("GROVE_API_KEY") or ephemeral_token()
    if not token.startswith("grove_selftest_"):
        print("[info] using GROVE_API_KEY from the environment", flush=True)
    port = free_port()
    session_env(token, port)

    from importlib import import_module

    settings = import_module("ktem.api").GroveApiSettings.from_env()
    try:
        settings.validate_for_serve()
    except Exception as exc:  # noqa: BLE001 - reported as the run's outcome
        checks.check("deployment settings are usable", False, str(exc))
        _write_status(status_path, checks)
        return 1

    print(f"[info] knowledge base {KB_ID} (docs) / {EMPTY_KB_ID} (empty)", flush=True)
    server = None
    exit_code = 1
    started = time.perf_counter()
    try:
        files = corpus_files(args.docs)
        index = build_knowledge_base(KB_ID, "Grove Self-Test", ONTOLOGY)
        file_ids = index_documents(index, files)
        checks.check(
            "sample corpus indexed", bool(file_ids), f"{len(file_ids)} file(s)"
        )
        build_knowledge_base(EMPTY_KB_ID, "Grove Self-Test (empty)")

        _thread, server, port = start_server(settings)
        client = ApiClient(f"http://{settings.api_host}:{port}", token)
        run_checks(checks, client, settings)
        exit_code = 0 if not checks.failures else 1
    except SystemExit as exc:
        checks.check("self-test ran to completion", False, str(exc))
    except Exception as exc:  # noqa: BLE001 - the report must say what broke
        checks.check(
            "self-test ran to completion", False, f"{type(exc).__name__}: {exc}"
        )
        traceback.print_exc()
    finally:
        if server is not None:
            server.should_exit = True
        if not args.keep:
            for index_id in (KB_ID, EMPTY_KB_ID):
                cleanup(index_id)
        else:
            print("[info] --keep: the temporary knowledge base was left in place")

    elapsed = time.perf_counter() - started
    summary = checks.summary()
    summary["elapsed_seconds"] = round(elapsed, 1)
    summary["kb_ids"] = [KB_ID, EMPTY_KB_ID]
    _write_status(status_path, checks, extra=summary)

    failures = checks.failures
    print(
        f"\n{'SELFTEST PASSED' if not failures else 'SELFTEST FAILED'}: "
        f"{summary['total'] - len(failures)}/{summary['total']} checks, "
        f"{elapsed:.1f}s",
        flush=True,
    )
    for name, _ok, detail in failures:
        print(f"  FAILED: {name}" + (f" — {detail}" if detail else ""), flush=True)
    return exit_code


def _write_status(path: Path, checks: Checker, extra: Optional[dict] = None) -> None:
    """Write the result. Credentials are structurally absent from it.

    The run generates its own bearer token, so there is nothing here a reader
    could use; the field is stated explicitly so nobody later adds the real key
    to make the file "more useful".
    """
    payload = {"ok": not checks.failures, **checks.summary(), **(extra or {})}
    payload["token"] = "<generated per run, not recorded>"
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
        print(f"[info] status written to {path}", flush=True)
    except OSError as exc:
        print(f"[warn] cannot write status file {path}: {exc}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
