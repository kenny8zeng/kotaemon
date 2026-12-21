"""One-command self-test for the Grove knowledge-base API (v2 contract).

Grove is middleware, so it must be able to prove itself without any application
or customer data around it. This script builds its own knowledge bases *through
the v2 write API* (``POST /kbs`` + ``POST .../files``), serves the API on a
loopback port with the async worker enabled, asserts every endpoint of
``grove-openapi.yaml`` against the running service -- then removes everything it
created through the API, with an internal cleanup fallback for failed runs.

What it proves, in order:

    the seven v1 read endpoints still match the v2 schemas (``schema_version:
    "2"``, ``index_type``, ``doc_count``, the six-state enum)
    ``/auth/whoami`` (bootstrap + managed-token shapes) and ``/auth/tokens``
    (issue, plaintext only once, list, use, revoke -> 401, bootstrap 409)
    role and scope semantics: scoped token outside scope answers 404, in-scope
    role shortage answers 403; a scoped admin cannot manage kb/token endpoints
    KB management: ``POST /kbs`` -> provisioning -> settled, ``PATCH`` with
    ``expected_version`` (409 when stale), duplicate names 409, ``DELETE`` 202
    -> ``deleting`` -> 404
    files: upload -> poll ``GET .../files/{id}`` to ``ready`` with chunks, list,
    synchronous delete, 413 / 415 rejections, state gates
    ontology write: ``PUT .../ontology`` with ``If-Match`` appends a version,
    the history stays readable and a mismatched ``If-Match`` answers 409
    ``ETag``/``If-None-Match`` yields a bodyless 304
    ``kb_rebuilding`` / ``kb_not_ready`` / ``not_found`` gates are real
    the ontology exports as Turtle with every class distinct and round-trips
    through rdflib (the defect this service's own serialiser exists for)

Usage (from the repository root):

    GROVE_API_KEY=$(openssl rand -hex 24) .venv/bin/python scripts/grove_selftest.py

Isolation: the self-test never shares state with a running deployment. It
creates a run-scoped temporary workdir (under the system temp dir, or
``--workdir``), points ``GROVE_INDEX_DB`` and the app's data/docstore/vectorstore
paths at that workdir (never ``ktem_app_data``), and seeds the temporary
``ktem__index`` table with a sentinel row at id 9000 so every kb created by
``POST /kbs`` gets an id >= 9001. With ``GROVE_FILE_STORE=s3`` it also overrides
``GROVE_S3_PREFIX`` to ``selftest/<run-id>/`` -- never the deployment's
``grove/`` -- while inheriting endpoint/bucket/region/keys/path-style from the
environment. At the end the run deletes the KB data, removes the S3 prefix
(asserting zero leftovers), removes the sentinel and deletes the temporary DB.
Shared/external backends are allowed but announced at startup with the
addresses, the isolated kb id range and the S3 prefix in use.

Exit code is 0 only when every check passed. ``--keep`` leaves the temporary
knowledge bases and workdir behind, and ``--status-file`` writes a
machine-readable summary (used by the release checks, which run this under
``nohup``).

This script indexes real documents, so it needs the embedding model, a reachable
FalkorDB, and a reachable vector backend selected by ``GROVE_VECTOR_BACKEND``
(``qdrant`` uses ``KH_SEMANTICA_QDRANT_URL``; ``faiss`` uses the local store
directory), plus the embedding/rerank variables (``KH_GROVE_EMBEDDING_*`` /
``GROVE_EMBEDDING_DIMENSION`` / ``KH_SEMANTICA_RERANKER_BACKEND`` /
``KH_GROVE_RERANK_*``). With ``GROVE_FILE_STORE=s3`` it needs every
``GROVE_S3_*`` variable except the prefix (``GROVE_S3_PREFIX`` is always
replaced by the run-scoped prefix). The descriptor's vector leg is checked
against that configured backend and its measured collection / store directory,
so a descriptor that reports another backend, a fictitious leg or a wrong
dimension fails.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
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

#: Knowledge bases are created through ``POST /kbs`` (ids are assigned by the
#: service), so they are identified by reserved names instead of fixed ids.
DOC_KB_NAME = "Grove Self-Test"
EMPTY_KB_NAME = "Grove Self-Test (empty)"
RESERVED_KB_NAMES = (DOC_KB_NAME, EMPTY_KB_NAME)
RESERVED_NAME_PREFIX = "Grove Self-Test"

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

#: A kb id outside the scoped token's scope, to prove 404 instead of 403.
OUT_OF_SCOPE_ID = "9999"

#: Managed token names created by this run; the cleanup fallback only ever
#: touches rows carrying this prefix.
TOKEN_NAME_PREFIX = "grove-selftest-"

#: Upload ceiling used by this run: large enough for every sample document and
#: small enough that the 413 assertion costs a quarter of a megabyte.
SELFTEST_MAX_UPLOAD_BYTES = 256 * 1024

#: The worker wakes immediately on create/upload/delete; the long timer keeps a
#: deterministic window for the lifecycle gate assertions (provisioning /
#: rebuilding / deleting flags written directly into the KB config).
WORKER_POLL_SECONDS = 30

#: The temporary index database carries a sentinel row at this id, so SQLite
#: assigns every selftest kb an id >= ``MIN_SELFTEST_KB_ID`` (9001). That keeps
#: ``kh_index_{id}`` collections/graphs out of the id range a deployment uses.
SENTINEL_KB_ID = 9000
MIN_SELFTEST_KB_ID = 9001
#: Deliberately outside both the UI-style names and ``RESERVED_NAME_PREFIX``:
#: the pre-clean must never delete the sentinel before the run starts.
SENTINEL_KB_NAME = "__grove_selftest_id_sentinel__"
#: Root of the run-scoped S3 prefix: ``selftest/<run-id>/``, never ``grove/``.
SELFTEST_S3_PREFIX_ROOT = "selftest"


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

    def with_token(self, token: str) -> "ApiClient":
        return ApiClient(self.base_url, token)

    def request(
        self,
        method: str,
        path: str,
        body: Optional[dict] = None,
        headers: Optional[dict] = None,
        authenticated: bool = True,
        raw_body: Optional[bytes] = None,
        content_type: Optional[str] = None,
    ) -> tuple[int, dict[str, str], bytes]:
        url = f"{self.base_url}{path}"
        payload = raw_body
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            content_type = content_type or "application/json"
        request = urllib.request.Request(url, data=payload, method=method)
        if content_type:
            request.add_header("Content-Type", content_type)
        if authenticated:
            request.add_header("Authorization", f"Bearer {self.token}")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=240) as response:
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

    def upload(
        self,
        path: str,
        file_name: str,
        data: bytes,
        content_type: str = "text/markdown",
        headers: Optional[dict] = None,
    ) -> tuple[int, dict, Any]:
        """POST one multipart ``file`` part, as the contract's upload defines."""
        boundary = f"----groveselftest{secrets.token_hex(8)}"
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; '
            f'filename="{file_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
        return self.json_request(
            "POST",
            path,
            raw_body=head + data + tail,
            content_type=f"multipart/form-data; boundary={boundary}",
            headers=headers,
        )


def header(headers: dict[str, str], name: str) -> Optional[str]:
    """Case-insensitive HTTP header lookup on the dict returned by urllib."""
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def selftest_s3_prefix(run_id: str) -> str:
    """The run-scoped S3 prefix; never the deployment's configured prefix."""
    return f"{SELFTEST_S3_PREFIX_ROOT}/{run_id}/"


def is_selftest_kb_id(kb_id: str) -> bool:
    """Whether a kb id is inside the id range isolated by the temp DB sentinel."""
    return str(kb_id).isdigit() and int(kb_id) >= MIN_SELFTEST_KB_ID


def create_run_workdir(base: Optional[Path], run_id: str) -> Path:
    """Create this run's private workdir under ``base`` (system temp default)."""
    parent = Path(base) if base is not None else Path(tempfile.gettempdir())
    parent.mkdir(parents=True, exist_ok=True)
    workdir = (parent / f"grove-selftest-{run_id}").resolve()
    workdir.mkdir(parents=True, exist_ok=False)
    return workdir


def isolate_app_paths(workdir: Path) -> Path:
    """Point the app's data paths at this run's temporary workdir.

    ``flowsettings`` normally fixes ``KH_*`` under the repository's
    ``ktem_app_data``. The self-test must never write there, so the attributes
    are overridden in-process before any ``ktem`` module reads them. ``HF_HOME``
    / ``HF_HUB_CACHE`` are left untouched so the read-only model snapshots in
    ``ktem_app_data`` stay usable.
    """
    from theflow.settings import settings as flowsettings

    workdir = Path(workdir)
    db_path = workdir / "index.sqlite"
    app_data = workdir / "app_data"
    user_data = workdir / "user_data"
    dirs = {
        "app_data": app_data,
        "user_data": user_data,
        "files": workdir / "files",
        "tmp": workdir / "tmp",
        "markdown": workdir / "markdown",
        "chunks": workdir / "chunks",
        "zip_out": workdir / "zip_out",
        "zip_in": workdir / "zip_in",
    }
    for directory in dirs.values():
        directory.mkdir(parents=True, exist_ok=True)
    path_overrides = {
        "KH_APP_DATA_DIR": app_data,
        "KH_USER_DATA_DIR": user_data,
        "KH_DATABASE": f"sqlite:///{db_path}",
        "KH_FILESTORAGE_PATH": str(dirs["files"]),
        "KH_MARKDOWN_OUTPUT_DIR": dirs["markdown"],
        "KH_CHUNKS_OUTPUT_DIR": dirs["chunks"],
        "KH_ZIP_OUTPUT_DIR": dirs["zip_out"],
        "KH_ZIP_INPUT_DIR": dirs["zip_in"],
        "KH_DOCSTORE": {
            **dict(getattr(flowsettings, "KH_DOCSTORE", {})),
            "path": str(user_data / "docstore"),
        },
        "KH_VECTORSTORE": {
            **dict(getattr(flowsettings, "KH_VECTORSTORE", {})),
            "path": str(user_data / "vectorstore"),
        },
    }
    for name, value in path_overrides.items():
        setattr(flowsettings, name, value)
    return db_path


