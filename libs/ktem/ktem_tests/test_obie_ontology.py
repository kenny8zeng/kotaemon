"""Tests for the OBIE ontology panel plumbing.

Nothing here calls a real model: the network call is stubbed so the tests cover
prompt rendering, response parsing, validation and the settings plumbing, which
is where the mistakes actually live.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from ktem.index.file.semantica.obie.ontology import (
    DEFAULT_ONTOLOGY_PROMPT,
    SCENARIO_PLACEHOLDER,
    OntologyGenerationError,
    OntologyMissingScenario,
    build_ontology_prompt,
    generate_ontology,
    validate_ontology,
)

SCENARIO = "我们卖电动自行车，客服关心退货期限、保修范围和不同渠道的售后联系方式。"

#: A realistic generation result (trimmed from the live experiment in
#: tmp/grove-scenario/), including the awkward bits a model really produces.
GOOD_ONTOLOGY = {
    "name": "EbikeAfterSales",
    "base_uri": "https://example.org/ontology/",
    "classes": [
        {"name": "ProductModel", "label": "车型"},
        {"name": "Component", "label": "部件"},
        {"name": "ReturnPolicy", "label": "退货政策"},
        {"name": "WarrantyPolicy", "label": "保修政策"},
        {"name": "Channel", "label": "销售渠道"},
    ],
    "properties": [
        {
            "name": "governedBy",
            "domain": ["ProductModel"],
            "range": ["ReturnPolicy"],
            "label": "受退货政策约束",
        },
        {
            "name": "coveredBy",
            "domain": ["Component"],
            "range": ["WarrantyPolicy"],
            "label": "由保修政策覆盖",
        },
        {
            "name": "soldVia",
            "domain": ["ProductModel"],
            "range": ["Channel"],
            "label": "通过渠道销售",
        },
    ],
    "competency_questions": [
        "某个车型的电池保修多久？",
        "骑过的车还能退吗？",
    ],
}


# ---- prompt rendering ------------------------------------------------


def test_default_prompt_embeds_scenario():
    prompt = build_ontology_prompt(SCENARIO)
    assert SCENARIO in prompt
    assert SCENARIO_PLACEHOLDER not in prompt
    # The default prompt is a product surface: these two requirements are what
    # made the difference between "extracts nothing" and "extracts the domain".
    assert "全部问题域" in DEFAULT_ONTOLOGY_PROMPT
    assert "不要把属性或数值当成类" in DEFAULT_ONTOLOGY_PROMPT


def test_custom_prompt_with_placeholder_is_used_verbatim():
    custom = f"只输出 JSON。场景：{SCENARIO_PLACEHOLDER}"
    prompt = build_ontology_prompt(SCENARIO, custom)
    assert prompt.startswith("只输出 JSON")
    assert SCENARIO in prompt
    # The default template must not leak in when a custom prompt is supplied.
    assert "知识建模专家" not in prompt


def test_custom_prompt_without_placeholder_still_gets_scenario():
    prompt = build_ontology_prompt(SCENARIO, "自定义指令，没有占位符")
    assert "自定义指令，没有占位符" in prompt
    assert SCENARIO in prompt


def test_empty_scenario_is_rejected():
    with pytest.raises(OntologyMissingScenario):
        build_ontology_prompt("   ")


# ---- validation ------------------------------------------------------


def test_valid_ontology_has_no_issues():
    assert validate_ontology(GOOD_ONTOLOGY) == []


def test_undefined_class_in_range_is_reported():
    broken = json.loads(json.dumps(GOOD_ONTOLOGY))
    broken["properties"][0]["range"] = ["NoSuchClass"]
    issues = validate_ontology(broken)
    assert any("NoSuchClass" in issue for issue in issues)


def test_missing_domain_or_range_is_reported():
    broken = {"classes": [{"name": "A"}], "properties": [{"name": "rel"}]}
    issues = validate_ontology(broken)
    assert any("缺少 domain 或 range" in issue for issue in issues)


def test_ontology_without_classes_is_reported():
    issues = validate_ontology({"classes": [], "properties": []})
    assert any("没有任何类" in issue for issue in issues)


def test_invalid_json_string_is_reported():
    issues = validate_ontology("{not json")
    assert issues and "合法 JSON" in issues[0]


def test_missing_competency_questions_is_a_suggestion_not_an_error():
    no_cq = {k: v for k, v in GOOD_ONTOLOGY.items() if k != "competency_questions"}
    issues = validate_ontology(no_cq)
    assert len(issues) == 1
    assert "能力问题" in issues[0]


# ---- generation ------------------------------------------------------


def _fake_response_text(content: str, status: int = 200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = {"choices": [{"message": {"content": content}}]}
    response.text = content
    return response


def _fake_response(payload: dict, status: int = 200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = {
        "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]
    }
    response.text = json.dumps(payload)
    return response


@pytest.fixture(autouse=True)
def _endpoint_env(monkeypatch):
    monkeypatch.setenv("KH_GROVE_ONTOLOGY_API_BASE", "https://example.invalid/v1")
    monkeypatch.setenv("KH_GROVE_ONTOLOGY_API_KEY", "test-key")
    monkeypatch.setenv("KH_GROVE_ONTOLOGY_MODEL", "test-model")


def test_generate_parses_and_validates():
    with patch("requests.post", return_value=_fake_response(GOOD_ONTOLOGY)) as post:
        result = generate_ontology(SCENARIO)

    assert result.ok
    assert result.ontology["name"] == "EbikeAfterSales"
    assert result.competency_questions == GOOD_ONTOLOGY["competency_questions"]
    # The scenario must reach the model, not just the prompt template.
    sent = post.call_args.kwargs["json"]["messages"][0]["content"]
    assert SCENARIO in sent


def test_generate_strips_markdown_code_fence():
    fenced = "```json\n" + json.dumps(GOOD_ONTOLOGY, ensure_ascii=False) + "\n```"
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"choices": [{"message": {"content": fenced}}]}
    with patch("requests.post", return_value=response):
        result = generate_ontology(SCENARIO)
    assert result.ontology["name"] == "EbikeAfterSales"


def test_generate_reports_unparseable_output():
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"choices": [{"message": {"content": "抱歉，我无法完成"}}]}
    with patch("requests.post", return_value=response):
        with pytest.raises(OntologyGenerationError, match="没有返回可用"):
            generate_ontology(SCENARIO)


def test_generate_reports_http_error():
    response = MagicMock()
    response.status_code = 502
    response.text = "bad gateway"
    with patch("requests.post", return_value=response):
        with pytest.raises(OntologyGenerationError, match="502"):
            generate_ontology(SCENARIO)


def test_generate_requires_endpoint_configuration(monkeypatch):
    monkeypatch.delenv("KH_GROVE_ONTOLOGY_API_BASE", raising=False)
    monkeypatch.delenv("KH_GROVE_EMBEDDING_API_BASE", raising=False)
    with pytest.raises(OntologyGenerationError, match="缺少"):
        generate_ontology(SCENARIO)


def test_generation_issues_do_not_raise():
    """A usable-but-flawed ontology is a result, not an exception."""
    incomplete = {k: v for k, v in GOOD_ONTOLOGY.items() if k != "competency_questions"}
    with patch("requests.post", return_value=_fake_response(incomplete)):
        result = generate_ontology(SCENARIO)
    assert not result.ok
    assert any("能力问题" in issue for issue in result.issues)
    # Still returns the ontology so the operator can edit it in the UI.
    assert result.ontology["classes"]


# ---- settings plumbing ----------------------------------------------


def test_admin_settings_expose_graph_retrieval_switch_and_obie_keys():
    from ktem.index.file.semantica.index import SemanticaFileIndex

    settings = SemanticaFileIndex.get_admin_settings()

    switch = settings["graph_retrieval_enabled"]
    assert switch["value"] is False, "graph retrieval must default off"
    assert switch["component"] == "checkbox"
    assert "图检索" in switch["name"]
    assert "scripts/obie_extract_kb.py" in switch["info"]
    assert "不自动补图" in switch["info"]
    # The old key is a backward-compatible alias only; the UI exposes one switch.
    assert "obie_enabled" not in settings
    for key in ("obie_business_scenario", "obie_ontology_prompt", "obie_ontology"):
        assert settings[key]["component"] == "text"
        assert (
            settings[key]["metadata"]["lines"] >= 8
        ), f"{key} needs a multi-line box; it holds prose or JSON"


def test_render_setting_item_passes_lines_but_not_owned_kwargs():
    import gradio as gr
    from ktem.pages.settings import render_setting_item
    from ktem.settings import SettingItem

    item = SettingItem(
        name="业务场景说明",
        value="",
        component="text",
        metadata={"lines": 10, "label": "被篡改的标签", "interactive": False},
    )
    widget = render_setting_item(item, "")
    assert isinstance(widget, gr.Textbox)
    assert widget.lines == 10
    # Owned kwargs must survive a hostile metadata dict.
    assert widget.label == "业务场景说明"
    assert widget.interactive is True


# ---- response parsing (regressions from a real gateway) --------------


def test_parses_json_wrapped_in_prose():
    """The gateway under test appends Chinese commentary after the object."""
    payload = json.dumps(GOOD_ONTOLOGY, ensure_ascii=False)
    noisy = f"好的，下面是本体：\n{payload}\n\n以上符合所有硬性要求。"
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"choices": [{"message": {"content": noisy}}]}
    with patch("requests.post", return_value=response):
        result = generate_ontology(SCENARIO)
    assert result.ontology["name"] == "EbikeAfterSales"


def test_parses_json_with_raw_newlines_in_strings():
    """Models emit literal newlines inside string values; strict JSON rejects them."""
    raw = (
        '{"name": "X", "classes": [{"name": "A", "comment": "第一行\n第二行"}],'
        ' "properties": [{"name": "p", "domain": ["A"], "range": ["A"]}],'
        ' "competency_questions": ["q"]}'
    )
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"choices": [{"message": {"content": raw}}]}
    with patch("requests.post", return_value=response):
        result = generate_ontology(SCENARIO)
    assert result.ontology["classes"][0]["name"] == "A"


def test_no_json_at_all_retries_then_raises_with_actionable_message():
    """A non-JSON reply is retried once with a reminder before giving up."""
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {
        "choices": [{"message": {"content": "抱歉，我无法完成这个任务。"}}]
    }
    with patch("requests.post", return_value=response) as post:
        with pytest.raises(OntologyGenerationError, match="只输出 JSON"):
            generate_ontology(SCENARIO)
    assert post.call_count == 2, "should retry once with the JSON-only reminder"

    retry_prompt = post.call_args.kwargs["json"]["messages"][0]["content"]
    assert "上一次的输出不是合法 JSON" in retry_prompt


def test_retry_recovers_from_narration_inside_the_object():
    """The real failure: commentary spliced into the middle of the JSON.

    Simulates the gateway interleaving prose between properties, which destroys
    the grammar and cannot be repaired after the fact.
    """
    good = json.dumps(GOOD_ONTOLOGY, ensure_ascii=False)
    broken = good.replace('"properties": [', '"properties": [ 这符合所有硬性要求。', 1)
    responses = [
        _fake_response_text(broken),
        _fake_response(GOOD_ONTOLOGY),
    ]
    with patch("requests.post", side_effect=responses) as post:
        result = generate_ontology(SCENARIO)
    assert result.ok
    assert post.call_count == 2


def test_prose_braces_do_not_shadow_the_ontology():
    """Real failure: commentary with braces parsed as an empty ontology.

    The gateway wrote '以下 {本体} 符合要求' after the JSON. Taking the first
    decodable object returned an unrelated fragment, which then validated as
    "no classes" and looked like a modelling failure.
    """
    payload = json.dumps(GOOD_ONTOLOGY, ensure_ascii=False)
    noisy = f"好的：\n{payload}\n\n以上 {{本体}} 符合所有硬性要求。"
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"choices": [{"message": {"content": noisy}}]}
    with patch("requests.post", return_value=response):
        result = generate_ontology(SCENARIO)
    assert len(result.ontology["classes"]) == len(GOOD_ONTOLOGY["classes"])
    assert result.ok, result.issues
