"""Isolation guarantees of ``scripts/grove_selftest.py``.

The self-test must never share an index database, a kb id range or an S3
prefix with a running deployment. These tests pin the per-run isolation
environment, the id-sentinel, the app-path override, the shared-backend notice
and the S3 cleanup assertion without touching any real backend.
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from ktem.api import GroveApiSettings


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def selftest_module():
    script = _repo_root() / "scripts" / "grove_selftest.py"
    spec = importlib.util.spec_from_file_location("grove_selftest_under_test", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    cwd = os.getcwd()
    try:
        spec.loader.exec_module(module)
    finally:
        os.chdir(cwd)
    return module


@pytest.fixture
def restore_environ():
    saved = dict(os.environ)
    try:
        yield os.environ
    finally:
        os.environ.clear()
        os.environ.update(saved)


class _FakeS3Store:
    def __init__(self, keys: list[str]):
        self.keys = list(keys)
        self.deleted_prefixes: list[str] = []

    def delete_prefix(self, prefix: str) -> int:
        removed = [key for key in self.keys if key.startswith(prefix)]
        self.keys = [key for key in self.keys if not key.startswith(prefix)]
        self.deleted_prefixes.append(prefix)
        return len(removed)

    def list_keys(self, prefix: str = "") -> list[str]:
        return sorted(key for key in self.keys if key.startswith(prefix))


def test_session_env_isolates_index_db_and_overrides_s3_prefix(
    selftest_module: Any, tmp_path: Path, restore_environ: Any
) -> None:
    os.environ["GROVE_FILE_STORE"] = "s3"
    os.environ["GROVE_S3_PREFIX"] = "grove/"
    os.environ["GROVE_S3_ENDPOINT"] = "https://s3.example.test"
    os.environ["GROVE_S3_BUCKET"] = "test-grove"
    os.environ["GROVE_S3_REGION"] = "us-east-1"
    os.environ["GROVE_S3_PATH_STYLE"] = "true"
    os.environ["GROVE_VECTOR_BACKEND"] = "qdrant"
    os.environ["KH_SEMANTICA_QDRANT_URL"] = "http://10.1.1.9:16333"
    os.environ["KH_SEMANTICA_GRAPH_HOST"] = "10.1.1.9"
    workdir = tmp_path / "grove-selftest-run1"

    env = selftest_module.session_env(
        "grove_selftest_token", 1234, workdir=workdir, run_id="run1"
    )

    assert env["GROVE_INDEX_DB"] == str(workdir / "index.sqlite")
    assert os.environ["GROVE_INDEX_DB"] == str(workdir / "index.sqlite")
    assert env["GROVE_S3_PREFIX"] == "selftest/run1/"
    assert os.environ["GROVE_S3_PREFIX"] == "selftest/run1/"
    # The rest of the S3 configuration is inherited verbatim.
    assert env["GROVE_FILE_STORE"] == "s3"
    assert os.environ["GROVE_S3_ENDPOINT"] == "https://s3.example.test"
    assert os.environ["GROVE_S3_BUCKET"] == "test-grove"
    assert os.environ["GROVE_S3_REGION"] == "us-east-1"
    assert os.environ["GROVE_S3_PATH_STYLE"] == "true"


def test_session_env_local_mode_does_not_need_s3_prefix(
    selftest_module: Any, tmp_path: Path, restore_environ: Any
) -> None:
    os.environ["GROVE_FILE_STORE"] = "local"
    os.environ.pop("GROVE_S3_PREFIX", None)

    env = selftest_module.session_env(
        "grove_selftest_token", 1234, workdir=tmp_path / "run", run_id="local1"
    )

    assert env["GROVE_FILE_STORE"] == "local"
    assert "GROVE_S3_PREFIX" not in env
    assert env["GROVE_INDEX_DB"] == str(tmp_path / "run" / "index.sqlite")


def test_init_index_database_seeds_sentinel_so_new_ids_start_at_9001(
    selftest_module: Any, tmp_path: Path
) -> None:
    db_path = tmp_path / "index.sqlite"
    selftest_module.init_index_database(db_path)
    assert selftest_module.sentinel_row_present(db_path)
    assert selftest_module.SENTINEL_KB_ID == 9000
    assert selftest_module.MIN_SELFTEST_KB_ID == 9001

    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute(
            "INSERT INTO ktem__index (name, index_type, config) VALUES (?, ?, ?)",
            ("test-kb", "ktem.index.file.semantica.SemanticaFileIndex", "{}"),
        )
        row = connection.execute(
            "SELECT id FROM ktem__index WHERE name = ?", ("test-kb",)
        ).fetchone()
        connection.commit()
    finally:
        connection.close()

    assert row is not None and int(row[0]) == 9001
    assert selftest_module.is_selftest_kb_id(str(row[0]))
    assert not selftest_module.is_selftest_kb_id("3")
    assert not selftest_module.is_selftest_kb_id("not-an-id")

    selftest_module.remove_sentinel_row(db_path)
    assert not selftest_module.sentinel_row_present(db_path)


def test_isolate_app_paths_never_points_at_ktem_app_data(
    selftest_module: Any, tmp_path: Path
) -> None:
    from theflow.settings import settings as flowsettings

    names = (
        "KH_APP_DATA_DIR",
        "KH_USER_DATA_DIR",
        "KH_DATABASE",
        "KH_FILESTORAGE_PATH",
        "KH_MARKDOWN_OUTPUT_DIR",
        "KH_CHUNKS_OUTPUT_DIR",
        "KH_ZIP_OUTPUT_DIR",
        "KH_ZIP_INPUT_DIR",
        "KH_DOCSTORE",
        "KH_VECTORSTORE",
    )
    saved = {name: getattr(flowsettings, name) for name in names}
    workdir = tmp_path / "work"
    workdir.mkdir()
    try:
        db_path = selftest_module.isolate_app_paths(workdir)

        assert db_path == workdir / "index.sqlite"
        assert f"sqlite:///{db_path}" == flowsettings.KH_DATABASE
        assert Path(flowsettings.KH_APP_DATA_DIR) == workdir / "app_data"
        assert Path(flowsettings.KH_USER_DATA_DIR) == workdir / "user_data"
        assert Path(flowsettings.KH_FILESTORAGE_PATH) == workdir / "files"
        assert Path(flowsettings.KH_DOCSTORE["path"]) == (
            workdir / "user_data" / "docstore"
        )
        assert Path(flowsettings.KH_VECTORSTORE["path"]) == (
            workdir / "user_data" / "vectorstore"
        )
        for value in (
            flowsettings.KH_DATABASE,
            str(flowsettings.KH_USER_DATA_DIR),
            str(flowsettings.KH_FILESTORAGE_PATH),
        ):
            assert "ktem_app_data" not in str(value)
    finally:
        for name, value in saved.items():
            setattr(flowsettings, name, value)


def test_print_isolation_notice_names_external_shared_backends(
    selftest_module: Any, capsys: Any, tmp_path: Path
) -> None:
    settings = GroveApiSettings(
        api_key="test-key-not-a-real-secret-0123456789",
        vector_backend="qdrant",
        qdrant_url="http://10.1.1.9:16333",
        graph_host="10.1.1.9",
        graph_port=16379,
        file_store="s3",
        s3_endpoint="https://s3.aesiot.dev",
        s3_bucket="test-grove",
        s3_prefix="selftest/run1/",
        embedding_provider="api",
        embedding_model="test-model",
    )
    assert selftest_module.shared_backend_targets(settings) == [
        "qdrant=http://10.1.1.9:16333",
        "graph=10.1.1.9:16379",
        "s3=https://s3.aesiot.dev/test-grove",
    ]
    assert selftest_module.is_loopback_target("http://127.0.0.1:6333")
    assert selftest_module.is_loopback_target("localhost")
    assert not selftest_module.is_loopback_target("10.1.1.9")

    capsys.readouterr()
    selftest_module.print_isolation_notice(
        settings, tmp_path / "index.sqlite", "selftest/run1/"
    )
    output = capsys.readouterr().out

    assert (
        "running against external/shared backends "
        "(isolated by temp DB + id≥9001 + own S3 prefix)"
    ) in output
    assert "qdrant=http://10.1.1.9:16333" in output
    assert "graph=10.1.1.9:16379" in output
    assert "selftest/run1/" in output
    assert "kb ids >= 9001" in output


def test_cleanup_s3_prefix_deletes_only_selftest_prefix_and_asserts_zero(
    selftest_module: Any,
) -> None:
    checks = selftest_module.Checker()
    store = _FakeS3Store(
        ["selftest/run1/9001/files/x", "selftest/run2/y", "grove/1/files/keep"]
    )

    selftest_module.cleanup_s3_prefix(checks, "selftest/run1/", store=store)

    assert checks.failures == []
    assert store.deleted_prefixes == ["selftest/run1/"]
    assert "grove/1/files/keep" in store.keys
    assert "selftest/run2/y" in store.keys
    assert store.list_keys("selftest/run1/") == []


def test_cleanup_s3_prefix_refuses_non_selftest_prefix(
    selftest_module: Any,
) -> None:
    checks = selftest_module.Checker()
    store = _FakeS3Store(["grove/1/files/keep"])

    selftest_module.cleanup_s3_prefix(checks, "grove/", store=store)

    assert checks.failures
    assert store.deleted_prefixes == []
    assert store.keys == ["grove/1/files/keep"]