def init_index_database(db_path: Path) -> None:
    """Create the temp index schema and seed the kb-id sentinel row.

    The ``ktem__index`` shape matches ``ktem.index.models.Index``. The sentinel
    at id 9000 makes SQLite assign new ids from 9001 upward, so the run's
    ``kh_index_{id}`` collections and graphs cannot collide with an existing
    deployment's ids.
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS ktem__index ("
            "id INTEGER NOT NULL, "
            "name VARCHAR NOT NULL, "
            "index_type VARCHAR NOT NULL, "
            "config JSON, "
            "PRIMARY KEY (id), "
            "UNIQUE (name))"
        )
        connection.execute(
            "DELETE FROM ktem__index WHERE id = ? OR name = ?",
            (SENTINEL_KB_ID, SENTINEL_KB_NAME),
        )
        connection.execute(
            "INSERT INTO ktem__index (id, name, index_type, config) "
            "VALUES (?, ?, ?, ?)",
            (
                SENTINEL_KB_ID,
                SENTINEL_KB_NAME,
                "ktem.index.file.semantica.SemanticaFileIndex",
                json.dumps(
                    {"grove_description": "id sentinel for the self-test temp DB"},
                    ensure_ascii=False,
                ),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def sentinel_row_present(db_path: Path) -> bool:
    db_path = Path(db_path)
    if not db_path.is_file():
        return False
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT 1 FROM ktem__index WHERE id = ? AND name = ?",
            (SENTINEL_KB_ID, SENTINEL_KB_NAME),
        ).fetchone()
    except sqlite3.Error:
        return False
    finally:
        connection.close()
    return row is not None


def remove_sentinel_row(db_path: Path) -> None:
    """Remove the id sentinel before the temporary database is deleted."""
    db_path = Path(db_path)
    if not db_path.is_file():
        return
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute(
            "DELETE FROM ktem__index WHERE id = ? AND name = ?",
            (SENTINEL_KB_ID, SENTINEL_KB_NAME),
        )
        connection.commit()
    except sqlite3.Error:
        pass
    finally:
        connection.close()


def is_loopback_target(value: str) -> bool:
    """Whether a URL or host points at this machine."""
    text = (value or "").strip()
    if not text:
        return False
    if "://" not in text:
        text = f"//{text}"
    host = urllib.parse.urlsplit(text).hostname or ""
    return host == "localhost" or host == "::1" or host.startswith("127.")


def shared_backend_targets(settings) -> list[str]:
    """Non-loopback storage endpoints this run is about to touch."""
    targets: list[str] = []
    if settings.qdrant_url and not is_loopback_target(settings.qdrant_url):
        targets.append(f"qdrant={settings.qdrant_url}")
    if settings.graph_host and not is_loopback_target(settings.graph_host):
        targets.append(f"graph={settings.graph_host}:{settings.graph_port}")
    if (
        settings.file_store == "s3"
        and settings.s3_endpoint
        and not is_loopback_target(settings.s3_endpoint)
    ):
        targets.append(f"s3={settings.s3_endpoint}/{settings.s3_bucket}")
    return targets


def print_isolation_notice(settings, index_db: Path, s3_prefix: str) -> None:
    """Print what this run touches and why it is isolated from the deployment."""
    if settings.file_store == "s3":
        store_note = f"s3 prefix={s3_prefix} (override of GROVE_S3_PREFIX)"
    else:
        store_note = f"local files under {Path(index_db).parent / 'files'}"
    print(
        f"[info] isolation: temp index DB={index_db}; "
        f"kb ids >= {MIN_SELFTEST_KB_ID} (sentinel id {SENTINEL_KB_ID}); "
        f"{store_note}; embedding="
        f"{settings.embedding_provider}:{settings.embedding_model or 'default'}",
        flush=True,
    )
    print(
        f"[info] backends: qdrant={settings.qdrant_url} "
        f"graph={settings.graph_host}:{settings.graph_port}"
        + (
            f" s3={settings.s3_endpoint}/{settings.s3_bucket}"
            if settings.file_store == "s3"
            else ""
        ),
        flush=True,
    )
    targets = shared_backend_targets(settings)
    if targets:
        print(
            "[warn] running against external/shared backends "
            "(isolated by temp DB + id≥9001 + own S3 prefix): " + ", ".join(targets),
            flush=True,
        )


# --- environment ----------------------------------------------------------


def ephemeral_token() -> str:
    """A token generated per run: no credential in this repository or its logs."""
    return f"grove_selftest_{secrets.token_hex(24)}"


def session_env(token: str, port: int, *, workdir: Path, run_id: str) -> dict[str, str]:
    """Deployment settings for this run, applied to the current process.

    Everything the service reads is set here so the run is self-contained. The
    storage endpoints, the deployment vector backend (``GROVE_VECTOR_BACKEND``)
    and the embedding/rerank configuration are inherited from the environment,
    because they describe which test instance and embedding model this machine
    runs against. Per-run isolation is always generated here: the index DB is
    the run's temporary sqlite file, and in S3 mode the object prefix is
    ``selftest/<run-id>/`` (never the deployment's ``GROVE_S3_PREFIX``); the
    remaining ``GROVE_S3_*`` settings are inherited untouched.

    The bootstrap token is deliberately *unscoped* (``GROVE_KB_IDS`` empty):
    ``POST /kbs`` and ``/auth/tokens*`` require an unscoped admin, and a scoped
    reader token is issued below to prove the 404-before-403 ordering.
    """
    file_store = (os.environ.get("GROVE_FILE_STORE") or "local").strip().lower()
    env = {
        "GROVE_API_KEY": token,
        "GROVE_KB_IDS": "",
        "GROVE_API_HOST": "127.0.0.1",
        "GROVE_API_PORT": str(port),
        "GROVE_INDEX_DB": str(Path(workdir) / "index.sqlite"),
        "GROVE_FILE_STORE": file_store,
        "GROVE_FILE_TMP_DIR": str(Path(workdir) / "tmp"),
        "GROVE_VECTOR_BACKEND": os.environ.get("GROVE_VECTOR_BACKEND") or "qdrant",
        "KH_SEMANTICA_QDRANT_URL": os.environ.get(
            "KH_SEMANTICA_QDRANT_URL", "http://127.0.0.1:6333"
        ),
        "KH_SEMANTICA_GRAPH_HOST": os.environ.get(
            "KH_SEMANTICA_GRAPH_HOST", "127.0.0.1"
        ),
        "KH_SEMANTICA_GRAPH_PORT": os.environ.get("KH_SEMANTICA_GRAPH_PORT", "6379"),
        # Cheap 413 assertion: bigger than every sample document, small enough
        # to build an over-limit payload in memory without slowing the run.
        "GROVE_MAX_UPLOAD_BYTES": str(SELFTEST_MAX_UPLOAD_BYTES),
        # The in-process worker provisions Kbs, indexes uploads and tears down
        # deletes; without it every async lifecycle would time out.
        "GROVE_KB_WORKER": "true",
        "GROVE_KB_WORKER_POLL_SECONDS": str(WORKER_POLL_SECONDS),
        "GROVE_VALIDATE_RESPONSES": "true",
    }
    if file_store == "s3":
        # Never let a run inherit the deployment's shared prefix (``grove/``):
        # teardown deletes the prefix, which once erased production originals.
        env["GROVE_S3_PREFIX"] = selftest_s3_prefix(run_id)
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
        "KH_SEMANTICA_RERANKER_BACKEND",
        "KH_GROVE_RERANK_API_BASE",
        "KH_GROVE_RERANK_API_KEY",
        "KH_GROVE_RERANK_MODEL",
        "KH_SEMANTICA_QDRANT_API_KEY",
        "KH_SEMANTICA_GRAPH_PASSWORD",
    ):
        value = os.environ.get(name)
        if value:
            env[name] = value
    os.environ.update(env)
    return env


# --- cleanup (internal fallback only) -------------------------------------


def wipe_index_tables(kb_id: str) -> None:
    """Drop this run's index tables so a repeat starts from nothing."""
    from importlib import import_module

    # `ktem` is an editable install of this checkout, so the package is resolved
    # at call time: importing it at module import would also cost ~100s.
    engine = import_module("ktem.db.models").engine
    sqlalchemy = import_module("sqlalchemy")

    db_id: Any = int(kb_id) if str(kb_id).isdigit() else str(kb_id)
    safe_kb_id = str(kb_id)
    if not safe_kb_id.isalnum():
        raise ValueError(f"unsafe kb_id for table cleanup: {kb_id!r}")
    metadata = sqlalchemy.MetaData()
    for suffix in ("source", "index", "group"):
        table = sqlalchemy.Table(
            f"index__{safe_kb_id}__{suffix}", metadata, extend_existing=True
        )
        table.drop(engine, checkfirst=True)
    with sqlalchemy.orm.Session(engine) as session:
        session.execute(
            sqlalchemy.text("DELETE FROM ktem__index WHERE id = :id"),
            {"id": db_id},
        )
        session.commit()
    try:
        with sqlalchemy.orm.Session(engine) as session:
            session.execute(
                sqlalchemy.text("DELETE FROM grove__files WHERE kb_id = :kb_id"),
                {"kb_id": str(kb_id)},
            )
            session.commit()
    except Exception:  # noqa: BLE001 - the table may not exist before a fallback
        pass


def purge_reserved_kbs() -> list[str]:
    """Remove leftover Kbs carrying this script's reserved names."""
    from importlib import import_module

    try:
        list_index_rows = import_module("ktem.api.index_store").list_index_rows
        rows = list_index_rows()
    except Exception as exc:  # noqa: BLE001 - pre-clean must not mask the test
        print(f"[info] cannot list knowledge bases for pre-clean: {exc}", flush=True)
        return []
    leftovers = [
        row.kb_id
        for row in rows
        if row.name in RESERVED_KB_NAMES
        or str(row.name).startswith(RESERVED_NAME_PREFIX)
    ]
    for kb_id in leftovers:
        cleanup(kb_id)
    return leftovers


def purge_selftest_tokens() -> None:
    """Delete managed tokens this script issued if a run died before revoking."""
    from importlib import import_module

    try:
        store = import_module("ktem.api.index_store")
        stale = [
            record.token_id
            for record in store.list_token_records()
            if str(record.name).startswith(TOKEN_NAME_PREFIX)
        ]
        for token_id in stale:
            store.delete_token_record(token_id)
    except Exception as exc:  # noqa: BLE001 - cleanup fallback is best effort
        print(f"[info] token cleanup skipped: {exc}", flush=True)


def cleanup(kb_id: str) -> None:
    """Internal fallback: remove rows, vectors, store, uploads and graph nodes."""
    from importlib import import_module

    pipelines = import_module("ktem.index.file.semantica.pipelines")
    semantica_store_dir = pipelines.semantica_store_dir
    _delete_collection_graph = pipelines._delete_collection_graph
    _evict_graph_store = pipelines._evict_graph_store
    collection = f"kh_index_{kb_id}"

    shutil.rmtree(semantica_store_dir(collection), ignore_errors=True)
    try:
        backend = import_module(
            "ktem.index.file.semantica.vector_backend"
        ).vector_backend_name()
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the result
        print(f"[info] vector backend undecidable for {kb_id}: {exc}", flush=True)
        backend = ""
    if backend and backend != "faiss":
        # Server backends outlive the index; drop the vectors through the
        # adapter so a repeat run starts from an empty collection, not from
        # the previous run's points.
        try:
            vectorstore = import_module("ktem.index.file.semantica.vectorstore")
            vectorstore.SemanticaVectorStore(collection_name=collection).drop()
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask the result
            print(f"[info] vector cleanup skipped for {kb_id}: {exc}", flush=True)
    try:
        _delete_collection_graph(collection)
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the result
        print(f"[info] graph cleanup skipped for {kb_id}: {exc}", flush=True)
    _evict_graph_store(collection)
    try:
        worker = import_module("ktem.api.worker")
        shutil.rmtree(worker._filestorage_base() / f"index_{kb_id}", ignore_errors=True)
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the result
        print(f"[info] upload cleanup skipped for {kb_id}: {exc}", flush=True)
    wipe_index_tables(kb_id)


def cleanup_s3_prefix(checks: Checker, prefix: str, store: Any = None) -> None:
    """Delete this run's S3 prefix and assert nothing remains under it."""
    if not prefix.startswith(f"{SELFTEST_S3_PREFIX_ROOT}/"):
        checks.check("S3 cleanup refuses to touch a non-selftest prefix", False, prefix)
        return
    if store is None:
        from importlib import import_module

        try:
            store = import_module("ktem.file_store").get_file_store()
        except Exception as exc:  # noqa: BLE001 - reported as a failed check
            checks.check("S3 cleanup can open the file store", False, str(exc))
            return
    try:
        deleted = store.delete_prefix(prefix)
        residual = store.list_keys(prefix)
    except Exception as exc:  # noqa: BLE001 - reported as a failed check
        checks.check("S3 selftest prefix cleanup succeeded", False, str(exc))
        return
    checks.check(
        "S3 selftest prefix is empty after cleanup",
        not residual,
        f"prefix={prefix} deleted={deleted} residual={len(residual)}"
        + (f" keys={residual[:5]}" if residual else ""),
    )


def _kb_row_exists(kb_id: str) -> bool:
    from importlib import import_module

    try:
        load_index_row = import_module("ktem.api.index_store").load_index_row
        return load_index_row(str(kb_id)) is not None
    except Exception:  # noqa: BLE001 - absence/unreadable is not a leftover
        return False


def _api_delete_kb(client: ApiClient, kb_id: str, timeout: float = 90.0) -> bool:
    """Ask the service to delete one kb and wait until ``GET`` answers 404."""
    try:
        status, _headers, _body = client.json_request("DELETE", f"/kbs/{kb_id}")
    except Exception:  # noqa: BLE001 - fallback cleanup takes over
        return False
    if status not in (202, 404):
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            check_status, _headers, _body = client.json_request("GET", f"/kbs/{kb_id}")
        except Exception:  # noqa: BLE001 - fallback cleanup takes over
            return False
        if check_status == 404:
            return True
        time.sleep(0.2)
    return False


def corpus_files(limit: int) -> list[Path]:
    """The bundled, self-authored sample documents (never customer data)."""
    corpus = REPO_ROOT / "scripts" / "sample_docs"
    files = sorted(corpus.glob("*.md"))[:limit]
    if not files:
        raise SystemExit(f"sample corpus is empty: {corpus}")
    return files


def set_config(kb_id: str, extra: dict[str, Any]) -> None:
    """Write ``grove_*`` keys onto the index row (state-gate setup only).

    There is no API to put a kb into ``provisioning``/``rebuilding``/``deleting``
    on demand, so the gate assertions mark the reserved self-test kb directly
    (as the operator tool does); every lifecycle transition under test itself
    still goes through the API.
    """
    from importlib import import_module

    write_index_config = import_module("ktem.api.index_store").write_index_config
    write_index_config(str(kb_id), extra)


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
    checks: Checker,
    label: str,
    status: int,
    body: Any,
    code: str,
    expected: int,
    headers: Optional[dict[str, str]] = None,
    retry_after: Optional[str] = None,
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
    if retry_after is not None:
        checks.equal(
            f"{label}: Retry-After",
            header(headers or {}, "Retry-After"),
            str(retry_after),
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
    kb_id: str,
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


def wait_for_kb(
    client: ApiClient, kb_id: str, predicate, timeout: float = 180.0
) -> tuple[int, dict, list[str]]:
    """Poll ``GET /kbs/{kb_id}`` until ``predicate(body)`` or a non-200."""
    deadline = time.time() + timeout
    status, body = 0, {}
    states: list[str] = []
    while time.time() < deadline:
        status, _headers, body = client.json_request("GET", f"/kbs/{kb_id}")
        if status != 200:
            return status, body if isinstance(body, dict) else {}, states
        state = str(body.get("state"))
        if not states or states[-1] != state:
            states.append(state)
        if predicate(body):
            return status, body, states
        time.sleep(0.2)
    return status, body if isinstance(body, dict) else {}, states


def wait_for_file(
    client: ApiClient, kb_id: str, file_id: str, timeout: float = 180.0
) -> tuple[int, dict, list[str]]:
    """Poll ``GET /kbs/{kb_id}/files/{file_id}`` until terminal status."""
    deadline = time.time() + timeout
    status, body = 0, {}
    statuses: list[str] = []
    while time.time() < deadline:
        status, _headers, body = client.json_request(
            "GET", f"/kbs/{kb_id}/files/{file_id}"
        )
        if status != 200:
            return status, body if isinstance(body, dict) else {}, statuses
        current = str(body.get("status"))
        if not statuses or statuses[-1] != current:
            statuses.append(current)
        if current in ("ready", "failed"):
            return status, body, statuses
        time.sleep(0.2)
    return status, body if isinstance(body, dict) else {}, statuses


def create_kb(
    checks: Checker,
    client: ApiClient,
    name: str,
    description: str,
    created_kb_ids: list[str],
) -> str:
    """``POST /kbs`` and poll to a settled state; returns the assigned kb_id."""
    label = f"POST /kbs [{name}]"
    status, headers, body = client.json_request(
        "POST", "/kbs", body={"name": name, "description": description}
    )
    checks.equal(f"{label}: status", status, 201)
    if status != 201 or not isinstance(body, dict):
        raise SystemExit(f"{label} failed: {status} {body!r}")
    kb_id = str(body["kb_id"])
    created_kb_ids.append(kb_id)
    checks.check(
        f"{label}: kb_id is in the isolated range (>= {MIN_SELFTEST_KB_ID})",
        is_selftest_kb_id(kb_id),
        f"kb_id={kb_id}",
    )
    check_schema(checks, label, "KbDescriptor", body)
    checks.equal(
        f"{label}: Location points at the new kb",
        header(headers, "Location"),
        f"/kbs/{kb_id}",
    )
    checks.check(
        f"{label}: Retry-After advertised",
        header(headers, "Retry-After") is not None,
        str(header(headers, "Retry-After")),
    )
    checks.equal(f"{label}: schema_version", body.get("schema_version"), "2")
    checks.equal(f"{label}: index_type", body.get("index_type"), "semantica")
    checks.equal(f"{label}: doc_count", body.get("doc_count"), 0)
    status, settled, states = wait_for_kb(
        client, kb_id, lambda item: item.get("state") != "provisioning"
    )
    checks.equal(f"{label}: polls to a settled state", status, 200)
    checks.check(
        f"{label}: leaves provisioning",
        settled.get("state") != "provisioning",
        f"states={states}",
    )
    check_schema(checks, f"{label} settled", "KbDescriptor", settled)
    return kb_id


def run_checks(
    checks: Checker,
    client: ApiClient,
    settings,
    created_kb_ids: list[str],
    files: list[Path],
) -> None:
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

    # --- 2. authentication basics ------------------------------------
    status, _headers, payload = client.json_request("GET", "/kbs", authenticated=False)
    check_error(
        checks, "GET /kbs without a token", status, payload, "unauthorized", 401
    )

    status, _headers, payload = client.json_request(
        "GET", "/kbs", headers={"Authorization": "Bearer wrong-token-wrong-token"}
    )
    check_error(
        checks, "GET /kbs with a wrong token", status, payload, "unauthorized", 401
    )

    status, _headers, payload = client.json_request(
        "GET", "/auth/whoami", authenticated=False
    )
    check_error(
        checks, "GET /auth/whoami without a token", status, payload, "unauthorized", 401
    )

    # --- 3. create the knowledge bases through the API ----------------
    doc_id = create_kb(
        checks,
        client,
        DOC_KB_NAME,
        "Grove 自测用知识库（内置样例语料）",
        created_kb_ids,
    )

    status, _headers, payload = client.json_request(
        "POST", "/kbs", body={"name": DOC_KB_NAME}
    )
    check_error(
        checks,
        "POST /kbs with a duplicate name",
        status,
        payload,
        "conflict",
        409,
    )
    details = (payload or {}).get("error", {}).get("details") or {}
    checks.equal(
        "POST /kbs duplicate name: details.field", details.get("field"), "name"
    )
    checks.equal(
        "POST /kbs duplicate name: details.reason", details.get("reason"), "name_taken"
    )

    # Upload the sample corpus through the v2 write chain. A freshly created
    # kb has no vector leg yet (degraded, vectors null) and must still accept
    # its first upload; the worker then indexes and marks the file ready.
    status, _headers, before_upload = client.json_request("GET", f"/kbs/{doc_id}")
    checks.equal(
        "fresh kb before its first upload: state is degraded",
        (before_upload or {}).get("state"),
        "degraded",
    )
    checks.check(
        "fresh kb before its first upload: vectors is null",
        (before_upload or {}).get("vectors") is None,
        repr((before_upload or {}).get("vectors")),
    )
    doc_file_ids: list[str] = []
    for number, path in enumerate(files, start=1):
        label = f"POST /kbs/{{kb_id}}/files [{path.name}]"
        status, headers, accepted = client.upload(
            f"/kbs/{doc_id}/files", path.name, path.read_bytes(), "text/markdown"
        )
        checks.equal(f"{label}: status", status, 202)
        if status != 202 or not isinstance(accepted, dict):
            raise SystemExit(f"{label} failed: {status} {accepted!r}")
        file_id = str(accepted["file_id"])
        doc_file_ids.append(file_id)
        if number == 1:
            check_schema(checks, label, "FileObject", accepted)
            checks.equal(f"{label}: starts pending", accepted.get("status"), "pending")
            checks.equal(
                f"{label}: chunk_count starts at 0", accepted.get("chunk_count"), 0
            )
            checks.equal(
                f"{label}: Location points at the file",
                header(headers, "Location"),
                f"/kbs/{doc_id}/files/{file_id}",
            )
            checks.check(
                f"{label}: Retry-After advertised",
                header(headers, "Retry-After") is not None,
            )
        status, final, seen = wait_for_file(client, doc_id, file_id)
        checks.equal(f"{label}: polls to a terminal status", status, 200)
        checks.equal(
            f"{label}: indexed to ready",
            final.get("status"),
            "ready",
        )
        checks.check(
            f"{label}: chunk_count > 0",
            (final.get("chunk_count") or 0) > 0,
            f"statuses={seen} chunk_count={final.get('chunk_count')}",
        )
        checks.check(f"{label}: indexed_at present", bool(final.get("indexed_at")))
        check_schema(checks, f"{label} ready", "FileObject", final)

    checks.check(
        "sample corpus indexed through the API",
        len(doc_file_ids) == len(files),
        f"{len(doc_file_ids)} file(s)",
    )

    # Create the empty kb through the API as well (its provisioning settles
    # without vectors -> degraded).
    empty_id = create_kb(checks, client, EMPTY_KB_NAME, "Grove 自测空知识库", created_kb_ids)
    status, _headers, empty_descriptor = client.json_request("GET", f"/kbs/{empty_id}")
    checks.equal("GET /kbs/{empty} settled: status", status, 200)
    check_schema(checks, "GET /kbs/{empty} settled", "KbDescriptor", empty_descriptor)
    checks.equal(
        "GET /kbs/{empty}: settled empty kb is degraded",
        (empty_descriptor or {}).get("state"),
        "degraded",
    )
    checks.check(
        "GET /kbs/{empty}: vectors is null",
        (empty_descriptor or {}).get("vectors") is None,
        repr((empty_descriptor or {}).get("vectors")),
    )
    check_vector_leg(
        checks, settings, f"GET /kbs/{empty_id}", empty_id, empty_descriptor
    )

    # --- 4. empty kb gates -------------------------------------------
    status, _headers, payload = client.json_request(
        "POST", f"/kbs/{empty_id}/search", body={"query": QUERIES[0]}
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
        "POST", f"/kbs/{empty_id}/chat", body={"query": QUERIES[0]}
    )
    check_error(
        checks,
        "POST /chat on a knowledge base with no vectors",
        status,
        payload,
        "kb_not_ready",
        503,
    )
    status, _headers, payload = client.json_request(
        "PUT",
        f"/kbs/{empty_id}/ontology",
        body=ONTOLOGY,
        headers={"If-Match": (empty_descriptor or {}).get("etag") or ""},
    )
    check_error(
        checks,
        "PUT /ontology on a degraded knowledge base",
        status,
        payload,
        "kb_not_ready",
        503,
    )

    set_config(
        empty_id,
        {
            "grove_provisioning": True,
            "grove_provisioning_reason": "selftest: provisioning",
            "grove_provisioning_retry_after": 5,
        },
    )
    status, _headers, payload = client.json_request("GET", f"/kbs/{empty_id}")
    checks.equal(
        "GET /kbs/{kb_id} while provisioning: state",
        (payload or {}).get("state"),
        "provisioning",
    )
    status, headers, payload = client.upload(
        f"/kbs/{empty_id}/files", "gate.md", b"# gate\n", "text/markdown"
    )
    check_error(
        checks,
        "POST /kbs/{kb_id}/files while provisioning",
        status,
        payload,
        "kb_not_ready",
        503,
        headers=headers,
        retry_after="5",
    )
    set_config(empty_id, {"grove_provisioning": False})

    set_config(
        empty_id,
        {
            "grove_rebuilding": True,
            "grove_rebuilding_reason": "selftest: rebuild in progress",
            "grove_rebuilding_retry_after": 17,
        },
    )
    status, _headers, payload = client.json_request("GET", f"/kbs/{empty_id}")
    checks.equal(
        "GET /kbs/{kb_id} during a rebuild: state",
        (payload or {}).get("state"),
        "rebuilding",
    )
    status, headers, payload = client.json_request(
        "POST", f"/kbs/{empty_id}/search", body={"query": QUERIES[0]}
    )
    check_error(
        checks,
        "POST /search during a rebuild",
        status,
        payload,
        "kb_rebuilding",
        503,
        headers=headers,
        retry_after="17",
    )
    status, headers, payload = client.json_request(
        "POST", f"/kbs/{empty_id}/chat", body={"query": QUERIES[0]}
    )
    check_error(
        checks,
        "POST /chat during a rebuild",
        status,
        payload,
        "kb_rebuilding",
        503,
    )
    status, headers, payload = client.upload(
        f"/kbs/{empty_id}/files", "gate.md", b"# gate\n", "text/markdown"
    )
    check_error(
        checks,
        "POST /kbs/{kb_id}/files during a rebuild",
        status,
        payload,
        "kb_rebuilding",
        503,
        headers=headers,
        retry_after="17",
    )
    set_config(empty_id, {"grove_rebuilding": False})

    # --- 5. PATCH /kbs/{kb_id}: version counter + expectations --------
    status, _headers, before_patch = client.json_request("GET", f"/kbs/{empty_id}")
    check_schema(checks, "GET /kbs/{kb_id} before PATCH", "KbDescriptor", before_patch)
    status, _headers, again = client.json_request("GET", f"/kbs/{empty_id}")
    checks.equal(
        "version is stable across reads",
        (again or {}).get("version"),
        (before_patch or {}).get("version"),
    )
    checks.equal(
        "etag is stable across reads",
        (again or {}).get("etag"),
        (before_patch or {}).get("etag"),
    )
    empty_version = (before_patch or {}).get("version")
    empty_etag = (before_patch or {}).get("etag")

    status, headers, patched = client.json_request(
        "PATCH",
        f"/kbs/{empty_id}",
        body={
            "description": "self-test: description changed",
            "expected_version": empty_version,
        },
    )
    checks.equal("PATCH /kbs/{kb_id}: status", status, 200)
    check_schema(checks, "PATCH /kbs/{kb_id}", "KbDescriptor", patched)
    checks.equal(
        "PATCH /kbs/{kb_id}: description updated",
        (patched or {}).get("description"),
        "self-test: description changed",
    )
    checks.check(
        "version advances when the descriptor content changes",
        ((patched or {}).get("version") or 0) > (empty_version or 0),
        f"{empty_version} -> {(patched or {}).get('version')}",
    )
    checks.check(
        "etag changes with the version",
        (patched or {}).get("etag") != empty_etag,
    )
    checks.equal(
        "PATCH /kbs/{kb_id}: ETag header matches the body",
        header(headers, "ETag"),
        (patched or {}).get("etag"),
    )
    current_version = (patched or {}).get("version")

    status, _headers, stale = client.json_request(
        "PATCH",
        f"/kbs/{empty_id}",
        body={
            "description": "stale write",
            "expected_version": empty_version,
        },
    )
    check_error(
        checks,
        "PATCH /kbs/{kb_id} with a stale expected_version",
        status,
        stale,
        "kb_version_stale",
        409,
    )
    stale_details = (stale or {}).get("error", {}).get("details") or {}
    checks.equal(
        "PATCH stale expected_version: details.expected_version",
        stale_details.get("expected_version"),
        empty_version,
    )
    checks.equal(
        "PATCH stale expected_version: details.current_version",
        stale_details.get("current_version"),
        current_version,
    )
    status, _headers, after_stale = client.json_request("GET", f"/kbs/{empty_id}")
    checks.equal(
        "PATCH stale expected_version: writes nothing (version)",
        (after_stale or {}).get("version"),
        current_version,
    )
    checks.equal(
        "PATCH stale expected_version: writes nothing (description)",
        (after_stale or {}).get("description"),
        "self-test: description changed",
    )

    renamed_empty = f"{EMPTY_KB_NAME} r2"
    status, _headers, renamed = client.json_request(
        "PATCH",
        f"/kbs/{empty_id}",
        body={"name": renamed_empty, "expected_version": current_version},
    )
    checks.equal("PATCH /kbs/{kb_id} rename: status", status, 200)
    check_schema(checks, "PATCH /kbs/{kb_id} rename", "KbDescriptor", renamed)
    checks.equal(
        "PATCH /kbs/{kb_id} rename: name updated",
        (renamed or {}).get("name"),
        renamed_empty,
    )
    checks.check(
        "PATCH /kbs/{kb_id} rename: version advances",
        ((renamed or {}).get("version") or 0) > (current_version or 0),
        f"{current_version} -> {(renamed or {}).get('version')}",
    )
    status, _headers, empty_patch = client.json_request(
        "PATCH", f"/kbs/{empty_id}", body={}
    )
    check_error(
        checks,
        "PATCH /kbs/{kb_id} with an empty body",
        status,
        empty_patch,
        "invalid_request",
        400,
    )

    # --- 6. /auth/whoami + /auth/tokens -------------------------------
    status, _headers, payload = client.json_request("GET", "/auth/whoami")
    checks.equal("GET /auth/whoami (bootstrap): status", status, 200)
    check_schema(checks, "GET /auth/whoami (bootstrap)", "WhoAmI", payload)
    checks.equal(
        "GET /auth/whoami (bootstrap): token_id",
        (payload or {}).get("token_id"),
        "bootstrap",
    )
    checks.equal(
        "GET /auth/whoami (bootstrap): name",
        (payload or {}).get("name"),
        "GROVE_API_KEY",
    )
    checks.equal(
        "GET /auth/whoami (bootstrap): role", (payload or {}).get("role"), "admin"
    )
    checks.equal(
        "GET /auth/whoami (bootstrap): unscoped",
        (payload or {}).get("kb_ids"),
        None,
    )
    checks.equal(
        "GET /auth/whoami (bootstrap): bootstrap flag",
        (payload or {}).get("bootstrap"),
        True,
    )

    status, _headers, issued = client.json_request(
        "POST",
        "/auth/tokens",
        body={
            "name": f"{TOKEN_NAME_PREFIX}reader",
            "role": "reader",
            "kb_ids": [doc_id],
        },
    )
    checks.equal("POST /auth/tokens (scoped reader): status", status, 201)
    check_schema(checks, "POST /auth/tokens (scoped reader)", "TokenIssued", issued)
    reader_token_id = str((issued or {}).get("token_id"))
    reader_secret = str((issued or {}).get("token"))
    checks.check(
        "POST /auth/tokens: token_id has the tok_ prefix",
        reader_token_id.startswith("tok_"),
        reader_token_id,
    )
    checks.check(
        "POST /auth/tokens: plaintext has the grv_ prefix",
        reader_secret.startswith("grv_"),
        reader_secret[:8] + "...",
    )
    checks.equal("POST /auth/tokens: role echoed", (issued or {}).get("role"), "reader")
    checks.equal(
        "POST /auth/tokens: kb_ids echoed", (issued or {}).get("kb_ids"), [doc_id]
    )

    status, _headers, raw_list = client.request("GET", "/auth/tokens")
    checks.equal("GET /auth/tokens: status", status, 200)
    token_list = json.loads(raw_list) if raw_list else None
    check_schema(checks, "GET /auth/tokens", "TokenList", token_list)
    items = (token_list or {}).get("items") or []
    listed_tokens = {
        item.get("token_id"): item for item in items if isinstance(item, dict)
    }
    checks.check(
        "GET /auth/tokens: lists the issued token",
        reader_token_id in listed_tokens,
        f"ids={sorted(str(key) for key in listed_tokens)}",
    )
    checks.check(
        "GET /auth/tokens: never contains the plaintext",
        reader_secret not in raw_list.decode("utf-8", "replace"),
    )
    checks.check(
        "GET /auth/tokens: items carry no token field",
        all("token" not in item for item in items),
    )
    checks.check(
        "GET /auth/tokens: bootstrap is not a managed token",
        "bootstrap" not in listed_tokens,
    )

    reader_client = client.with_token(reader_secret)
    status, _headers, payload = reader_client.json_request("GET", "/auth/whoami")
    checks.equal("GET /auth/whoami (managed token): status", status, 200)
    check_schema(checks, "GET /auth/whoami (managed token)", "WhoAmI", payload)
    checks.equal(
        "GET /auth/whoami (managed token): token_id",
        (payload or {}).get("token_id"),
        reader_token_id,
    )
    checks.equal(
        "GET /auth/whoami (managed token): role", (payload or {}).get("role"), "reader"
    )
    checks.equal(
        "GET /auth/whoami (managed token): kb_ids",
        (payload or {}).get("kb_ids"),
        [doc_id],
    )
    checks.equal(
        "GET /auth/whoami (managed token): bootstrap flag",
        (payload or {}).get("bootstrap"),
        False,
    )

    status, _headers, scoped_admin = client.json_request(
        "POST",
        "/auth/tokens",
        body={"name": f"{TOKEN_NAME_PREFIX}admin", "role": "admin", "kb_ids": [doc_id]},
    )
    checks.equal("POST /auth/tokens (scoped admin): status", status, 201)
    check_schema(
        checks, "POST /auth/tokens (scoped admin)", "TokenIssued", scoped_admin
    )
    scoped_admin_id = str((scoped_admin or {}).get("token_id"))
    scoped_admin_secret = str((scoped_admin or {}).get("token"))
    scoped_admin_client = client.with_token(scoped_admin_secret)

    status, _headers, payload = scoped_admin_client.json_request(
        "POST", "/kbs", body={"name": "Grove Self-Test forbidden"}
    )
    check_error(
        checks,
        "POST /kbs as a scoped admin",
        status,
        payload,
        "forbidden",
        403,
    )
    checks.equal(
        "POST /kbs as a scoped admin: details.reason",
        ((payload or {}).get("error", {}).get("details") or {}).get("reason"),
        "unscoped_admin_required",
    )
    status, _headers, payload = scoped_admin_client.json_request("GET", "/auth/tokens")
    check_error(
        checks,
        "GET /auth/tokens as a scoped admin",
        status,
        payload,
        "forbidden",
        403,
    )
    status, _headers, payload = scoped_admin_client.json_request(
        "POST",
        "/auth/tokens",
        body={"name": f"{TOKEN_NAME_PREFIX}no", "role": "reader"},
    )
    check_error(
        checks,
        "POST /auth/tokens as a scoped admin",
        status,
        payload,
        "forbidden",
        403,
    )
    status, _headers, payload = scoped_admin_client.json_request(
        "DELETE", f"/auth/tokens/{reader_token_id}"
    )
    check_error(
        checks,
        "DELETE /auth/tokens/{id} as a scoped admin",
        status,
        payload,
        "forbidden",
        403,
    )
    status, _headers, payload = reader_client.json_request("GET", "/auth/tokens")
    check_error(
        checks,
        "GET /auth/tokens as a scoped reader",
        status,
        payload,
        "forbidden",
        403,
    )

    status, _headers, payload = client.json_request(
        "POST",
        "/auth/tokens",
        body={
            "name": f"{TOKEN_NAME_PREFIX}unknown-scope",
            "role": "reader",
            "kb_ids": [OUT_OF_SCOPE_ID],
        },
    )
    check_error(
        checks,
        "POST /auth/tokens with an unknown kb_id",
        status,
        payload,
        "invalid_request",
        400,
    )
    checks.equal(
        "POST /auth/tokens unknown kb_id: details.field",
        ((payload or {}).get("error", {}).get("details") or {}).get("field"),
        "kb_ids",
    )

    # Scope before role: out-of-scope is 404, in-scope role shortage is 403.
    status, _headers, payload = reader_client.json_request("GET", "/kbs")
    checks.equal("GET /kbs (scoped reader): status", status, 200)
    check_schema(checks, "GET /kbs (scoped reader)", "KbList", payload)
    reader_scope = [item.get("kb_id") for item in (payload or {}).get("items") or []]
    checks.equal(
        "GET /kbs: returns only the token's scope",
        reader_scope,
        [doc_id],
    )

    status, _headers, out_of_scope = reader_client.json_request(
        "GET", f"/kbs/{empty_id}"
    )
    check_error(
        checks,
        "GET /kbs/{out of scope} (scoped reader)",
        status,
        out_of_scope,
        "not_found",
        404,
    )
    status, _headers, never_existed = reader_client.json_request(
        "GET", f"/kbs/{OUT_OF_SCOPE_ID}"
    )
    check_error(
        checks,
        "GET /kbs/{never existed} (scoped reader)",
        status,
        never_existed,
        "not_found",
        404,
    )
    checks.equal(
        "scoped 404 body does not distinguish missing from out-of-scope",
        (out_of_scope or {}).get("error", {}).get("message"),
        (never_existed or {}).get("error", {}).get("message"),
    )

    status, _headers, payload = reader_client.json_request(
        "POST", f"/kbs/{empty_id}/search", body={"query": QUERIES[0]}
    )
    check_error(
        checks,
        "POST /search outside scope as a scoped reader",
        status,
        payload,
        "not_found",
        404,
    )
    status, _headers, payload = reader_client.upload(
        f"/kbs/{empty_id}/files", "scope.md", b"# scope\n", "text/markdown"
    )
    check_error(
        checks,
        "POST /kbs/{kb_id}/files outside scope as a scoped reader",
        status,
        payload,
        "not_found",
        404,
    )
    status, _headers, payload = reader_client.json_request(
        "PATCH", f"/kbs/{empty_id}", body={"description": "scope"}
    )
    check_error(
        checks,
        "PATCH /kbs/{kb_id} outside scope as a scoped reader",
        status,
        payload,
        "not_found",
        404,
    )
    status, _headers, payload = reader_client.json_request(
        "PUT", f"/kbs/{empty_id}/ontology", body=ONTOLOGY
    )
    check_error(
        checks,
        "PUT /ontology outside scope as a scoped reader",
        status,
        payload,
        "not_found",
        404,
    )
    status, _headers, payload = reader_client.json_request(
        "DELETE", f"/kbs/{empty_id}/files/not-a-file"
    )
    check_error(
        checks,
        "DELETE /kbs/{kb_id}/files/{id} outside scope as a scoped reader",
        status,
        payload,
        "not_found",
        404,
    )

    status, _headers, payload = reader_client.upload(
        f"/kbs/{doc_id}/files", "role.md", b"# role\n", "text/markdown"
    )
    check_error(
        checks,
        "POST /kbs/{kb_id}/files in scope as a scoped reader",
        status,
        payload,
        "forbidden",
        403,
    )
    status, _headers, payload = reader_client.json_request(
        "DELETE", f"/kbs/{doc_id}/files/{doc_file_ids[0]}"
    )
    check_error(
        checks,
        "DELETE /kbs/{kb_id}/files/{id} in scope as a scoped reader",
        status,
        payload,
        "forbidden",
        403,
    )
    status, _headers, payload = reader_client.json_request(
        "PATCH", f"/kbs/{doc_id}", body={"description": "role"}
    )
    check_error(
        checks,
        "PATCH /kbs/{kb_id} in scope as a scoped reader",
        status,
        payload,
        "forbidden",
        403,
    )
    status, _headers, payload = reader_client.json_request(
        "PUT", f"/kbs/{doc_id}/ontology", body=ONTOLOGY
    )
    check_error(
        checks,
        "PUT /ontology in scope as a scoped reader",
        status,
        payload,
        "forbidden",
        403,
    )
    status, _headers, payload = reader_client.json_request(
        "POST", "/kbs", body={"name": "Grove Self-Test forbidden"}
    )
    check_error(
        checks, "POST /kbs as a scoped reader", status, payload, "forbidden", 403
    )
    status, _headers, payload = reader_client.json_request(
        "POST", f"/kbs/{doc_id}/search", body={"query": QUERIES[0], "top_k": 3}
    )
    checks.equal("POST /search with the new scoped reader token: status", status, 200)
    check_schema(checks, "POST /search (scoped reader)", "SearchResponse", payload)

    status, _headers, payload = client.json_request(
        "DELETE", f"/auth/tokens/{scoped_admin_id}"
    )
    checks.equal("DELETE /auth/tokens/{id}: status", status, 204)
    checks.equal("DELETE /auth/tokens/{id}: no body", payload, None)
    status, _headers, payload = scoped_admin_client.json_request("GET", "/auth/whoami")
    check_error(
        checks,
        "GET /auth/whoami with a revoked token",
        status,
        payload,
        "unauthorized",
        401,
    )

    status, _headers, payload = client.json_request("DELETE", "/auth/tokens/bootstrap")
    check_error(
        checks,
        "DELETE /auth/tokens/bootstrap",
        status,
        payload,
        "conflict",
        409,
    )
    checks.equal(
        "DELETE /auth/tokens/bootstrap: details.reason",
        ((payload or {}).get("error", {}).get("details") or {}).get("reason"),
        "bootstrap_token",
    )
    status, _headers, payload = client.json_request("GET", "/auth/whoami")
    checks.equal("bootstrap token still works after the 409: status", status, 200)

    status, _headers, payload = client.json_request(
        "DELETE", f"/auth/tokens/{reader_token_id}"
    )
    checks.equal("DELETE /auth/tokens/{reader}: status", status, 204)
    status, _headers, payload = reader_client.json_request("GET", "/kbs")
    check_error(
        checks,
        "GET /kbs with the revoked reader token",
        status,
        payload,
        "unauthorized",
        401,
    )

    # --- 7. GET /kbs + GET /kbs/{kb_id} (v1 assertions, v2 fields) ----
    status, _headers, payload = client.json_request("GET", "/kbs?limit=200")
    checks.equal("GET /kbs: status", status, 200)
    check_schema(checks, "GET /kbs", "KbList", payload)
    listed = {item["kb_id"] for item in payload.get("items", [])} if payload else set()
    checks.check(
        "GET /kbs: lists the self-test knowledge bases",
        {doc_id, empty_id} <= listed,
        f"listed {sorted(listed)}",
    )
    checks.check(
        "GET /kbs: never lists a non-existent id",
        OUT_OF_SCOPE_ID not in listed,
    )

    status, headers, descriptor = client.json_request("GET", f"/kbs/{doc_id}")
    checks.equal("GET /kbs/{kb_id}: status", status, 200)
    check_schema(checks, "GET /kbs/{kb_id}", "KbDescriptor", descriptor)
    etag = header(headers, "ETag")
    checks.check("GET /kbs/{kb_id}: returns an ETag", bool(etag), repr(etag))
    checks.equal(
        "GET /kbs/{kb_id}: etag matches the body", (descriptor or {}).get("etag"), etag
    )
    checks.equal(
        "GET /kbs/{kb_id}: schema_version",
        (descriptor or {}).get("schema_version"),
        "2",
    )
    checks.equal(
        "GET /kbs/{kb_id}: index_type",
        (descriptor or {}).get("index_type"),
        "semantica",
    )
    checks.equal(
        "GET /kbs/{kb_id}: doc_count", (descriptor or {}).get("doc_count"), len(files)
    )
    checks.check(
        "GET /kbs/{kb_id}: state is ready after indexing",
        (descriptor or {}).get("state") == "ready",
        f"state={(descriptor or {}).get('state')} "
        f"reason={(descriptor or {}).get('state_reason')}",
    )
    checks.check(
        "GET /kbs/{kb_id}: vector leg has points",
        ((descriptor or {}).get("vectors") or {}).get("point_count", 0) > 0,
        f"point_count={((descriptor or {}).get('vectors') or {}).get('point_count')}",
    )
    checks.check(
        "GET /kbs/{kb_id}: graph leg has nodes",
        ((descriptor or {}).get("graph") or {}).get("node_count", 0) > 0,
        f"node_count={((descriptor or {}).get('graph') or {}).get('node_count')}",
    )
    check_vector_leg(checks, settings, f"GET /kbs/{doc_id}", doc_id, descriptor)
    checks.check(
        "GET /kbs/{kb_id}: ontology is still empty before PUT",
        ((descriptor or {}).get("ontology") or {}).get("enabled") is False
        and ((descriptor or {}).get("ontology") or {}).get("class_count") == 0,
        repr((descriptor or {}).get("ontology")),
    )
    version = (descriptor or {}).get("version")

    status, _headers, not_modified_body = client.json_request(
        "GET", f"/kbs/{doc_id}", headers={"If-None-Match": etag or ""}
    )
    checks.equal("GET /kbs/{kb_id} with If-None-Match: status", status, 304)
    checks.check(
        "GET /kbs/{kb_id} with If-None-Match: no body",
        not not_modified_body,
        repr(not_modified_body)[:80],
    )

    # --- 8. POST /search ----------------------------------------------
    status, _headers, payload = client.json_request(
        "POST",
        f"/kbs/{doc_id}/search",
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
            f"/kbs/{doc_id}/search",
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
        "POST", f"/kbs/{doc_id}/search", body={"query": QUERIES[0], "top_k": 500}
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
        "POST", f"/kbs/{doc_id}/search", body={"query": QUERIES[0], "vectors": [0.1]}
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
        f"/kbs/{doc_id}/search",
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
        f"/kbs/{doc_id}/search",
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
        f"/kbs/{doc_id}/search",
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

    # --- 9. POST /chat ------------------------------------------------
    status, _headers, payload = client.json_request(
        "POST", f"/kbs/{doc_id}/chat", body={"query": QUERIES[0]}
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

    # --- 10. ontology write + version history -------------------------
    status, _headers, payload = client.json_request(
        "GET", f"/kbs/{doc_id}/ontology/versions"
    )
    checks.equal("GET /ontology/versions before PUT: status", status, 200)
    check_schema(
        checks, "GET /ontology/versions before PUT", "OntologyVersionList", payload
    )
    checks.equal(
        "GET /ontology/versions before PUT: empty",
        len((payload or {}).get("items") or []),
        0,
    )

    status, _headers, pre_put = client.json_request("GET", f"/kbs/{doc_id}")
    pre_put_etag = (pre_put or {}).get("etag")
    pre_put_version = (pre_put or {}).get("version")

    status, headers, put_summary = client.json_request(
        "PUT",
        f"/kbs/{doc_id}/ontology",
        body=ONTOLOGY,
        headers={"If-Match": pre_put_etag or ""},
    )
    checks.equal("PUT /ontology: status", status, 201)
    check_schema(checks, "PUT /ontology", "OntologyVersionSummary", put_summary)
    ontology_version_id = str((put_summary or {}).get("version_id"))
    checks.check(
        "PUT /ontology: version_id has the ov_ prefix",
        ontology_version_id.startswith("ov_"),
        ontology_version_id,
    )
    checks.equal(
        "PUT /ontology: source is imported",
        (put_summary or {}).get("source"),
        "imported",
    )
    checks.equal(
        "PUT /ontology: version_label comes from document.version",
        (put_summary or {}).get("version_label"),
        ONTOLOGY["version"],
    )
    checks.equal(
        "PUT /ontology: is_current", (put_summary or {}).get("is_current"), True
    )
    checks.equal(
        "PUT /ontology: class_count", (put_summary or {}).get("class_count"), 3
    )
    checks.equal(
        "PUT /ontology: property_count", (put_summary or {}).get("property_count"), 3
    )
    checks.equal(
        "PUT /ontology: Location points at the new version",
        header(headers, "Location"),
        f"/kbs/{doc_id}/ontology/versions/{ontology_version_id}",
    )
    new_etag = header(headers, "ETag")
    checks.check(
        "PUT /ontology: advances the descriptor ETag",
        bool(new_etag) and new_etag != pre_put_etag,
        f"{pre_put_etag} -> {new_etag}",
    )

    status, _headers, stale_put = client.json_request(
        "PUT",
        f"/kbs/{doc_id}/ontology",
        body=ONTOLOGY,
        headers={"If-Match": pre_put_etag or ""},
    )
    check_error(
        checks,
        "PUT /ontology with a mismatched If-Match",
        status,
        stale_put,
        "kb_version_stale",
        409,
    )
    mismatched = (stale_put or {}).get("error", {}).get("details") or {}
    checks.equal(
        "PUT /ontology mismatched If-Match: details.expected",
        mismatched.get("expected"),
        pre_put_etag,
    )
    checks.check(
        "PUT /ontology mismatched If-Match: details.actual",
        bool(mismatched.get("actual")),
        repr(mismatched.get("actual")),
    )
    status, _headers, after_stale_put = client.json_request(
        "GET", f"/kbs/{doc_id}/ontology/versions"
    )
    checks.equal(
        "PUT /ontology mismatched If-Match: writes no new version",
        len((after_stale_put or {}).get("items") or []),
        1,
    )
    status, _headers, descriptor_after_put = client.json_request(
        "GET", f"/kbs/{doc_id}"
    )
    checks.equal(
        "PUT /ontology mismatched If-Match: descriptor version unchanged",
        (descriptor_after_put or {}).get("version"),
        (pre_put_version or 0) + 1,
    )

    status, _headers, payload = client.json_request(
        "GET", f"/kbs/{doc_id}/ontology/versions"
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
        checks.equal(
            "GET /ontology/versions: version_id",
            items[0]["version_id"],
            ontology_version_id,
        )
        version_id = items[0]["version_id"]

        status, headers, raw = client.request(
            "GET", f"/kbs/{doc_id}/ontology/versions/{version_id}"
        )
        checks.equal("GET /ontology/versions/{id}: status", status, 200)
        content_type = header(headers, "Content-Type") or ""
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
            status, _headers, _raw = client.request(
                "GET",
                f"/kbs/{doc_id}/ontology/versions/{version_id}?format=rdfxml",
            )
            checks.equal(
                "GET /ontology/versions/{id}?format=rdfxml: status", status, 200
            )

        status, _headers, raw_current = client.request(
            "GET", f"/kbs/{doc_id}/ontology/versions/current"
        )
        checks.equal("GET /ontology/versions/current: status", status, 200)
        checks.check(
            "GET /ontology/versions/current: serves the imported document",
            "ReturnRequest" in raw_current.decode("utf-8", "replace"),
        )

    status, _headers, payload = client.json_request(
        "GET", f"/kbs/{doc_id}/ontology/versions?format=wrong"
    )
    # A query parameter the endpoint does not define is ignored (the contract
    # defines `format` on the version endpoint only), so this must still be 200.
    checks.equal("GET /ontology/versions with an extra parameter: status", status, 200)

    status, _headers, payload = client.json_request(
        "GET", f"/kbs/{doc_id}/ontology/versions/ov_00000000?format=ttl"
    )
    check_error(
        checks, "GET unknown ontology version", status, payload, "not_found", 404
    )

    status, _headers, after_put_descriptor = client.json_request(
        "GET", f"/kbs/{doc_id}"
    )
    check_schema(
        checks,
        "GET /kbs/{kb_id} after ontology PUT",
        "KbDescriptor",
        after_put_descriptor,
    )
    ontology_block = (after_put_descriptor or {}).get("ontology") or {}
    checks.check(
        "GET /kbs/{kb_id}: ontology is enabled with 3 classes after PUT",
        ontology_block.get("enabled") is True
        and ontology_block.get("class_count") == 3,
        repr(ontology_block),
    )
    checks.equal(
        "GET /kbs/{kb_id}: ontology property_count",
        ontology_block.get("property_count"),
        3,
    )
    checks.equal(
        "GET /kbs/{kb_id}: ontology current_version_id",
        ontology_block.get("current_version_id"),
        ontology_version_id,
    )
    checks.equal(
        "GET /kbs/{kb_id}: ontology version_label",
        ontology_block.get("version_label"),
        ONTOLOGY["version"],
    )
    checks.check(
        "GET /kbs/{kb_id}: turtle is advertised",
        "turtle" in (ontology_block.get("formats") or []),
        repr(ontology_block.get("formats")),
    )
    checks.check(
        "PUT /ontology advances the descriptor version",
        ((after_put_descriptor or {}).get("version") or 0) > (pre_put_version or 0),
        f"{pre_put_version} -> {(after_put_descriptor or {}).get('version')}",
    )
    checks.check(
        "PUT /ontology advances the descriptor ETag",
        (after_put_descriptor or {}).get("etag") != pre_put_etag,
    )

    # --- 11. file list / delete / 413 / 415 ---------------------------
    status, _headers, listed_files = client.json_request("GET", f"/kbs/{doc_id}/files")
    checks.equal("GET /kbs/{kb_id}/files: status", status, 200)
    check_schema(checks, "GET /kbs/{kb_id}/files", "FileList", listed_files)
    checks.equal(
        "GET /kbs/{kb_id}/files: kb_id", (listed_files or {}).get("kb_id"), doc_id
    )
    listed_ids = {item["file_id"] for item in (listed_files or {}).get("items") or []}
    checks.equal(
        "GET /kbs/{kb_id}/files: lists every uploaded document",
        listed_ids,
        set(doc_file_ids),
    )
    checks.equal(
        "GET /kbs/{kb_id}/files: doc_count matches",
        (listed_files or {}).get("kb_id") and len(listed_ids),
        len(files),
    )

    too_big = b"x" * (settings.max_upload_bytes + 1)
    status, _headers, payload = client.upload(
        f"/kbs/{doc_id}/files", "oversized.md", too_big, "text/markdown"
    )
    check_error(
        checks,
        "POST /kbs/{kb_id}/files over GROVE_MAX_UPLOAD_BYTES",
        status,
        payload,
        "payload_too_large",
        413,
    )
    checks.equal(
        "POST /kbs/{kb_id}/files over the limit: details.max_bytes",
        ((payload or {}).get("error", {}).get("details") or {}).get("max_bytes"),
        settings.max_upload_bytes,
    )

    status, _headers, payload = client.upload(
        f"/kbs/{doc_id}/files", "selftest.exe", b"MZ", "application/octet-stream"
    )
    check_error(
        checks,
        "POST /kbs/{kb_id}/files with an unsupported suffix",
        status,
        payload,
        "unsupported_media_type",
        415,
    )
    checks.equal(
        "POST /kbs/{kb_id}/files unsupported suffix: details.content_type",
        ((payload or {}).get("error", {}).get("details") or {}).get("content_type"),
        "application/octet-stream",
    )
    status, _headers, payload = client.upload(
        f"/kbs/{doc_id}/files", "selftest.md", b"# markdown\n", "image/png"
    )
    check_error(
        checks,
        "POST /kbs/{kb_id}/files with a mismatched content type",
        status,
        payload,
        "unsupported_media_type",
        415,
    )
    checks.equal(
        "POST /kbs/{kb_id}/files mismatched content type: details.content_type",
        ((payload or {}).get("error", {}).get("details") or {}).get("content_type"),
        "image/png",
    )

    status, _headers, listed_files = client.json_request("GET", f"/kbs/{doc_id}/files")
    checks.equal(
        "rejected uploads leave the file list unchanged",
        len((listed_files or {}).get("items") or []),
        len(files),
    )

    extra_data = b"# self-test extra\n\nThis document proves upload and delete.\n"
    label = "POST /kbs/{kb_id}/files [selftest-extra.md]"
    status, headers, accepted = client.upload(
        f"/kbs/{doc_id}/files", "selftest-extra.md", extra_data, "text/markdown"
    )
    checks.equal(f"{label}: status", status, 202)
    check_schema(checks, label, "FileObject", accepted)
    extra_id = str((accepted or {}).get("file_id"))
    checks.equal(
        f"{label}: Location points at the file",
        header(headers, "Location"),
        f"/kbs/{doc_id}/files/{extra_id}",
    )
    status, final, seen = wait_for_file(client, doc_id, extra_id)
    checks.equal(f"{label}: polls to a terminal status", status, 200)
    checks.equal(f"{label}: indexed to ready", final.get("status"), "ready")
    checks.check(
        f"{label}: chunk_count > 0",
        (final.get("chunk_count") or 0) > 0,
        f"statuses={seen} chunk_count={final.get('chunk_count')}",
    )

    status, _headers, listed_files = client.json_request("GET", f"/kbs/{doc_id}/files")
    extra_listed_ids = [
        item["file_id"] for item in (listed_files or {}).get("items") or []
    ]
    checks.check(
        "GET /kbs/{kb_id}/files: includes the uploaded file",
        extra_id in extra_listed_ids,
        f"count={len(extra_listed_ids)}",
    )
    status, _headers, got_file = client.json_request(
        "GET", f"/kbs/{doc_id}/files/{extra_id}"
    )
    checks.equal("GET /kbs/{kb_id}/files/{id}: status", status, 200)
    check_schema(checks, "GET /kbs/{kb_id}/files/{id}", "FileObject", got_file)
    checks.equal(
        "GET /kbs/{kb_id}/files/{id}: file_name",
        (got_file or {}).get("file_name"),
        "selftest-extra.md",
    )
    checks.equal(
        "GET /kbs/{kb_id}/files/{id}: status ready",
        (got_file or {}).get("status"),
        "ready",
    )
    checks.check(
        "GET /kbs/{kb_id}/files/{id}: chunk_count > 0",
        ((got_file or {}).get("chunk_count") or 0) > 0,
    )

    status, _headers, raw_delete = client.request(
        "DELETE", f"/kbs/{doc_id}/files/{extra_id}"
    )
    checks.equal("DELETE /kbs/{kb_id}/files/{id}: status", status, 204)
    checks.check(
        "DELETE /kbs/{kb_id}/files/{id}: no body",
        not raw_delete,
        repr(raw_delete)[:80],
    )
    status, _headers, payload = client.json_request(
        "GET", f"/kbs/{doc_id}/files/{extra_id}"
    )
    check_error(
        checks,
        "GET /kbs/{kb_id}/files/{deleted id}",
        status,
        payload,
        "not_found",
        404,
    )
    status, _headers, payload = client.json_request(
        "DELETE", f"/kbs/{doc_id}/files/{extra_id}"
    )
    check_error(
        checks,
        "DELETE /kbs/{kb_id}/files/{deleted id} again",
        status,
        payload,
        "not_found",
        404,
    )
    status, _headers, listed_files = client.json_request("GET", f"/kbs/{doc_id}/files")
    remaining_ids = {
        item["file_id"] for item in (listed_files or {}).get("items") or []
    }
    checks.equal(
        "GET /kbs/{kb_id}/files: removed the deleted file",
        remaining_ids,
        set(doc_file_ids),
    )
    status, _headers, after_file_delete = client.json_request("GET", f"/kbs/{doc_id}")
    checks.equal(
        "GET /kbs/{kb_id}: doc_count follows the file list",
        (after_file_delete or {}).get("doc_count"),
        len(files),
    )

    # --- 12. DELETE /kbs/{kb_id}: deleting state + completion ---------
    set_config(
        empty_id,
        {
            "grove_deleting": True,
            "grove_deleting_since": "2026-01-01T00:00:00+08:00",
        },
    )
    status, _headers, payload = client.json_request("GET", f"/kbs/{empty_id}")
    checks.equal(
        "GET /kbs/{kb_id} while deleting: state",
        (payload or {}).get("state"),
        "deleting",
    )
    status, _headers, listed_payload = client.json_request("GET", "/kbs?limit=200")
    listed_states = {
        item.get("kb_id"): item.get("state")
        for item in (listed_payload or {}).get("items") or []
    }
    checks.equal(
        "GET /kbs while deleting: still listed as deleting",
        listed_states.get(empty_id),
        "deleting",
    )
    status, _headers, payload = client.json_request(
        "POST", f"/kbs/{empty_id}/search", body={"query": QUERIES[0]}
    )
    check_error(
        checks, "POST /search while deleting", status, payload, "not_found", 404
    )
    status, _headers, payload = client.json_request(
        "POST", f"/kbs/{empty_id}/chat", body={"query": QUERIES[0]}
    )
    check_error(checks, "POST /chat while deleting", status, payload, "not_found", 404)
    status, _headers, payload = client.json_request("GET", f"/kbs/{empty_id}/files")
    check_error(
        checks,
        "GET /kbs/{kb_id}/files while deleting",
        status,
        payload,
        "not_found",
        404,
    )
    status, _headers, payload = client.upload(
        f"/kbs/{empty_id}/files", "deleting.md", b"# deleting\n", "text/markdown"
    )
    check_error(
        checks,
        "POST /kbs/{kb_id}/files while deleting",
        status,
        payload,
        "not_found",
        404,
    )
    status, _headers, payload = client.json_request(
        "PATCH", f"/kbs/{empty_id}", body={"description": "while deleting"}
    )
    check_error(
        checks,
        "PATCH /kbs/{kb_id} while deleting",
        status,
        payload,
        "not_found",
        404,
    )
    status, _headers, payload = client.json_request(
        "PUT", f"/kbs/{empty_id}/ontology", body=ONTOLOGY
    )
    check_error(
        checks,
        "PUT /ontology while deleting",
        status,
        payload,
        "not_found",
        404,
    )
    status, _headers, payload = client.json_request(
        "GET", f"/kbs/{empty_id}/ontology/versions"
    )
    check_error(
        checks,
        "GET /ontology/versions while deleting",
        status,
        payload,
        "not_found",
        404,
    )

    status, _headers, payload = client.json_request(
        "POST", "/kbs", body={"name": renamed_empty}
    )
    check_error(
        checks,
        "POST /kbs with a name still held by a deleting kb",
        status,
        payload,
        "conflict",
        409,
    )

    status, headers, deletion = client.json_request("DELETE", f"/kbs/{empty_id}")
    checks.equal("DELETE /kbs/{kb_id}: status", status, 202)
    check_schema(checks, "DELETE /kbs/{kb_id}", "KbDeletion", deletion)
    checks.equal(
        "DELETE /kbs/{kb_id}: accepted body is deleting",
        (deletion or {}).get("state"),
        "deleting",
    )
    checks.equal(
        "DELETE /kbs/{kb_id}: Location points at the kb",
        header(headers, "Location"),
        f"/kbs/{empty_id}",
    )
    checks.check(
        "DELETE /kbs/{kb_id}: Retry-After advertised",
        header(headers, "Retry-After") is not None,
    )

    deadline = time.time() + 120.0
    observed_states: list[str] = []
    final_status = 0
    while time.time() < deadline:
        status, _headers, polled = client.json_request("GET", f"/kbs/{empty_id}")
        if status == 404:
            final_status = 404
            break
        if status == 200:
            observed_states.append(str((polled or {}).get("state")))
        time.sleep(0.1)
    checks.equal("DELETE /kbs/{kb_id}: eventually answers 404", final_status, 404)
    checks.check(
        "DELETE /kbs/{kb_id}: any 200 during teardown reports deleting",
        all(state == "deleting" for state in observed_states),
        str(observed_states),
    )

    status, _headers, payload = client.json_request("GET", f"/kbs/{empty_id}")
    check_error(
        checks,
        "GET /kbs/{deleted kb_id}",
        status,
        payload,
        "not_found",
        404,
    )
    status, _headers, listed_payload = client.json_request("GET", "/kbs?limit=200")
    listed_after_delete = {
        item.get("kb_id") for item in (listed_payload or {}).get("items") or []
    }
    checks.check(
        "GET /kbs: removed the deleted kb",
        empty_id not in listed_after_delete,
        f"listed {sorted(listed_after_delete)}",
    )

    status, _headers, payload = client.json_request("DELETE", "/kbs/9998")
    check_error(
        checks,
        "DELETE /kbs/{unknown}",
        status,
        payload,
        "not_found",
        404,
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
        help="leave the temporary knowledge bases and their data behind",
    )
    parser.add_argument(
        "--docs",
        type=int,
        default=5,
        help="how many sample documents to index (default: 5, the whole corpus)",
    )
    parser.add_argument(
        "--workdir",
        type=Path,
        default=None,
        help=(
            "parent directory for this run's temporary workdir "
            "(default: the system temp directory)"
        ),
    )
    args = parser.parse_args(argv)

    status_path: Path = args.status_file
    status_path.parent.mkdir(parents=True, exist_ok=True)
    checks = Checker()
    token = os.environ.get("GROVE_API_KEY") or ephemeral_token()
    if not token.startswith("grove_selftest_"):
        print("[info] using GROVE_API_KEY from the environment", flush=True)
    port = free_port()
    run_id = secrets.token_hex(6)
    workdir = create_run_workdir(args.workdir, run_id)
    session_env(token, port, workdir=workdir, run_id=run_id)
    db_path = isolate_app_paths(workdir)
    init_index_database(db_path)
    file_store_mode = (os.environ.get("GROVE_FILE_STORE") or "local").lower()
    s3_prefix = selftest_s3_prefix(run_id) if file_store_mode == "s3" else ""

    created_kb_ids: list[str] = []
    server = None
    server_thread = None
    client: Optional[ApiClient] = None
    shared_backends: list[str] = []
    exit_code = 1
    started = time.perf_counter()
    try:
        from importlib import import_module

        settings = import_module("ktem.api").GroveApiSettings.from_env()
        print_isolation_notice(settings, db_path, s3_prefix)
        shared_backends = shared_backend_targets(settings)
        checks.check(
            "index database is run-scoped and seeded with the id sentinel",
            str(Path(os.environ.get("GROVE_INDEX_DB", "")).resolve())
            == str(db_path.resolve())
            and sentinel_row_present(db_path),
            f"{db_path} sentinel_id={SENTINEL_KB_ID}",
        )
        checks.check(
            "index database is not under ktem_app_data",
            not str(db_path.resolve()).startswith(
                str((REPO_ROOT / "ktem_app_data").resolve()) + os.sep
            ),
            str(db_path),
        )
        try:
            settings.validate_for_serve()
        except Exception as exc:  # noqa: BLE001 - reported as the run's outcome
            checks.check("deployment settings are usable", False, str(exc))
            _write_status(status_path, checks)
            return 1
        checks.check(
            "deployment settings leave the bootstrap token unscoped",
            not settings.kb_scope,
            f"GROVE_KB_IDS={list(settings.kb_scope)}",
        )

        print(
            f"[info] self-test knowledge bases created through POST /kbs: "
            f"{DOC_KB_NAME!r} / {EMPTY_KB_NAME!r}",
            flush=True,
        )
        leftovers = purge_reserved_kbs()
        if leftovers:
            print(
                f"[info] cleaned leftover reserved knowledge bases: {leftovers}",
                flush=True,
            )
        purge_selftest_tokens()
        files = corpus_files(args.docs)
        server_thread, server, port = start_server(settings)
        client = ApiClient(f"http://{settings.api_host}:{port}", token)
        run_checks(checks, client, settings, created_kb_ids, files)
        exit_code = 0 if not checks.failures else 1
    except SystemExit as exc:
        checks.check("self-test ran to completion", False, str(exc))
    except Exception as exc:  # noqa: BLE001 - the report must say what broke
        checks.check(
            "self-test ran to completion", False, f"{type(exc).__name__}: {exc}"
        )
        traceback.print_exc()
    finally:
        if not args.keep and client is not None:
            for kb_id in list(created_kb_ids):
                if not _api_delete_kb(client, kb_id):
                    print(
                        f"[info] API cleanup did not remove kb {kb_id}; "
                        "falling back to internal cleanup",
                        flush=True,
                    )
        if server is not None:
            server.should_exit = True
        if server_thread is not None:
            server_thread.join(timeout=10)
        if not args.keep:
            for kb_id in created_kb_ids:
                if _kb_row_exists(kb_id):
                    cleanup(kb_id)
            if created_kb_ids:
                checks.check(
                    "all created kb ids are in the isolated range "
                    f"(>= {MIN_SELFTEST_KB_ID})",
                    all(is_selftest_kb_id(kb_id) for kb_id in created_kb_ids),
                    f"created={created_kb_ids}",
                )
            purge_reserved_kbs()
            purge_selftest_tokens()
            if s3_prefix and server is not None:
                cleanup_s3_prefix(checks, s3_prefix)
            remove_sentinel_row(db_path)
            try:
                db_path.unlink(missing_ok=True)
            except OSError as exc:
                print(
                    f"[warn] cannot remove temporary index DB {db_path}: {exc}",
                    flush=True,
                )
            shutil.rmtree(workdir, ignore_errors=True)
        else:
            print(
                "[info] --keep: left knowledge bases and workdir in place at "
                f"{workdir}",
                flush=True,
            )

    elapsed = time.perf_counter() - started
    summary = checks.summary()
    summary["elapsed_seconds"] = round(elapsed, 1)
    summary["created_kb_ids"] = created_kb_ids
    summary["isolation"] = {
        "run_id": run_id,
        "workdir": str(workdir),
        "index_db": str(db_path),
        "min_kb_id": MIN_SELFTEST_KB_ID,
        "s3_prefix": s3_prefix,
        "shared_backends": shared_backends,
    }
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
