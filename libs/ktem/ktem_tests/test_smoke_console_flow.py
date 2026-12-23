"""Unit tests for ``scripts/smoke_console_flow.py`` helpers.

The smoke script itself talks to a live console and API; these tests cover the
pure parsing/mapping pieces that are easy to get wrong: Gradio's SSE framing,
the ``list_indices`` DataFrame payload, mapping an index tab name to its
``index_fn`` dependency, and the create_index spec.
"""

from __future__ import annotations

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml


def _smoke_module():
    path = Path(__file__).resolve().parents[3] / "scripts" / "smoke_console_flow.py"
    return SimpleNamespace(**runpy.run_path(str(path)))


def _config():
    return {
        "components": [
            {
                "id": 1,
                "type": "tabitem",
                "props": {"name": "tab", "label": "Welcome"},
            },
            {
                "id": 10,
                "type": "tabitem",
                "props": {"name": "tab", "label": "Alpha"},
            },
            {"id": 11, "type": "file", "props": {"name": "file", "label": None}},
            {
                "id": 12,
                "type": "textbox",
                "props": {"name": "textbox", "label": "Input web URLs"},
            },
            {
                "id": 20,
                "type": "tabitem",
                "props": {"name": "tab", "label": "Beta"},
            },
            {"id": 21, "type": "file", "props": {"name": "file", "label": None}},
            {
                "id": 30,
                "type": "tabitem",
                "props": {"name": "tab", "label": "Resources"},
            },
        ],
        "layout": {
            "id": 0,
            "children": [
                {"id": 1},
                {"id": 10, "children": [{"id": 11}, {"id": 12}]},
                {"id": 20, "children": [{"id": 21}]},
                {"id": 30},
            ],
        },
        "dependencies": [
            {"id": 0, "api_name": "load", "inputs": [], "outputs": []},
            {"id": 1, "api_name": "index_fn", "inputs": [11, 12, 13, 0, 1]},
            {"id": 2, "api_name": "index_fn_1", "inputs": [21, 22, 13, 0, 1]},
            {"id": 3, "api_name": "delete_index", "inputs": [5]},
        ],
    }


def test_find_index_fn_matches_the_tab_by_name_not_by_suffix():
    smoke = _smoke_module()
    config = _config()

    assert smoke.find_index_fn(config, "Alpha") == (1, "index_fn")
    assert smoke.find_index_fn(config, "Beta") == (2, "index_fn_1")


def test_find_index_fn_rejects_an_unloaded_index():
    smoke = _smoke_module()

    with pytest.raises(smoke.SmokeError, match="no index_fn handler"):
        smoke.find_index_fn(_config(), "smoke-console-20261219")


def test_iter_sse_events_handles_named_and_unnamed_frames():
    smoke = _smoke_module()
    named = [
        ": keep-alive",
        "event: heartbeat",
        "data: null",
        "",
        "event: complete",
        "data: [-1]",
        "",
    ]
    assert list(smoke.iter_sse_events(smoke._LineResponse(named))) == [
        ("heartbeat", "null"),
        ("complete", "[-1]"),
    ]

    unnamed = [
        'data: {"msg": "process_completed", "success": true}',
        "",
    ]
    assert list(smoke.iter_sse_events(smoke._LineResponse(unnamed))) == [
        ("message", '{"msg": "process_completed", "success": true}'),
    ]


def test_parse_index_table_reads_dataframe_payload():
    smoke = _smoke_module()
    payload = [
        {
            "headers": ["id", "name", "index type"],
            "data": [
                [2, "Semantica Collection", "SemanticaFileIndex"],
                ["-", "-", "-"],
            ],
            "metadata": None,
        }
    ]

    assert smoke.parse_index_table(payload) == [(2, "Semantica Collection")]
    assert smoke.parse_index_table([]) == []
    assert smoke.parse_index_table(None) == []


def test_build_spec_contains_the_semantica_console_keys():
    smoke = _smoke_module()
    spec = yaml.safe_load(smoke.build_spec())

    assert list(spec) == [
        "supported_file_types",
        "max_file_size",
        "max_number_of_files",
        "private",
        "chunk_size",
        "chunk_overlap",
        "graph_retrieval_enabled",
        "obie_business_scenario",
        "obie_ontology_prompt",
        "obie_ontology",
    ]
    assert spec["supported_file_types"] == ".md, .txt"
    assert spec["private"] is False
    assert spec["graph_retrieval_enabled"] is False


def test_validate_index_result_rejects_failed_output():
    smoke = _smoke_module()

    assert "✅ | doc.md" in smoke.validate_index_result(
        ["✅ | doc.md", "Finished indexing doc.md"], "doc.md"
    )
    with pytest.raises(smoke.SmokeError, match="did not report success"):
        smoke.validate_index_result(["❌ | doc.md: parse error"], "doc.md")
    with pytest.raises(smoke.SmokeError, match="did not report success"):
        smoke.validate_index_result([None, "Error: boom"], "doc.md")


def test_compute_baseline_ids_excludes_smoke_index_in_resume_mode():
    smoke = _smoke_module()

    assert smoke.compute_baseline_ids(["2", "3"], "3") == ["2"]
    assert smoke.compute_baseline_ids(["2", "3"], None) == ["2", "3"]


def test_verify_cleanup_passes_when_baseline_remains_and_smoke_index_is_gone():
    smoke = _smoke_module()

    smoke.verify_cleanup(["2"], "3", ["2"])
    smoke.verify_cleanup(["2"], "3", ["2", "4"])

    with pytest.raises(smoke.SmokeError, match="missing baseline"):
        smoke.verify_cleanup(["2"], "3", [])
    with pytest.raises(smoke.SmokeError, match="still lists deleted index"):
        smoke.verify_cleanup(["2"], "3", ["2", "3"])


def test_keep_skips_cleanup_and_verification(tmp_path, monkeypatch):
    smoke = _smoke_module()
    doc = tmp_path / "doc.md"
    doc.write_text("hello")
    module_globals = smoke.main.__globals__

    class FakeApi:
        def __init__(self, base_url, api_key, timeout):
            pass

        def list_kbs(self):
            return [{"kb_id": "2"}, {"kb_id": "3"}]

    def fail_cleanup(*args, **kwargs):
        raise AssertionError("cleanup_index must not be called with --keep")

    monkeypatch.setitem(module_globals, "ApiClient", FakeApi)
    monkeypatch.setitem(module_globals, "get_console_config", lambda *a, **k: {})
    monkeypatch.setitem(
        module_globals, "find_index_fn", lambda *a, **k: (1, "index_fn")
    )
    monkeypatch.setitem(
        module_globals, "upload_document", lambda *a, **k: ["uploaded/doc.md"]
    )
    monkeypatch.setitem(
        module_globals,
        "index_uploaded_file",
        lambda *a, **k: ["✅ | doc.md"],
    )
    monkeypatch.setitem(
        module_globals,
        "wait_for_vectors",
        lambda *a, **k: {"name": "smoke", "vectors": {"point_count": 1}},
    )
    monkeypatch.setitem(
        module_globals,
        "verify_chat",
        lambda *a, **k: {"answer": "ok", "citations": [{"file_name": "doc.md"}]},
    )
    monkeypatch.setitem(module_globals, "cleanup_index", fail_cleanup)

    assert (
        smoke.main(
            [
                "--console-url",
                "http://console",
                "--api-url",
                "http://api",
                "--api-key",
                "token",
                "--doc",
                str(doc),
                "--kb-name",
                "smoke",
                "--kb-id",
                "3",
                "--keep",
            ]
        )
        == smoke.EXIT_OK
    )
