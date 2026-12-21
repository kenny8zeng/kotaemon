"""Cache eviction when a vector collection is deleted and its id is reused.

Regression for the "new kb, first upload 404" bug: the process-wide vector
store cache kept a client bound to the deleted Qdrant collection, so an index
id reused by a new kb wrote to a collection that no longer existed. Also
covers the console delete path clearing ``grove__files`` so an id-reusing kb
does not inherit phantom file rows.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

from ktem.index.file.semantica import pipelines


def _install_fake_factory(monkeypatch) -> list[SimpleNamespace]:
    built: list[SimpleNamespace] = []

    def _fake_construct(*, collection_name, dimension, embedder):
        store = SimpleNamespace(
            collection_name=collection_name, dimension=dimension, embedder=embedder
        )
        built.append(store)
        return store

    monkeypatch.setattr(pipelines, "vector_backend_name", lambda: "qdrant")
    monkeypatch.setattr(pipelines, "ensure_semantica_importable", lambda: True)
    monkeypatch.setattr(pipelines, "_build_embedder", lambda: (object(), 3))
    monkeypatch.setattr(pipelines, "_construct_vector_store", _fake_construct)
    monkeypatch.setattr(pipelines, "_semantica_stores", {})
    monkeypatch.setattr(pipelines, "_semantica_verified_stores", set())
    return built


def test_evict_vector_store_rebuilds_on_next_get(monkeypatch):
    built = _install_fake_factory(monkeypatch)

    first = pipelines._get_vector_store("kh_index_3")
    assert pipelines._get_vector_store("kh_index_3") is first

    pipelines._evict_vector_store("kh_index_3")

    second = pipelines._get_vector_store("kh_index_3")
    assert second is not first
    assert [store.collection_name for store in built] == [
        "kh_index_3",
        "kh_index_3",
    ]


def test_evict_vector_store_matches_collection_and_backend_suffixes(monkeypatch):
    _install_fake_factory(monkeypatch)
    other = object()
    pipelines._semantica_stores[("qdrant", "kh_index_2")] = other
    pipelines._semantica_stores[("qdrant", "kh_index_3")] = object()
    pipelines._semantica_stores[("faiss", "kh_index_3--api-bge")] = object()
    pipelines._semantica_verified_stores.update(
        {
            ("qdrant", "kh_index_2"),
            ("qdrant", "kh_index_3"),
            ("faiss", "kh_index_3--api-bge"),
        }
    )

    pipelines._evict_vector_store("kh_index_3")

    assert pipelines._semantica_stores == {("qdrant", "kh_index_2"): other}
    assert pipelines._semantica_verified_stores == {("qdrant", "kh_index_2")}


def test_evict_vector_store_from_suffixed_name_clears_base_too(monkeypatch):
    _install_fake_factory(monkeypatch)
    pipelines._semantica_stores[("faiss", "kh_index_3")] = object()
    pipelines._semantica_stores[("faiss", "kh_index_3--api-bge")] = object()

    pipelines._evict_vector_store("kh_index_3--api-bge")

    assert pipelines._semantica_stores == {}


def test_console_on_delete_evicts_store_and_clears_grove_files(
    tmp_path, monkeypatch
):
    from ktem.index.file import FileIndex
    from ktem.index.file.semantica import index as index_module
    from ktem.index.file.semantica.index import SemanticaFileIndex

    db = tmp_path / "sql.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE grove__files (file_id TEXT PRIMARY KEY, kb_id TEXT)")
    connection.execute("INSERT INTO grove__files VALUES ('stale-file', '3')")
    connection.execute("INSERT INTO grove__files VALUES ('other-kb-file', '2')")
    connection.commit()
    connection.close()
    monkeypatch.setenv("GROVE_INDEX_DB", str(db))

    evicted: list[str] = []
    monkeypatch.setattr(index_module, "vector_backend_name", lambda: "faiss")
    monkeypatch.setattr(
        index_module, "semantica_store_dir", lambda name: str(tmp_path / name)
    )
    monkeypatch.setattr(
        index_module, "_delete_collection_graph", lambda name: 0
    )
    monkeypatch.setattr(
        index_module, "_evict_vector_store", lambda name: evicted.append(name)
    )
    monkeypatch.setattr(FileIndex, "on_delete", lambda self: None)

    index = object.__new__(SemanticaFileIndex)
    index.id = 3
    index.on_delete()

    assert evicted == ["kh_index_3"]
    connection = sqlite3.connect(db)
    remaining = [
        row[0] for row in connection.execute("SELECT file_id FROM grove__files")
    ]
    connection.close()
    assert remaining == ["other-kb-file"]


def test_console_grove_file_cleanup_is_best_effort(monkeypatch):
    from ktem.index.file.semantica.index import _delete_grove_file_records

    def _boom(kb_id):
        raise RuntimeError("api package unavailable")

    monkeypatch.setattr("ktem.api.worker._delete_file_records", _boom)

    _delete_grove_file_records("3")
