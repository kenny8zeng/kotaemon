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
import uuid
from pathlib import Path
from typing import Any, Protocol

from ..file_store import FileStore, LocalFileStore, get_file_store, sha256_file, tmp_dir
from .config import GroveApiSettings
from .errors import GroveError
from .index_store import (
    CONFIG_DELETING,
    CONFIG_PROVISIONING,
    SEMANTICA_INDEX_TYPE,
    FileRecord,
    IndexRow,
    chunk_count_for_file,
    claim_pending_file,
    delete_index_row,
    fail_file_indexing,
    finish_file_indexing,
    finish_provisioning,
    index_db_path,
    list_index_rows,
    list_pending_files,
    load_index_row,
    now_iso,
    recover_interrupted_files,
)

__all__ = [
    "KbTaskRunner",
    "KbTaskRunnerLike",
    "KbWorker",
    "remove_file_bytes",
    "upload_dir",
    "upload_path",
    "remove_upload_dir",
]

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


def _safe_file_id(file_id: str) -> str:
    if not file_id or not all(ch.isalnum() or ch in "-_" for ch in file_id):
        raise GroveError(
            "internal", f"refusing path operations for file_id {file_id!r}"
        )
    return file_id


def upload_dir(kb_id: str, file_id: str) -> Path:
    """Directory holding one upload's original bytes before/after indexing."""
    return (
        _filestorage_base()
        / f"index_{_safe_kb_id(str(kb_id))}"
        / "uploads"
        / _safe_file_id(str(file_id))
    )


def upload_path(kb_id: str, file_id: str, file_name: str) -> Path:
    """Stored upload path; the basename is the original filename so the
    indexing pipeline records ``Source.name``/chunk metadata with that name."""
    safe_name = Path(str(file_name).replace("\\", "/")).name
    if not safe_name or safe_name in (".", ".."):
        raise GroveError("internal", f"refusing upload path for {file_name!r}")
    return upload_dir(kb_id, file_id) / safe_name


def remove_upload_dir(kb_id: str, file_id: str) -> None:
    shutil.rmtree(upload_dir(kb_id, file_id), ignore_errors=True)


