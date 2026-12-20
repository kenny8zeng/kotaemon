"""The in-process worker for asynchronous knowledge-base lifecycle tasks.

Knowledge-base creation and deletion are accepted synchronously and finished by
a worker. The database is the queue: a row in ``ktem__index`` with
``grove_provisioning`` (or ``grove_deleting``) is a task, and clearing the flag
(or removing the row) is completion. That is why there is no job table and no
job id: ``state`` in ``KbDescriptor`` is the only progress signal, and a worker
restart simply picks up whatever flags remain.

``KbWorker`` runs in a background daemon thread inside the API process
(``GROVE_KB_WORKER`` disables it) and can be driven synchronously in tests via
:meth:`KbWorker.run_once` with an injected runner (``worker.runner``).
Provisioning and teardown themselves live in :class:`KbTaskRunner`; the
operations mirror what ``FileIndex.on_create`` / ``on_delete`` do, but they use
the API's configured database and storage paths rather than the UI process's
in-memory index objects.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Protocol

from .config import GroveApiSettings
from .errors import GroveError
from .index_store import (
    CONFIG_DELETING,
    CONFIG_PROVISIONING,
    SEMANTICA_INDEX_TYPE,
    IndexRow,
    delete_index_row,
    finish_provisioning,
    index_db_path,
    list_index_rows,
)

__all__ = ["KbTaskRunner", "KbTaskRunnerLike", "KbWorker"]

logger = logging.getLogger(__name__)


# --- paths / configuration helpers ---------------------------------------


def _flowsettings(name: str):
    try:
        from theflow.settings import settings as flowsettings
    except Exception:  # noqa: BLE001 - outside the app there is no settings module
        return None
    return getattr(flowsettings, name, None)


def _user_data_dir() -> Path:
    configured = _flowsettings("KH_USER_DATA_DIR")
    if configured:
        return Path(str(configured))
    app_data = _flowsettings("KH_APP_DATA_DIR") or "ktem_app_data"
    return Path(str(app_data)) / "user_data"


def _filestorage_base() -> Path:
    configured = _flowsettings("KH_FILESTORAGE_PATH")
    if configured:
        return Path(str(configured))
    return _user_data_dir() / "files"


def _semantica_base() -> Path:
    return _user_data_dir() / "semantica"


def _safe_kb_id(kb_id: str) -> str:
    if not kb_id.isalnum():
        raise GroveError("internal", f"refusing table operations for kb_id {kb_id!r}")
    return kb_id


# --- provisioning / teardown ---------------------------------------------


def _create_index_tables(row: IndexRow) -> None:
    """Create the per-index SQL tables ``FileIndex.on_create`` allocates.

    A fresh index has a source table, a relation ledger and a file-group table.
    The table shape matches ``ktem/index/file/index.py`` so the UI and the file
    endpoints can read the rows the API will later index into them.
    """
    kb_id = _safe_kb_id(str(row.kb_id))
    path = index_db_path()
    if not path.is_file():
        raise GroveError(
            "upstream_unavailable", f"index database unavailable at {path}"
        )
    private = bool(row.config.get("private", False))
    unique_clause = (
        "CONSTRAINT _name_user_uc UNIQUE (name, user)"
        if private
        else "name VARCHAR UNIQUE"
    )
    connection = sqlite3.connect(str(path), timeout=5)
    try:
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS index__{kb_id}__source ("
            "id VARCHAR NOT NULL PRIMARY KEY, "
            f"{unique_clause}, "
            "path VARCHAR, "
            "size INTEGER, "
            "date_created DATETIME, "
            "user VARCHAR, "
            "note JSON)"
        )
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS index__{kb_id}__index ("
            "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
            "source_id VARCHAR, "
            "target_id VARCHAR, "
            "relation_type VARCHAR, "
            "user VARCHAR)"
        )
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS index__{kb_id}__group ("
            "id VARCHAR NOT NULL PRIMARY KEY, "
            "date_created DATETIME, "
            "name VARCHAR, "
            "user VARCHAR, "
            "data JSON, "
            "CONSTRAINT _name_user_uc UNIQUE (name, user))"
        )
        connection.commit()
    except sqlite3.Error as exc:
        connection.rollback()
        raise GroveError(
            "upstream_unavailable",
            f"cannot create tables for kb {kb_id}: {exc}",
        ) from exc
    finally:
        connection.close()


def _drop_index_tables(kb_id: str) -> None:
    kb_id = _safe_kb_id(str(kb_id))
    path = index_db_path()
    if not path.is_file():
        return
    connection = sqlite3.connect(str(path), timeout=5)
    try:
        for suffix in ("source", "index", "group"):
            connection.execute(f"DROP TABLE IF EXISTS index__{kb_id}__{suffix}")
        connection.commit()
    except sqlite3.Error as exc:
        connection.rollback()
        raise GroveError(
            "upstream_unavailable",
            f"cannot drop tables for kb {kb_id}: {exc}",
        ) from exc
    finally:
        connection.close()


def _create_storage_dir(kb_id: str) -> None:
    (_filestorage_base() / f"index_{kb_id}").mkdir(parents=True, exist_ok=True)


def _remove_storage_dir(kb_id: str) -> None:
    shutil.rmtree(_filestorage_base() / f"index_{kb_id}", ignore_errors=True)


def _delete_file_records(kb_id: str) -> None:
    """Remove the API's ``grove__files`` rows for this kb (table optional)."""
    path = index_db_path()
    if not path.is_file():
        return
    connection = sqlite3.connect(str(path), timeout=5)
    try:
        connection.execute("DELETE FROM grove__files WHERE kb_id = ?", (str(kb_id),))
        connection.commit()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise GroveError(
                "upstream_unavailable",
                f"cannot delete file records for kb {kb_id}: {exc}",
            ) from exc
    except sqlite3.Error as exc:
        connection.rollback()
        raise GroveError(
            "upstream_unavailable",
            f"cannot delete file records for kb {kb_id}: {exc}",
        ) from exc
    finally:
        connection.close()


