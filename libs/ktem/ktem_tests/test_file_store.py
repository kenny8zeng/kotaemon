"""Tests for document-original storage (``GROVE_FILE_STORE``).

Covers the local/S3 ``FileStore`` contract, uploads and indexing against an
in-memory S3 fake, reference-counted canonical deletion, knowledge-base prefix
teardown, configuration validation and the local→S3 migration script. A real
S3/RustFS round-trip runs only when the ``GROVE_TEST_S3_*`` variables are set.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from ktem.file_store import get_file_store, reset_file_store_cache, sha256_bytes
from ktem.index.file import pipelines as file_pipelines
from ktem.index.file.base import BaseFileIndexIndexing
from sqlalchemy.orm import Session

API_KEY = "test-key-not-a-real-secret-0123456789"
REPO_ROOT = Path(__file__).resolve().parents[3]


class FakeS3Client:
    """Minimal in-memory S3 client with the calls ``S3FileStore`` makes."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.list_calls = 0

    def upload_fileobj(self, fileobj: Any, bucket: str, key: str) -> None:
        self.objects[key] = fileobj.read()

    def download_fileobj(self, bucket: str, key: str, fileobj: Any) -> None:
        if key not in self.objects:
            raise FileNotFoundError(key)
        fileobj.write(self.objects[key])

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if Key not in self.objects:
            raise FileNotFoundError(Key)
        return {"Body": io.BytesIO(self.objects[Key]), "ContentLength": 0}

    def list_objects_v2(
        self,
        *,
        Bucket: str,
        Prefix: str = "",
        MaxKeys: int | None = None,
        ContinuationToken: str | None = None,
    ) -> dict[str, Any]:
        self.list_calls += 1
        keys = sorted(key for key in self.objects if key.startswith(Prefix))
        if MaxKeys is not None:
            keys = keys[:MaxKeys]
        return {
            "Contents": [{"Key": key, "Size": len(self.objects[key])} for key in keys],
            "IsTruncated": False,
        }

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.objects.pop(Key, None)
        return {}

    def delete_objects(self, *, Bucket: str, Delete: dict[str, Any]) -> dict[str, Any]:
        for item in Delete.get("Objects", []):
            self.objects.pop(item["Key"], None)
        return {}


@pytest.fixture(autouse=True)
def _reset_file_store_cache():
    from ktem import file_store

    file_store.reset_file_store_cache()
    yield
    file_store.reset_file_store_cache()


@pytest.fixture
def fake_s3():
    return FakeS3Client()


