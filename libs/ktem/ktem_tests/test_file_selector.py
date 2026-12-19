"""Unit tests for the chat-page file selector.

The chat handler turns each index selector's (mode, selected, user_id) tuple
into the file ids a retriever may search. Two regressions lived here:

- the default mode was ``"disabled"``, which is not a Radio choice, so a fresh
  chat page searched nothing until the user clicked a mode;
- the selector cached the signed-in user id in its own state (initialised to a
  sentinel), while private indexes filter ``Source.user`` by the live chat
  user id. Passing a stale or missing cached id silently returned no files.

These tests pin the default mode, the live-user-id override, and that
``FileIndex.get_retriever_pipelines`` forwards the chat user id.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import Column, String, create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from ktem.index.file.index import FileIndex
from ktem.index.file.ui import FileSelector

Base = declarative_base()


class Source(Base):
    __tablename__ = "index__99__source"

    id = Column(String, primary_key=True)
    user = Column(String)


@pytest.fixture
def source_engine(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'selector.db'}")
    Base.metadata.create_all(engine)
    with sessionmaker(engine)() as session:
        session.add_all(
            [
                Source(id="f1", user="u1"),
                Source(id="f2", user="u1"),
                Source(id="f3", user="u2"),
            ]
        )
        session.commit()
    monkeypatch.setattr("ktem.index.file.ui.engine", engine)
    return engine


def _selector(*, user_id_value=None, private=True):
    app = SimpleNamespace(
        f_user_management=user_id_value is None,
        user_id=SimpleNamespace(value=user_id_value),
    )
    index = SimpleNamespace(
        id=99,
        config={"private": private},
        _resources={"Source": Source},
    )
    return FileSelector(app, index)


def test_default_selects_a_valid_radio_choice():
    selector = _selector(user_id_value="uuid-admin")

    mode, selected, user_id = selector.default()

    assert (mode, selected, user_id) == ("all", [], "uuid-admin")
    assert selector.mode.value == mode
    assert mode in [value for _, value in selector.mode.choices]


def test_default_uses_the_app_user_state():
    selector = _selector(user_id_value="default")

    assert selector.default() == ("all", [], "default")


def test_search_all_uses_live_user_id_over_stale_selector_state(source_engine):
    selector = _selector()

    selected = selector.get_selected_ids(["all", [], -1], user_id="u1")

    assert sorted(selected) == ["f1", "f2"]


def test_search_all_rejects_no_user_even_with_cached_id(source_engine):
    selector = _selector()

    assert selector.get_selected_ids(["all", [], "u1"], user_id=None) == []


def test_search_all_falls_back_to_cached_user_for_legacy_callers(source_engine):
    selector = _selector()

    assert sorted(selector.get_selected_ids(["all", [], "u1"])) == ["f1", "f2"]


def test_select_mode_returns_explicit_selection(source_engine):
    selector = _selector()

    assert selector.get_selected_ids(["select", ["f3"], "u1"], user_id="u1") == [
        "f3"
    ]


def test_disabled_mode_returns_nothing(source_engine):
    selector = _selector()

    assert selector.get_selected_ids(["disabled", [], "u1"], user_id="u1") == []


def test_public_index_search_all_does_not_filter_by_user(source_engine):
    selector = _selector(private=False)

    selected = selector.get_selected_ids(["all", [], "ignored"], user_id="u1")

    assert sorted(selected) == ["f1", "f2", "f3"]


class _RecordingSelector:
    def __init__(self):
        self.calls = []

    def get_selected_ids(self, components, user_id=None):
        self.calls.append((components, user_id))
        return ["f1"]


class _NoRetriever:
    @classmethod
    def get_pipeline(cls, user_settings, index_settings, selected):
        return None


def test_get_retriever_pipelines_forwards_live_chat_user_id():
    selector = _RecordingSelector()
    index = SimpleNamespace(
        id=99,
        config={},
        _selector_ui=selector,
        _retriever_pipeline_cls=[_NoRetriever],
    )

    retrievers = FileIndex.get_retriever_pipelines(
        index, {}, "live-user", ["all", [], "stale-user"]  # type: ignore[arg-type]
    )

    assert retrievers == []
    assert selector.calls == [(["all", [], "stale-user"], "live-user")]