def _collection_names(row: IndexRow) -> list[str]:
    kb_id = str(row.kb_id)
    if row.is_semantica:
        return [f"kh_index_{kb_id}"]
    # A plain File Collection uses ``index_{id}`` in the app; the descriptor's
    # semantica-named collection is cleaned too so the deployment's configured
    # vector backend never keeps a stale leg for the removed kb.
    return [f"kh_index_{kb_id}", f"index_{kb_id}"]


def _delete_qdrant_collection(settings: GroveApiSettings, collection: str) -> None:
    if settings.vector_backend != "qdrant" or not settings.qdrant_url:
        return
    import requests

    headers = {"api-key": settings.qdrant_api_key} if settings.qdrant_api_key else {}
    url = f"{settings.qdrant_url.rstrip('/')}/collections/{collection}"
    try:
        response = requests.delete(url, timeout=10, headers=headers)
    except requests.RequestException as exc:
        raise GroveError(
            "upstream_unavailable",
            f"Qdrant unreachable at {settings.qdrant_url}: {exc}",
            retry_after_seconds=30,
        ) from exc
    if response.status_code in (200, 202, 204, 404):
        return
    raise GroveError(
        "upstream_unavailable",
        f"Qdrant answered HTTP {response.status_code} deleting {collection!r}",
        retry_after_seconds=30,
    )


def _delete_faiss_store(collection: str) -> None:
    base = _semantica_base()
    if not base.is_dir():
        return
    shutil.rmtree(base / collection, ignore_errors=True)
    for candidate in base.glob(f"{collection}--*"):
        shutil.rmtree(candidate, ignore_errors=True)