@pytest.fixture
def s3_env(fake_s3, tmp_path, monkeypatch):
    from ktem import file_store

    monkeypatch.setenv("GROVE_FILE_STORE", "s3")
    monkeypatch.setenv("GROVE_S3_ENDPOINT", "https://s3.test")
    monkeypatch.setenv("GROVE_S3_BUCKET", "test-grove")
    monkeypatch.setenv("GROVE_S3_ACCESS_KEY_ID", "test-access")
    monkeypatch.setenv("GROVE_S3_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("GROVE_S3_REGION", "us-east-1")
    monkeypatch.setenv("GROVE_S3_PREFIX", "grove/")
    monkeypatch.setenv("GROVE_S3_PATH_STYLE", "true")
    monkeypatch.setenv("GROVE_FILE_TMP_DIR", str(tmp_path / "tmp"))
    monkeypatch.setattr(file_store, "_create_s3_client", lambda config: fake_s3)
    file_store.reset_file_store_cache()
    return fake_s3


def _prepare_kb_db(tmp_path: Path, monkeypatch, kb_id: str = "2") -> Path:
    path = tmp_path / "kb_store.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE ktem__index (id INTEGER PRIMARY KEY, "
        "name VARCHAR NOT NULL UNIQUE, index_type VARCHAR NOT NULL, config JSON)"
    )
    connection.execute(
        "INSERT INTO ktem__index (id, name, index_type, config) VALUES (?, ?, ?, ?)",
        (
            int(kb_id),
            f"知识库 {kb_id}",
            "ktem.index.file.semantica.SemanticaFileIndex",
            json.dumps({}),
        ),
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("GROVE_INDEX_DB", str(path))
    return path


def _api_bundle(tmp_path, monkeypatch, *, max_upload_bytes: int = 1024 * 1024):
    from ktem.api.index_store import VectorLegFacts
    from theflow.settings import settings as flowsettings

    files_root = tmp_path / "user_data" / "files"
    monkeypatch.setattr(flowsettings, "KH_USER_DATA_DIR", str(tmp_path / "user_data"))
    monkeypatch.setattr(flowsettings, "KH_FILESTORAGE_PATH", str(files_root))
    db_path = _prepare_kb_db(tmp_path, monkeypatch)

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

    from ktem.api.config import GroveApiSettings
    from ktem.api.server import create_app
    from ktem.api.service import KnowledgeBaseService

    settings = GroveApiSettings(
        api_key=API_KEY,
        vector_backend="faiss",
        embedding_dimension=512,
        file_store=os.environ.get("GROVE_FILE_STORE", "local"),
        max_upload_bytes=max_upload_bytes,
        kb_worker_enabled=False,
        validate_responses=True,
    )
    service = KnowledgeBaseService(settings)
    client = TestClient(create_app(settings, service, validate_responses=True))
    return client, service, settings, db_path, files_root


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {API_KEY}"}


def _file_rows(db_path: Path) -> list[tuple]:
    connection = sqlite3.connect(db_path)
    try:
        return connection.execute(
            "SELECT file_id, file_name, size_bytes, status, sha256 "
            "FROM grove__files ORDER BY created_at"
        ).fetchall()
    finally:
        connection.close()


# --- FileStore contract ----------------------------------------------------


def test_s3_file_store_roundtrip_keys_and_delete_prefix(fake_s3, tmp_path):
    from ktem.file_store import S3FileStore, sha256_bytes, tmp_dir

    store = S3FileStore(
        endpoint="https://s3.test",
        bucket="test-grove",
        access_key_id="ak",
        secret_access_key="fixture-secret",  # noqa: S106
        prefix="grove/",
        client=fake_s3,
    )
    data = b"# title\n\nbody"
    sha = sha256_bytes(data)
    canonical_key = store.canonical_key("2", sha)
    upload_key = store.upload_key("2", "fid-1", "示例 文档.md")
    assert canonical_key == f"grove/2/files/{sha}"
    assert upload_key == "grove/2/uploads/fid-1/示例%20文档.md"

    store.put_bytes(upload_key, data)
    assert store.exists(upload_key)
    assert store.get_bytes(upload_key) == data
    dest = tmp_dir() / f"download-{uuid.uuid4().hex}.bin"
    store.get_file(upload_key, dest)
    assert dest.read_bytes() == data
    dest.unlink()

    assert store.list_keys("grove/2/") == [upload_key]
    assert store.delete(upload_key) is True
    assert store.delete(upload_key) is False
    assert not store.exists(upload_key)

    store.put_bytes(store.canonical_key("2", sha), data)
    store.put_bytes(store.upload_key("2", "fid-2", "another.md"), b"x")
    store.put_bytes(store.canonical_key("21", sha), data)
    assert store.delete_prefix(store.kb_prefix("2")) == 2
    assert store.list_keys("") == [f"grove/21/files/{sha}"]


def test_s3_client_config_uses_rustfs_safe_checksum_and_path_style(monkeypatch):
    from ktem import file_store

    captured: dict[str, Any] = {}

    def fake_client(service, **kwargs):
        captured.update(kwargs)
        return object()

    import boto3

    monkeypatch.setattr(boto3, "client", fake_client)
    file_store._create_s3_client(
        {
            "endpoint": "https://s3.example",
            "bucket": "test-grove",
            "access_key_id": "ak",
            "secret_access_key": "fixture-secret",  # noqa: S106
            "region": "us-east-1",
            "prefix": "grove/",
            "path_style": True,
        }
    )
    config = captured["config"]
    assert config.request_checksum_calculation == "when_required"
    assert config.response_checksum_validation == "when_required"
    assert config.signature_version == "s3v4"
    assert config.s3 == {"addressing_style": "path"}
    assert captured["endpoint_url"] == "https://s3.example"

    captured.clear()
    file_store._create_s3_client(
        {
            "endpoint": "https://acct.r2.cloudflarestorage.com",
            "bucket": "test-grove",
            "access_key_id": "ak",
            "secret_access_key": "sk",
            "region": "auto",
            "prefix": "grove/",
            "path_style": False,
        }
    )
    assert captured["config"].s3 == {"addressing_style": "auto"}
    assert captured["region_name"] == "auto"


def test_safe_upload_name_keeps_chinese_and_encodes_unsafe_characters():
    from ktem.file_store import kb_id_from_fspath, safe_upload_name

    assert safe_upload_name("示例 文档.md") == "示例%20文档.md"
    assert safe_upload_name("a?b#c.md") == "a%3Fb%23c.md"
    with pytest.raises(ValueError):
        safe_upload_name("..")
    assert kb_id_from_fspath(Path("/data/files/index_12")) == "12"
    with pytest.raises(ValueError):
        kb_id_from_fspath(Path("/data/other"))


# --- API upload / 413 / config --------------------------------------------


def test_s3_upload_stores_object_and_no_local_original(s3_env, tmp_path, monkeypatch):
    client, _service, _settings, db_path, files_root = _api_bundle(
        tmp_path, monkeypatch
    )
    data = b"# title\n\nbody"
    response = client.post(
        "/kbs/2/files",
        headers=_auth(),
        files={"file": ("示例 文档.md", data, "text/markdown")},
    )
    assert response.status_code == 202
    accepted = response.json()
    upload_key = f"grove/2/uploads/{accepted['file_id']}/示例%20文档.md"
    assert list(s3_env.objects) == [upload_key]
    assert s3_env.objects[upload_key] == data
    rows = _file_rows(db_path)
    assert len(rows) == 1
    assert rows[0][0] == accepted["file_id"]
    assert rows[0][2] == len(data)
    assert rows[0][4] == hashlib.sha256(data).hexdigest()
    # No original is kept under KH_FILESTORAGE_PATH and the temp staging dir
    # is empty after the request.
    assert not files_root.exists() or not any(files_root.rglob("*"))
    tmp_root = tmp_path / "tmp"
    assert not tmp_root.exists() or not any(tmp_root.iterdir())


def test_s3_upload_over_limit_still_answers_413_without_objects(
    s3_env, tmp_path, monkeypatch
):
    client, _service, _settings, db_path, _files_root = _api_bundle(
        tmp_path, monkeypatch, max_upload_bytes=10
    )
    response = client.post(
        "/kbs/2/files",
        headers=_auth(),
        files={"file": ("big.md", b"12345678901", "text/markdown")},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"
    assert s3_env.objects == {}
    connection = sqlite3.connect(db_path)
    table_exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' " "AND name = 'grove__files'"
    ).fetchone()
    if table_exists is not None:
        count = connection.execute("SELECT COUNT(*) FROM grove__files").fetchone()[0]
        assert count == 0
    connection.close()


def test_index_file_local_mode_writes_canonical_and_drops_upload(tmp_path, monkeypatch):
    from ktem.api.config import GroveApiSettings
    from ktem.api.index_store import FileRecord, IndexRow
    from ktem.api.worker import KbTaskRunner
    from ktem.file_store import LocalFileStore

    monkeypatch.delenv("GROVE_FILE_STORE", raising=False)
    monkeypatch.setenv("GROVE_FILE_TMP_DIR", str(tmp_path / "tmp"))
    files_root = tmp_path / "files"
    db_path = tmp_path / "index.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TABLE ktem__index (id INTEGER PRIMARY KEY, name VARCHAR, "
        "index_type VARCHAR, config JSON)"
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("GROVE_INDEX_DB", str(db_path))
    engine, source_cls = _source_table(db_path)
    monkeypatch.setattr("ktem.db.models.engine", engine)
    monkeypatch.setattr(
        "llama_index.core.readers.file.base.default_file_metadata_func",
        lambda path: {"file_name": Path(path).name},
    )

    loader = _FakeLoader()
    pipeline = _FakeDocPipeline(source_cls, files_root / "index_2", loader)
    index = SimpleNamespace(get_indexing_pipeline=lambda settings, user_id: pipeline)
    store = LocalFileStore(base=files_root)
    runner = KbTaskRunner(
        GroveApiSettings(
            api_key=API_KEY, vector_backend="faiss", kb_worker_enabled=False
        ),
        file_store=store,
    )
    monkeypatch.setattr(runner, "_build_index", lambda row: index)
    row = IndexRow(
        kb_id="2",
        name="知识库 2",
        index_type="ktem.index.file.semantica.SemanticaFileIndex",
        config={},
    )
    data = b"local original"
    sha = hashlib.sha256(data).hexdigest()
    file_id = str(uuid.uuid4())
    upload_key = store.upload_key("2", file_id, "doc.md")
    store.put_bytes(upload_key, data)
    record = FileRecord(
        file_id=file_id,
        kb_id="2",
        file_name="doc.md",
        content_type="text/markdown",
        size_bytes=len(data),
        status="pending",
        status_reason=None,
        chunk_count=0,
        created_at="2026-12-21T10:00:00+08:00",
        updated_at="2026-12-21T10:00:00+08:00",
        indexed_at=None,
        sha256=sha,
    )
    assert runner.index_file(row, record) == 0
    assert store.exists(f"index_2/{sha}")
    assert store.get_bytes(f"index_2/{sha}") == data
    assert not store.exists(upload_key)
    assert not any((tmp_path / "tmp").iterdir())


def test_console_store_file_and_delete_refcount_use_the_store(
    s3_env, tmp_path, monkeypatch
):
    db_path = tmp_path / "console.db"
    engine, source_cls = _source_table(db_path)
    monkeypatch.setattr(file_pipelines, "engine", engine)
    files_root = tmp_path / "files"
    source_path = tmp_path / "doc.md"
    data = b"# console original"
    source_path.write_bytes(data)
    sha = sha256_bytes(data)

    pipeline: Any = SimpleNamespace(
        Source=source_cls, FSPath=files_root / "index_2", user_id=""
    )
    file_id = file_pipelines.IndexPipeline.store_file(pipeline, source_path)
    store = get_file_store()
    canonical_key = store.canonical_key("2", sha)
    assert s3_env.objects[canonical_key] == data
    assert not (files_root / "index_2" / sha).exists()

    # copy_to_filestorage follows the same s3 path (no local copy).
    copied = BaseFileIndexIndexing.copy_to_filestorage(pipeline, source_path)
    assert copied == [sha]
    assert s3_env.objects[canonical_key] == data
    assert not (files_root / "index_2" / sha).exists()

    # The console deletion path releases the canonical only when no Source row
    # still points at that hash.
    with Session(engine) as session:
        session.add(
            source_cls(
                id="other-file",
                name="other.md",
                path=sha,
                size=len(data),
                user="",
            )
        )
        session.commit()
    assert (
        file_pipelines._release_canonical_original(source_cls, pipeline.FSPath, sha)
        is False
    )
    assert canonical_key in s3_env.objects
    with Session(engine) as session:
        session.execute(
            source_cls.__table__.delete().where(source_cls.id == "other-file")
        )
        session.execute(source_cls.__table__.delete().where(source_cls.id == file_id))
        session.commit()
    assert (
        file_pipelines._release_canonical_original(source_cls, pipeline.FSPath, sha)
        is True
    )
    assert canonical_key not in s3_env.objects


def test_local_mode_upload_keeps_legacy_layout(tmp_path, monkeypatch):
    from ktem.api.worker import upload_path

    monkeypatch.delenv("GROVE_FILE_STORE", raising=False)
    monkeypatch.setenv("GROVE_FILE_TMP_DIR", str(tmp_path / "tmp"))
    reset_file_store_cache()
    client, _service, _settings, _db_path, files_root = _api_bundle(
        tmp_path, monkeypatch
    )
    assert get_file_store().mode == "local"
    response = client.post(
        "/kbs/2/files",
        headers=_auth(),
        files={"file": ("示例文档.md", b"# title\n\nbody", "text/markdown")},
    )
    assert response.status_code == 202
    accepted = response.json()
    stored = upload_path("2", accepted["file_id"], "示例文档.md")
    assert stored.is_file()
    assert files_root in stored.parents
    assert stored.read_bytes() == b"# title\n\nbody"
    canonical = files_root / "index_2" / hashlib.sha256(b"# title\n\nbody").hexdigest()
    assert not canonical.exists()


def test_s3_missing_or_unknown_config_fails_startup(monkeypatch):
    from ktem import file_store
    from ktem.api.config import GroveApiSettings, GroveConfigError

    monkeypatch.setenv("GROVE_FILE_STORE", "s3")
    for name in (
        "GROVE_S3_ENDPOINT",
        "GROVE_S3_BUCKET",
        "GROVE_S3_ACCESS_KEY_ID",
        "GROVE_S3_SECRET_ACCESS_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = GroveApiSettings.from_env()
    problems = "\n".join(settings.problems())
    for name in (
        "GROVE_S3_ENDPOINT",
        "GROVE_S3_BUCKET",
        "GROVE_S3_ACCESS_KEY_ID",
        "GROVE_S3_SECRET_ACCESS_KEY",
    ):
        assert name in problems
    with pytest.raises(GroveConfigError):
        settings.validate_for_serve()
    with pytest.raises(ValueError, match="GROVE_S3_ENDPOINT"):
        file_store.validate_file_store()
    with pytest.raises(ValueError, match="GROVE_S3_ENDPOINT"):
        file_store.get_file_store()

    monkeypatch.setenv("GROVE_FILE_STORE", "ftp")
    bad = GroveApiSettings.from_env()
    assert any("GROVE_FILE_STORE" in p and "ftp" in p for p in bad.problems())
    with pytest.raises(ValueError, match="GROVE_FILE_STORE"):
        file_store.validate_file_store()

    monkeypatch.setenv("GROVE_FILE_STORE", "s3")
    monkeypatch.setenv("GROVE_S3_ENDPOINT", "https://s3.test")
    monkeypatch.setenv("GROVE_S3_BUCKET", "test-grove")
    monkeypatch.setenv("GROVE_S3_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("GROVE_S3_SECRET_ACCESS_KEY", "sk")
    assert file_store.validate_file_store() == "s3"
    assert file_store.file_store_problems() == []


def test_settings_read_file_store_defaults_and_env(tmp_path, monkeypatch):
    from ktem.api.config import GroveApiSettings

    for name in (
        "GROVE_FILE_STORE",
        "GROVE_S3_ENDPOINT",
        "GROVE_S3_BUCKET",
        "GROVE_S3_ACCESS_KEY_ID",
        "GROVE_S3_SECRET_ACCESS_KEY",
        "GROVE_S3_REGION",
        "GROVE_S3_PREFIX",
        "GROVE_S3_PATH_STYLE",
        "GROVE_FILE_TMP_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    defaults = GroveApiSettings.from_env()
    assert defaults.file_store == "local"
    assert defaults.s3_region == "us-east-1"
    assert defaults.s3_prefix == "grove/"
    assert defaults.s3_path_style is True
    assert defaults.file_tmp_dir == ""

    monkeypatch.setenv("GROVE_FILE_STORE", "S3")
    monkeypatch.setenv("GROVE_S3_ENDPOINT", "https://s3.test")
    monkeypatch.setenv("GROVE_S3_BUCKET", "test-grove")
    monkeypatch.setenv("GROVE_S3_ACCESS_KEY_ID", "ak")
    monkeypatch.setenv("GROVE_S3_SECRET_ACCESS_KEY", "fixture-secret")
    monkeypatch.setenv("GROVE_S3_REGION", "auto")
    monkeypatch.setenv("GROVE_S3_PREFIX", "custom")
    monkeypatch.setenv("GROVE_S3_PATH_STYLE", "false")
    tmp_marker = str(tmp_path / "grove-test-tmp")
    monkeypatch.setenv("GROVE_FILE_TMP_DIR", tmp_marker)
    configured = GroveApiSettings.from_env()
    assert configured.file_store == "s3"
    assert configured.s3_endpoint == "https://s3.test"
    assert configured.s3_bucket == "test-grove"
    assert configured.s3_region == "auto"
    assert configured.s3_path_style is False
    assert configured.file_tmp_dir == tmp_marker
    assert not any(
        "GROVE_FILE_STORE" in p or "GROVE_S3_" in p for p in configured.problems()
    )


# --- worker indexing -------------------------------------------------------


def _source_table(db_path: Path, kb_id: str = "2"):
    from sqlalchemy import JSON, Column, DateTime, Integer, String, create_engine
    from sqlalchemy.orm import declarative_base

    base = declarative_base()
    source = type(
        "Source",
        (base,),
        {
            "__tablename__": f"index__{kb_id}__source",
            "id": Column(
                String,
                primary_key=True,
                default=lambda: str(uuid.uuid4()),
                unique=True,
            ),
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


class _FakeLoader:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.path: Path | None = None
        self.loaded_bytes: bytes | None = None

    def load_data(self, path, extra_info=None):
        self.path = Path(path)
        if self.fail:
            raise RuntimeError("bad document")
        self.loaded_bytes = self.path.read_bytes()
        return []


class _FakePerFile:
    def __init__(self, loader: _FakeLoader):
        self.loader = loader
        self.collection_name = "kh_index_2"

    def handle_docs(self, docs, file_id, file_name):
        return iter(())

    def finish(self, file_id, path):
        return None

    def delete_file(self, file_id):
        return None


class _FakeDocPipeline:
    def __init__(self, source, fspath: Path, loader: _FakeLoader):
        self.Source = source
        self.FSPath = fspath
        self.loader = loader
        self.routed: list[Path] = []

    def route(self, path):
        self.routed.append(Path(path))
        return _FakePerFile(self.loader)


def _index_file_setup(s3_env, tmp_path, monkeypatch, *, fail: bool = False):
    from ktem.api.config import GroveApiSettings
    from ktem.api.index_store import FileRecord, IndexRow
    from ktem.api.worker import KbTaskRunner
    from ktem.file_store import get_file_store, sha256_bytes, tmp_dir

    db_path = tmp_path / "index.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TABLE ktem__index (id INTEGER PRIMARY KEY, name VARCHAR, "
        "index_type VARCHAR, config JSON)"
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("GROVE_INDEX_DB", str(db_path))
    engine, source_cls = _source_table(db_path)
    monkeypatch.setattr("ktem.db.models.engine", engine)
    monkeypatch.setattr(
        "llama_index.core.readers.file.base.default_file_metadata_func",
        lambda path: {"file_name": Path(path).name},
    )

    loader = _FakeLoader(fail=fail)
    pipeline = _FakeDocPipeline(source_cls, tmp_path / "files" / "index_2", loader)
    index = SimpleNamespace(get_indexing_pipeline=lambda settings, user_id: pipeline)
    runner = KbTaskRunner(
        GroveApiSettings(
            api_key=API_KEY, vector_backend="faiss", kb_worker_enabled=False
        ),
        file_store=get_file_store(),
    )
    monkeypatch.setattr(runner, "_build_index", lambda row: index)
    row = IndexRow(
        kb_id="2",
        name="知识库 2",
        index_type="ktem.index.file.semantica.SemanticaFileIndex",
        config={},
    )
    store = get_file_store()
    data = b"# title\n\nbody"
    filename = "示例 文档.md"
    file_id = str(uuid.uuid4())
    upload_key = store.upload_key("2", file_id, filename)
    store.put_bytes(upload_key, data)
    record = FileRecord(
        file_id=file_id,
        kb_id="2",
        file_name=filename,
        content_type="text/markdown",
        size_bytes=len(data),
        status="pending",
        status_reason=None,
        chunk_count=0,
        created_at="2026-12-21T10:00:00+08:00",
        updated_at="2026-12-21T10:00:00+08:00",
        indexed_at=None,
        sha256=sha256_bytes(data),
    )
    return runner, row, record, store, upload_key, loader, pipeline, db_path, tmp_dir()


def _source_rows(db_path: Path, kb_id: str = "2") -> list[tuple]:
    connection = sqlite3.connect(db_path)
    try:
        return connection.execute(
            f"SELECT id, name, path FROM index__{kb_id}__source "  # noqa: S608
            "ORDER BY id"
        ).fetchall()
    finally:
        connection.close()


def test_index_file_writes_canonical_drops_upload_and_cleans_temp(
    s3_env, tmp_path, monkeypatch
):
    (
        runner,
        row,
        record,
        store,
        upload_key,
        loader,
        pipeline,
        db_path,
        tmp_root,
    ) = _index_file_setup(s3_env, tmp_path, monkeypatch)
    data = b"# title\n\nbody"
    sha = __import__("hashlib").sha256(data).hexdigest()
    assert runner.index_file(row, record) == 0

    canonical_key = f"grove/2/files/{sha}"
    assert s3_env.objects.get(canonical_key) == data
    assert upload_key not in s3_env.objects
    # The loader saw a real temp file with the original filename and bytes.
    assert loader.path is not None
    assert loader.path.name == "示例 文档.md"
    assert loader.loaded_bytes == data
    assert not loader.path.exists()
    assert not any(tmp_root.iterdir())
    rows = _source_rows(db_path)
    assert rows == [(record.file_id, "示例 文档.md", sha)]
    # In s3 mode no local index_{kb} directory is created either.
    assert not (tmp_path / "files" / "index_2").exists()


def test_index_file_failure_keeps_upload_and_cleans_temp(s3_env, tmp_path, monkeypatch):
    (
        runner,
        row,
        record,
        store,
        upload_key,
        loader,
        _pipeline,
        _db,
        tmp_root,
    ) = _index_file_setup(s3_env, tmp_path, monkeypatch, fail=True)
    with pytest.raises(RuntimeError, match="bad document"):
        runner.index_file(row, record)
    assert upload_key in s3_env.objects
    assert not any(tmp_root.iterdir())


# --- deletion / reference counting / kb teardown --------------------------


def test_delete_file_refcounts_canonical_original(s3_env, tmp_path, monkeypatch):
    from ktem.api.config import GroveApiSettings
    from ktem.api.index_store import FileRecord, IndexRow
    from ktem.api.worker import KbTaskRunner
    from ktem.file_store import get_file_store, sha256_bytes

    db_path = _prepare_kb_db(tmp_path, monkeypatch)
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TABLE index__2__source (id VARCHAR PRIMARY KEY, name VARCHAR, "
        "path VARCHAR, size INTEGER, date_created DATETIME, user VARCHAR, note JSON)"
    )
    sha = sha256_bytes(b"shared original")
    connection.executemany(
        "INSERT INTO index__2__source (id, name, path) VALUES (?, ?, ?)",
        [("file-1", "a.md", sha), ("file-2", "b.md", sha)],
    )
    connection.commit()
    connection.close()

    store = get_file_store()
    canonical_key = store.canonical_key("2", sha)
    store.put_bytes(canonical_key, b"shared original")
    store.put_bytes(store.upload_key("2", "file-1", "a.md"), b"shared original")
    store.put_bytes(store.upload_key("2", "file-2", "b.md"), b"shared original")

    runner = KbTaskRunner(
        GroveApiSettings(
            api_key=API_KEY, vector_backend="faiss", kb_worker_enabled=False
        ),
        file_store=store,
    )

    def drop_source(row, file_record):
        conn = sqlite3.connect(db_path)
        conn.execute(
            "DELETE FROM index__2__source WHERE id = ?", (file_record.file_id,)
        )
        conn.commit()
        conn.close()

    monkeypatch.setattr(runner, "_delete_indexed_artifacts", drop_source)
    row = IndexRow(
        kb_id="2",
        name="知识库 2",
        index_type="ktem.index.file.FileIndex",
        config={},
    )

    def record(file_id: str, name: str) -> FileRecord:
        return FileRecord(
            file_id=file_id,
            kb_id="2",
            file_name=name,
            content_type="text/markdown",
            size_bytes=len(b"shared original"),
            status="ready",
            status_reason=None,
            chunk_count=1,
            created_at="2026-12-21T10:00:00+08:00",
            updated_at="2026-12-21T10:00:00+08:00",
            indexed_at="2026-12-21T10:00:01+08:00",
            sha256=sha,
        )

    runner.delete_file(row, record("file-1", "a.md"))
    assert canonical_key in s3_env.objects
    assert store.upload_key("2", "file-1", "a.md") not in s3_env.objects
    assert len(_source_rows(db_path)) == 1

    runner.delete_file(row, record("file-2", "b.md"))
    assert canonical_key not in s3_env.objects
    assert store.upload_key("2", "file-2", "b.md") not in s3_env.objects
    assert _source_rows(db_path) == []


def test_kb_delete_clears_only_that_kb_prefix(s3_env, tmp_path, monkeypatch):
    from ktem.api.config import GroveApiSettings
    from ktem.api.index_store import IndexRow
    from ktem.api.worker import KbTaskRunner
    from ktem.file_store import get_file_store
    from theflow.settings import settings as flowsettings

    monkeypatch.setattr(flowsettings, "KH_USER_DATA_DIR", str(tmp_path / "user_data"))
    db_path = tmp_path / "empty.db"
    sqlite3.connect(db_path).close()
    monkeypatch.setenv("GROVE_INDEX_DB", str(db_path))
    store = get_file_store()
    s3_env.objects.update(
        {
            "grove/2/files/aaa": b"a",
            "grove/2/uploads/fid/a.md": b"a",
            "grove/21/files/bbb": b"b",
            "grove/3/files/ccc": b"c",
        }
    )
    runner = KbTaskRunner(
        GroveApiSettings(
            api_key=API_KEY, vector_backend="faiss", kb_worker_enabled=False
        ),
        file_store=store,
    )
    row = IndexRow(
        kb_id="2",
        name="知识库 2",
        index_type="ktem.index.file.FileIndex",
        config={},
    )
    runner.delete(row)
    assert sorted(s3_env.objects) == [
        "grove/21/files/bbb",
        "grove/3/files/ccc",
    ]


class _StubTable:
    def drop(self, *args: Any, **kwargs: Any) -> None:
        pass


class _StubStore:
    def drop(self) -> None:
        pass


def _stub_file_index(kb_id: int, fs_path: Path) -> Any:
    """A FileIndex carrying only what ``on_delete`` touches."""
    from ktem.index.file.index import FileIndex

    index = object.__new__(FileIndex)
    index.id = kb_id
    index._resources = {
        name: SimpleNamespace(__table__=_StubTable())
        for name in ("Source", "Index", "FileGroup")
    }
    index._vs = _StubStore()
    index._docstore = _StubStore()
    index._fs_path = fs_path
    index._setup_resources = lambda: None
    return index


def test_console_delete_index_clears_kb_originals_in_s3_mode(
    s3_env, tmp_path, monkeypatch
):
    from ktem.index.file.index import FileIndex

    s3_env.objects.update(
        {
            "grove/6/files/aaa": b"a",
            "grove/6/uploads/fid/a.md": b"a",
            "grove/2/files/aaa": b"a",
        }
    )
    fs_path = tmp_path / "files" / "index_6"
    fs_path.mkdir(parents=True)

    FileIndex.on_delete(_stub_file_index(6, fs_path))

    assert sorted(s3_env.objects) == ["grove/2/files/aaa"]
    assert not fs_path.exists()


def test_console_delete_index_keeps_local_originals_layout(tmp_path, monkeypatch):
    from ktem.index.file.index import FileIndex
    from theflow.settings import settings as flowsettings

    files_root = tmp_path / "user_data" / "files"
    monkeypatch.setattr(flowsettings, "KH_USER_DATA_DIR", str(tmp_path / "user_data"))
    monkeypatch.setattr(flowsettings, "KH_FILESTORAGE_PATH", str(files_root))
    monkeypatch.delenv("GROVE_FILE_STORE", raising=False)
    monkeypatch.delenv("KH_FILESTORAGE_PATH", raising=False)
    reset_file_store_cache()

    other = files_root / "index_2" / "aaa"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"a")
    fs_path = files_root / "index_6"
    fs_path.mkdir(parents=True)

    FileIndex.on_delete(_stub_file_index(6, fs_path))

    assert not fs_path.exists()
    assert other.read_bytes() == b"a"


# --- migration script ------------------------------------------------------


def _load_migration_module():
    path = REPO_ROOT / "scripts" / "migrate_filestore_to_s3.py"
    spec = importlib.util.spec_from_file_location("migrate_filestore_to_s3", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_backfill_adds_sha256_column_and_fills_legacy_rows(tmp_path, monkeypatch):
    from ktem.api.index_store import backfill_all_files

    db_path = tmp_path / "legacy.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TABLE ktem__index (id INTEGER PRIMARY KEY, name VARCHAR, "
        "index_type VARCHAR, config JSON)"
    )
    connection.execute(
        "INSERT INTO ktem__index (id, name, index_type, config) "
        "VALUES (2, '旧库', 'ktem.index.file.FileIndex', '{}')"
    )
    connection.execute(
        "CREATE TABLE grove__files (file_id TEXT PRIMARY KEY, kb_id TEXT NOT NULL, "
        "file_name TEXT NOT NULL, content_type TEXT, "
        "size_bytes INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, "
        "status_reason TEXT, chunk_count INTEGER NOT NULL DEFAULT 0, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, indexed_at TEXT)"
    )
    connection.execute(
        "INSERT INTO grove__files (file_id, kb_id, file_name, size_bytes, "
        "status, chunk_count, created_at, updated_at) "
        "VALUES ('legacy-1', '2', '旧文档.md', 10, 'ready', 1, 't0', 't0')"
    )
    connection.execute(
        "CREATE TABLE index__2__source (id VARCHAR PRIMARY KEY, name VARCHAR, "
        "path VARCHAR, size INTEGER, date_created DATETIME, user VARCHAR, note JSON)"
    )
    connection.execute(
        "INSERT INTO index__2__source (id, name, path, size) "
        "VALUES ('legacy-1', '旧文档.md', 'legacy-sha', 10)"
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("GROVE_INDEX_DB", str(db_path))

    assert backfill_all_files() == 0
    connection = sqlite3.connect(db_path)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(grove__files)")}
    sha256_value = connection.execute(
        "SELECT sha256 FROM grove__files WHERE file_id = 'legacy-1'"
    ).fetchone()[0]
    connection.close()
    assert "sha256" in columns
    assert sha256_value == "legacy-sha"
    # A second pass changes nothing.
    assert backfill_all_files() == 0


def test_migrate_filestore_to_s3_dry_run_apply_and_delete_local(tmp_path, fake_s3):
    from ktem.file_store import LocalFileStore, S3FileStore, sha256_bytes

    local_base = tmp_path / "local"
    canonical_bytes = b"canonical body"
    canonical_sha = sha256_bytes(canonical_bytes)
    upload_bytes = b"upload body"
    other_sha = sha256_bytes(b"other")
    local = LocalFileStore(base=local_base)
    local.put_bytes(f"index_2/{canonical_sha}", canonical_bytes)
    local.put_bytes("index_2/uploads/fid-1/示例 文档.md", upload_bytes)
    local.put_bytes(f"index_21/{other_sha}", b"other")
    local.put_bytes("index_2/not-an-original.txt", b"skip")  # ignored/hidden

    s3 = S3FileStore(
        endpoint="https://s3.test",
        bucket="test-grove",
        access_key_id="ak",
        secret_access_key="fixture-secret",  # noqa: S106
        prefix="grove/",
        client=fake_s3,
    )
    module = _load_migration_module()
    output: list[str] = []
    assert module.run_migration(local, s3, apply=False, out=output.append) == 0
    assert fake_s3.objects == {}
    assert "dry-run" in "\n".join(output)
    assert f"index_2/{canonical_sha}" in "\n".join(output)

    output.clear()
    assert (
        module.run_migration(
            local, s3, apply=True, delete_local=True, out=output.append
        )
        == 0
    )
    assert fake_s3.objects == {
        f"grove/2/files/{canonical_sha}": canonical_bytes,
        "grove/2/uploads/fid-1/示例%20文档.md": upload_bytes,
        f"grove/21/files/{other_sha}": b"other",
    }
    remaining = [
        path.relative_to(local_base).as_posix()
        for path in local_base.rglob("*")
        if path.is_file()
    ]
    assert remaining == ["index_2/not-an-original.txt"]
    assert "verified" in "\n".join(output)

    # Re-running on the leftovers is idempotent.
    output.clear()
    assert (
        module.run_migration(
            local,
            s3,
            apply=True,
            delete_local=True,
            out=output.append,
        )
        == 0
    )
    assert list(fake_s3.objects) == sorted(fake_s3.objects)


# --- optional real S3 / RustFS smoke test ---------------------------------


@pytest.mark.skipif(
    not all(
        os.environ.get(name)
        for name in (
            "GROVE_TEST_S3_ENDPOINT",
            "GROVE_TEST_S3_BUCKET",
            "GROVE_TEST_S3_ACCESS_KEY_ID",
            "GROVE_TEST_S3_SECRET_ACCESS_KEY",
        )
    ),
    reason="real S3/RustFS smoke test needs GROVE_TEST_S3_* variables",
)
def test_real_s3_roundtrip_when_configured(tmp_path):
    from ktem.file_store import S3FileStore

    store = S3FileStore(
        endpoint=os.environ["GROVE_TEST_S3_ENDPOINT"],
        bucket=os.environ["GROVE_TEST_S3_BUCKET"],
        access_key_id=os.environ["GROVE_TEST_S3_ACCESS_KEY_ID"],
        secret_access_key=os.environ["GROVE_TEST_S3_SECRET_ACCESS_KEY"],
        region=os.environ.get("GROVE_TEST_S3_REGION", "us-east-1"),
        prefix=os.environ.get("GROVE_TEST_S3_PREFIX", "grove-test/"),
        path_style=os.environ.get("GROVE_TEST_S3_PATH_STYLE", "true").lower()
        not in ("0", "false", "no", "off"),
    )
    kb_id = f"test{uuid.uuid4().hex[:8]}"
    try:
        data = b"rustfs roundtrip \xe4\xb8\xad\xe6\x96\x87"
        key = store.upload_key(kb_id, "fid-1", "中文 文件.md")
        store.put_bytes(key, data)
        assert store.exists(key)
        assert store.get_bytes(key) == data
        dest = tmp_path / "downloaded.bin"
        store.get_file(key, dest)
        assert dest.read_bytes() == data
    finally:
        store.delete_prefix(store.kb_prefix(kb_id))
