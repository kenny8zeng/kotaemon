"""Default startup indices for the Grove deployment.

``IndexManager.on_application_startup`` creates every entry of
``settings.KH_INDICES`` whose name is missing from ``ktem__index``. File
Collection used to be one of them, so every restart resurrected a degraded
standard File Collection that Grove does not expose. These tests pin that the
default seed is only the Semantica Collection and that startup never builds a
File Collection.
"""

from __future__ import annotations

from theflow.settings import settings as flowsettings

from ktem.index.manager import IndexManager

FILE_INDEX_TYPE = "ktem.index.file.FileIndex"
SEMANTICA_INDEX_TYPE = "ktem.index.file.semantica.SemanticaFileIndex"


def test_default_kh_indices_only_seed_semantica_collection():
    assert [entry["name"] for entry in flowsettings.KH_INDICES] == [
        "Semantica Collection"
    ]
    assert [entry["index_type"] for entry in flowsettings.KH_INDICES] == [
        SEMANTICA_INDEX_TYPE
    ]
    assert all(entry["name"] != "File Collection" for entry in flowsettings.KH_INDICES)


def test_graphrag_collections_are_not_seeded_by_default():
    assert flowsettings.GRAPHRAG_INDICES == []


def test_file_index_type_remains_available_for_existing_kbs():
    assert FILE_INDEX_TYPE in flowsettings.KH_INDEX_TYPES


class _EmptyStartupSession:
    """Stand-in for ``sqlmodel.Session`` so startup does not touch the DB."""

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def exec(self, *args, **kwargs):
        return []


def test_startup_does_not_auto_build_file_collection(monkeypatch):
    manager = IndexManager(app=None)
    built: list[str] = []
    monkeypatch.setattr(manager, "load_index_types", lambda: None)
    monkeypatch.setattr(manager, "exists", lambda **kwargs: False)
    monkeypatch.setattr(
        manager, "build_index", lambda **kwargs: built.append(kwargs["name"])
    )
    monkeypatch.setattr("ktem.index.manager.Session", _EmptyStartupSession)

    manager.on_application_startup()

    assert built == ["Semantica Collection"]
    assert "File Collection" not in built