def _resolve_file_sha(kb_id: str, file_record: FileRecord) -> str | None:
    """The SHA-256 of a file's canonical object, from the row or its source."""
    if file_record.sha256:
        return str(file_record.sha256)
    path = index_db_path()
    if not path.is_file():
        return None
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        table = f"index__{_safe_kb_id(str(kb_id))}__source"
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if exists is None:
            return None
        row = connection.execute(
            f"SELECT path FROM {table} WHERE id = ?",  # noqa: S608
            (str(file_record.file_id),),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    if row is None or row[0] in (None, ""):
        return None
    return str(row[0])


def _canonical_still_referenced(kb_id: str, sha256: str, exclude_file_id: str) -> bool:
    """Whether another source row of the kb still points at this canonical."""
    path = index_db_path()
    if not path.is_file():
        return False
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        table = f"index__{_safe_kb_id(str(kb_id))}__source"
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if exists is None:
            return False
        rows = connection.execute(
            f"SELECT id FROM {table} WHERE path = ?",  # noqa: S608
            (sha256,),
        ).fetchall()
        return any(str(row[0]) != str(exclude_file_id) for row in rows)
    except sqlite3.Error:
        # Conservative: an unreadable ledger must not delete a live original.
        return True
    finally:
        connection.close()


def _remove_file_bytes_with(
    store: FileStore,
    kb_id: str,
    file_record: FileRecord,
    sha256: str | None = None,
) -> None:
    """Drop one upload's bytes and its canonical original when unreferenced."""
    sha = sha256 if sha256 is not None else _resolve_file_sha(kb_id, file_record)
    store.delete_prefix(store.upload_prefix(kb_id, file_record.file_id))
    if store.mode != "s3" or not sha:
        return
    if not _canonical_still_referenced(kb_id, sha, file_record.file_id):
        store.delete(store.canonical_key(kb_id, sha))


def remove_file_bytes(kb_id: str, file_record: FileRecord) -> None:
    """Delete one file's stored bytes through the deployment's file store."""
    _remove_file_bytes_with(get_file_store(), kb_id, file_record)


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


def _evict_vector_store_cache(collection: str) -> None:
    """Best-effort eviction of the cached semantica vector store for a collection.

    The process-wide store cache holds a client bound to one collection (e.g.
    a Qdrant collection name). After deleting the collection -- and before a
    new kb reuses its id -- the stale client must go, or the first write
    404s against a collection that no longer exists.
    """
    collection_name = collection.split("--", 1)[0]
    try:
        from ktem.index.file.semantica.pipelines import _evict_vector_store
    except Exception as exc:  # noqa: BLE001 - import may be unavailable
        logger.warning(
            "vector store cache unavailable for %s: %s", collection_name, exc
        )
        return
    try:
        _evict_vector_store(collection_name)
    except Exception as exc:  # noqa: BLE001 - cleanup must not block lifecycle
        logger.warning(
            "vector store cache eviction skipped for %s: %s", collection_name, exc
        )


def _has_index_artifacts(row: IndexRow, file_id: str) -> bool:
    """Whether the kb's source/relation ledger still holds rows for this file."""
    kb_id = _safe_kb_id(str(row.kb_id))
    path = index_db_path()
    if not path.is_file():
        return False
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        for table, column in (
            (f"index__{kb_id}__source", "id"),
            (f"index__{kb_id}__index", "source_id"),
        ):
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            if exists is None:
                continue
            row_found = connection.execute(
                f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1",  # noqa: S608
                (file_id,),
            ).fetchone()
            if row_found is not None:
                return True
    except sqlite3.Error:
        return False
    finally:
        connection.close()
    return False


def _source_ledger_name(session: Any, source_cls: Any, file_record: FileRecord) -> str:
    """A ``Source.name`` no other row of this kb already holds.

    The source table's ``name`` is UNIQUE, while the contract treats a repeated
    upload of the same filename (or the same bytes) as its own file. The first
    upload keeps the plain filename -- what the console lists and citations
    show -- and a later one gets the api ``file_id`` appended so the row stays
    traceable to the upload that owns it. The contract's ``file_name`` is
    unaffected: it lives in ``grove__files`` and in the chunk metadata.
    """
    file_name = str(file_record.file_name)
    file_id = str(file_record.file_id)

    def taken(candidate: str) -> bool:
        return (
            session.query(source_cls.id).filter(source_cls.name == candidate).first()
            is not None
        )

    for candidate in (file_name, f"{file_name} ({file_id[:8]})"):
        if not taken(candidate):
            return candidate
    # A row already holds both forms (a UI upload of a file literally named
    # like the variant). The full file_id is unique, so only a second copy of
    # the same upload can still collide and a counter resolves that.
    candidate = f"{file_name} ({file_id})"
    counter = 1
    while taken(candidate):
        counter += 1
        candidate = f"{file_name} ({file_id}-{counter})"
    return candidate


class KbTaskRunner:
    """The real work behind provisioning, teardown and file indexing.

    Injectable into :class:`KbWorker` so tests can run the queue synchronously
    without Qdrant/FalkorDB or a filesystem layout.
    """

    def __init__(self, settings: GroveApiSettings, file_store: FileStore | None = None):
        self.settings = settings
        self._file_store = file_store

    def _runner_store(self) -> FileStore:
        return self._file_store if self._file_store is not None else get_file_store()

    def _pipeline_store(self, pipeline: Any) -> FileStore:
        """The store to write canonical originals through while indexing.

        In local mode the pipeline's own ``FSPath`` (``.../index_{id}``) is the
        legacy root, so the canonical lands exactly where it used to; in s3
        mode the deployment store is authoritative and ``FSPath`` is unused.
        """
        store = self._runner_store()
        fs_path = getattr(pipeline, "FSPath", None)
        if store.mode == "local" and fs_path is not None:
            return LocalFileStore(base=Path(str(fs_path)).parent)
        return store

    def provision(self, row: IndexRow) -> None:
        kb_id = str(row.kb_id)
        # A new kb may reuse a deleted kb's id: drop any leftover file rows
        # and cached vector-store client bound to the old collection first.
        _delete_file_records(kb_id)
        for collection in _collection_names(row):
            _evict_vector_store_cache(collection)
        _create_index_tables(row)
        if self._runner_store().mode == "local":
            _create_storage_dir(kb_id)

    def delete(self, row: IndexRow) -> None:
        kb_id = str(row.kb_id)
        _delete_file_records(kb_id)
        _drop_index_tables(kb_id)
        store = self._runner_store()
        if store.mode == "s3":
            store.delete_prefix(store.kb_prefix(kb_id))
        else:
            _remove_storage_dir(kb_id)
        for collection in _collection_names(row):
            if self.settings.vector_backend == "qdrant":
                _delete_qdrant_collection(self.settings, collection)
            elif self.settings.vector_backend == "faiss":
                _delete_faiss_store(collection)
            if row.index_type == SEMANTICA_INDEX_TYPE:
                _delete_graph(collection)
            _evict_vector_store_cache(collection)

    def _build_index(self, row: IndexRow):
        """Build the kb's index object from DB config, independent of the UI."""
        kb_id = str(row.kb_id)
        # ktem__index.id is an integer primary key, so the index id is that int.
        index_id = int(kb_id)
        if row.is_semantica:
            from ktem.index.file.semantica import SemanticaFileIndex as index_cls
        else:
            from ktem.index.file import FileIndex as index_cls
        index = index_cls(app=None, id=index_id, name=row.name, config=dict(row.config))
        index.on_start()
        return index

    def _indexing_pipeline(self, row: IndexRow):
        """The kb's indexing pipeline; the API has no numeric UI user."""
        index = self._build_index(row)
        return index, index.get_indexing_pipeline({}, None)

    def _store_uploaded_source(
        self, pipeline: Any, file_record: FileRecord, path: Path
    ) -> None:
        """Record the Source row under the API's file_id and copy the bytes.

        ``IndexPipeline.stream`` would allocate its own uuid and dedupe by
        filename; the API's file_id is the identity returned at upload and used
        by ``file_ids`` filters, so the row is created explicitly with it and
        the contract's "same filename is a new file" rule is honoured by giving
        a repeated upload its own ledger name.
        """
        from ktem.db.models import engine
        from sqlalchemy.orm import Session

        file_hash = sha256_file(path)
        store = self._pipeline_store(pipeline)
        store.put_file(store.canonical_key(str(file_record.kb_id), file_hash), path)
        with Session(engine) as session:
            source = pipeline.Source(
                id=file_record.file_id,
                name=_source_ledger_name(session, pipeline.Source, file_record),
                path=file_hash,
                size=file_record.size_bytes or path.stat().st_size,
                user="",
            )
            session.add(source)
            session.commit()

    def _delete_indexed_artifacts(self, row: IndexRow, file_record: FileRecord) -> None:
        """Clean source/index rows, docstore and vector/graph legs for a file."""
        if not _has_index_artifacts(row, file_record.file_id):
            return
        _, doc_pipeline = self._indexing_pipeline(row)
        per_file = doc_pipeline.route(Path(file_record.file_name or "file.txt"))
        per_file.delete_file(file_record.file_id)

    def index_file(self, row: IndexRow, file_record: FileRecord) -> int:
        """Parse, chunk, embed and write one uploaded file; returns chunk count.

        The upload is fetched into a temp file (the loader needs a real path
        with the original filename/suffix), indexed, copied to the canonical
        object and only then dropped from ``uploads/``. A failed run keeps the
        upload for inspection; the temp file is always removed.
        """
        kb_id = str(row.kb_id)
        store = self._runner_store()
        upload_key = store.upload_key(kb_id, file_record.file_id, file_record.file_name)
        if not store.exists(upload_key):
            raise GroveError(
                "internal",
                f"uploaded file for {file_record.file_id} is missing at "
                f"{upload_key}",
            )
        work_dir = tmp_dir() / f"index-{uuid.uuid4().hex}"
        basename = Path(
            str(file_record.file_name or "file.txt").replace("\\", "/")
        ).name
        if not basename or basename in (".", ".."):
            basename = "file.txt"
        path = work_dir / basename
        try:
            work_dir.mkdir(parents=True, exist_ok=False)
            store.get_file(upload_key, path)
            index = self._build_index(row)
            doc_pipeline = index.get_indexing_pipeline({}, None)
            if _has_index_artifacts(row, file_record.file_id):
                # An interrupted earlier run may have written partial legs; clean
                # them before indexing again.
                per_file = doc_pipeline.route(Path(file_record.file_name or "file.txt"))
                per_file.delete_file(file_record.file_id)
            self._store_uploaded_source(doc_pipeline, file_record, path)
            per_file = doc_pipeline.route(path)
            from llama_index.core.readers.file.base import default_file_metadata_func

            extra_info = default_file_metadata_func(str(path))
            extra_info["file_id"] = file_record.file_id
            extra_info["collection_name"] = (
                getattr(per_file, "collection_name", "") or ""
            )
            docs = per_file.loader.load_data(path, extra_info=extra_info)
            chunk_stream = per_file.handle_docs(
                docs, file_record.file_id, file_record.file_name
            )
            while True:
                try:
                    next(chunk_stream)
                except StopIteration:
                    break
            per_file.finish(file_record.file_id, path)
            chunk_count = chunk_count_for_file(kb_id, file_record.file_id)
            store.delete(upload_key)
            return chunk_count
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def delete_file(self, row: IndexRow, file_record: FileRecord) -> None:
        """Synchronously remove one file's indexed legs and stored bytes."""
        kb_id = str(row.kb_id)
        sha = _resolve_file_sha(kb_id, file_record)
        self._delete_indexed_artifacts(row, file_record)
        _remove_file_bytes_with(self._runner_store(), kb_id, file_record, sha)


class KbTaskRunnerLike(Protocol):
    """What :class:`KbWorker` needs from a runner (real or test double)."""

    def provision(self, row: IndexRow) -> None:
        ...

    def delete(self, row: IndexRow) -> None:
        ...

    def index_file(self, row: IndexRow, file_record: FileRecord) -> int:
        ...

    def delete_file(self, row: IndexRow, file_record: FileRecord) -> None:
        ...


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
            poll_seconds
            if poll_seconds is not None
            else settings.kb_worker_poll_seconds
        )
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._recovered = False
        self._kb_locks_guard = threading.Lock()
        self._kb_locks: dict[str, Any] = {}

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

    def _kb_lock(self, kb_id: str) -> Any:
        with self._kb_locks_guard:
            lock = self._kb_locks.get(kb_id)
            if lock is None:
                lock = threading.Lock()
                self._kb_locks[kb_id] = lock
            return lock

    def _recover_interrupted_files(self) -> None:
        """Restart recovery: rows left in ``indexing`` go back to ``pending``.

        Chosen over marking them failed: a restart is a process fact, not a
        verdict on the document, so the pending queue simply re-claims them
        (which is safe because the runner cleans partial legs first).
        """
        try:
            reset = recover_interrupted_files(now_iso())
        except Exception as exc:  # noqa: BLE001 - never kill the worker loop
            logger.warning("cannot recover interrupted file indexing: %s", exc)
            return
        if reset:
            logger.warning("re-queued %d file(s) interrupted while indexing", reset)

    def _drain_file_queue(self) -> int:
        """Claim and index pending files, one at a time per knowledge base."""
        try:
            pending = list_pending_files()
        except GroveError as exc:
            logger.warning("file worker cannot read pending rows: %s", exc)
            return 0
        completed = 0
        for pending_file in pending:
            kb_id = str(pending_file.kb_id)
            with self._kb_lock(kb_id):
                try:
                    row = load_index_row(kb_id)
                except GroveError as exc:
                    logger.warning("file worker cannot load kb %s: %s", kb_id, exc)
                    continue
                if row is None or bool(row.config.get(CONFIG_DELETING)):
                    continue
                claimed = claim_pending_file(pending_file.file_id, now_iso())
                if claimed is None:
                    continue
                try:
                    chunk_count = self.runner.index_file(row, claimed)
                except Exception as exc:  # noqa: BLE001 - terminal for this upload
                    reason = (str(exc) or repr(exc))[:1000]
                    logger.warning(
                        "file indexing failed for %s (kb %s): %s",
                        claimed.file_id,
                        kb_id,
                        reason,
                    )
                    try:
                        fail_file_indexing(
                            claimed.file_id,
                            status_reason=reason,
                            updated_at=now_iso(),
                        )
                    except Exception:  # noqa: BLE001 - worker loop must survive
                        logger.exception("cannot mark file %s failed", claimed.file_id)
                    continue
                try:
                    recorded = finish_file_indexing(
                        claimed.file_id,
                        chunk_count=int(chunk_count),
                        indexed_at=now_iso(),
                        updated_at=now_iso(),
                    )
                except Exception:  # noqa: BLE001 - worker loop must survive
                    logger.exception(
                        "cannot record completion for file %s", claimed.file_id
                    )
                    continue
                if not recorded:
                    # The file was deleted while indexing (cancel): clean up the
                    # legs the run just wrote so nothing is left unreachable.
                    try:
                        self.runner.delete_file(row, claimed)
                    except Exception as exc:  # noqa: BLE001 - best effort
                        logger.warning(
                            "cleanup after cancelled indexing failed for %s: %s",
                            claimed.file_id,
                            exc,
                        )
                    continue
                completed += 1
        return completed

    def run_once(self) -> int:
        """Process every pending row once; returns how many tasks succeeded.

        Teardown is checked before provisioning, matching the state priority
        (``deleting`` > ``provisioning``). Every operation is idempotent, so a
        failure part-way through just leaves the flag set for the next pass.
        """
        with self._lock:
            if not self._recovered:
                self._recovered = True
                self._recover_interrupted_files()
            try:
                rows = list_index_rows()
            except GroveError as exc:
                logger.warning("knowledge-base worker cannot read rows: %s", exc)
                return 0
            completed = 0
            for row in rows:
                if bool(row.config.get(CONFIG_DELETING)):
                    if self._run_task(row, self.runner.delete, delete_index_row):
                        completed += 1
                elif bool(row.config.get(CONFIG_PROVISIONING)) and self._run_task(
                    row, self.runner.provision, finish_provisioning
                ):
                    completed += 1
            completed += self._drain_file_queue()
            return completed