def _delete_graph(collection: str) -> None:
    """Best-effort graph-leg cleanup through the existing Semantica helper.

    Mirrors ``SemanticaFileIndex.on_delete``: graph cleanup failing must not
    leave the kb stuck in ``deleting`` forever, and the operation is idempotent
    on retry (there is simply no graph left).
    """
    graph_name = collection.split("--", 1)[0]
    try:
        from ktem.index.file.semantica.pipelines import (
            _delete_collection_graph,
            _evict_graph_store,
        )
    except Exception as exc:  # noqa: BLE001 - sidecar venv may be absent
        logger.warning("graph cleanup unavailable for %s: %s", graph_name, exc)
        return
    try:
        _delete_collection_graph(graph_name)
    except Exception as exc:  # noqa: BLE001 - cleanup must not block deletes
        _evict_graph_store(graph_name)
        logger.warning("graph cleanup skipped for %s: %s", graph_name, exc)


class KbTaskRunner:
    """The real work behind provisioning and teardown.

    Injectable into :class:`KbWorker` so tests can run the queue synchronously
    without Qdrant/FalkorDB or a filesystem layout.
    """

    def __init__(self, settings: GroveApiSettings):
        self.settings = settings

    def provision(self, row: IndexRow) -> None:
        _create_index_tables(row)
        _create_storage_dir(str(row.kb_id))

    def delete(self, row: IndexRow) -> None:
        kb_id = str(row.kb_id)
        _delete_file_records(kb_id)
        _drop_index_tables(kb_id)
        _remove_storage_dir(kb_id)
        for collection in _collection_names(row):
            if self.settings.vector_backend == "qdrant":
                _delete_qdrant_collection(self.settings, collection)
            elif self.settings.vector_backend == "faiss":
                _delete_faiss_store(collection)
            if row.index_type == SEMANTICA_INDEX_TYPE:
                _delete_graph(collection)


class KbTaskRunnerLike(Protocol):
    """What :class:`KbWorker` needs from a runner (real or test double)."""

    def provision(self, row: IndexRow) -> None: ...

    def delete(self, row: IndexRow) -> None: ...


class KbWorker:
    """Drains the lifecycle queue, on a daemon thread or on demand."""

    def __init__(
        self,
        settings: GroveApiSettings,
        runner: KbTaskRunnerLike | None = None,
        poll_seconds: float | None = None,
    ):
        self.settings = settings
        self.runner = runner or KbTaskRunner(settings)
        self.poll_seconds = float(
            poll_seconds if poll_seconds is not None else settings.kb_worker_poll_seconds
        )
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def wake(self) -> None:
        """Ask a running worker thread to poll now instead of on the timer."""
        self._wake.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="grove-kb-worker", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:  # noqa: BLE001 - the thread must survive a bad pass
                logger.exception("knowledge-base worker pass failed")
            self._wake.wait(self.poll_seconds)
            self._wake.clear()

    def _run_task(self, row: IndexRow, action, after) -> bool:
        try:
            action(row)
        except Exception as exc:  # noqa: BLE001 - leave the flag for a retry
            logger.warning(
                "knowledge-base task failed for kb %s (%s): %s",
                row.kb_id,
                getattr(action, "__name__", "task"),
                exc,
            )
            return False
        try:
            after(row.kb_id)
        except Exception:  # noqa: BLE001 - next pass will re-observe the row
            logger.exception("cannot record task completion for kb %s", row.kb_id)
            return False
        return True

    def run_once(self) -> int:
        """Process every pending row once; returns how many tasks succeeded.

        Teardown is checked before provisioning, matching the state priority
        (``deleting`` > ``provisioning``). Every operation is idempotent, so a
        failure part-way through just leaves the flag set for the next pass.
        """
        with self._lock:
            try:
                rows = list_index_rows()
            except GroveError as exc:
                logger.warning("knowledge-base worker cannot read rows: %s", exc)
                return 0
            completed = 0
            for row in rows:
                if bool(row.config.get(CONFIG_DELETING)):
                    if self._run_task(
                        row, self.runner.delete, delete_index_row
                    ):
                        completed += 1
                elif bool(row.config.get(CONFIG_PROVISIONING)) and self._run_task(
                    row, self.runner.provision, finish_provisioning
                ):
                    completed += 1
            return completed
