"""Tests for the Semantica ontology adoption in the OBIE ontology panel.

Two layers:

* stubbed Semantica symbols (``_semantica_attr`` monkeypatched) prove the
  wiring, the error/warning split and the adapter without needing the sidecar
  venv at all;
* tests marked ``needs_semantica`` run against the real 0.7.0 APIs and are
  skipped when the sidecar is not installed.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from ktem.index.file.semantica.obie.ontology import (
    OntologyValidationReport,
    generate_ontology,
    normalize_ontology_names,
    ontology_to_owl,
    ontology_to_shacl,
    to_semantica_ontology,
    validate_ontology,
    validate_ontology_report,
)

SCENARIO = "我们卖电动自行车，客服关心退货期限、保修范围和不同渠道的售后联系方式。"

#: Stored-format ontology that mimics the production kb2/kb3 shape without
#: copying their content: object properties with a fixed-verb name, a class
#: ending in "s" (Semantica calls that plural) and Chinese competency questions.
LEGACY_ONTOLOGY = {
    "name": "StoreAfterSales",
    "base_uri": "https://example.org/ontology/store/",
    "classes": [
        {"name": "Product", "label": "商品", "comment": "在售商品"},
        {"name": "Policy", "label": "政策", "comment": "售后条款"},
        {"name": "Channel", "label": "渠道", "comment": "销售渠道"},
        {"name": "StockStatus", "label": "库存状态", "comment": "是否有货"},
    ],
    "properties": [
        {
            "name": "governedBy",
            "domain": ["Product"],
            "range": ["Policy"],
            "label": "受政策约束",
        },
        {
            "name": "soldVia",
            "domain": ["Product"],
            "range": ["Channel"],
            "label": "通过渠道销售",
        },
        {
            "name": "hasStockStatus",
            "domain": ["Product"],
            "range": ["StockStatus"],
            "label": "有库存状态",
        },
    ],
    "competency_questions": ["退货期限是多久？", "哪些渠道可以买？"],
}


def _semantica_available() -> bool:
    try:
        from ktem.index.file.semantica.syspath import ensure_semantica_importable

        if not ensure_semantica_importable():
            return False
        import importlib

        importlib.import_module("semantica.ontology.quality_gate")
        return True
    except Exception:  # noqa: BLE001 - any failure means "not installed"
        return False


needs_semantica = pytest.mark.skipif(
    not _semantica_available(), reason="semantica sidecar venv not installed"
)


# ---- adapter (pure, no semantica needed) -----------------------------


def test_adapter_adds_type_and_uri_without_mutating_storage():
    original = json.loads(json.dumps(LEGACY_ONTOLOGY))
    adapted = to_semantica_ontology(LEGACY_ONTOLOGY)

    assert original == LEGACY_ONTOLOGY, "storage shape must never be mutated"
    assert adapted["uri"] == LEGACY_ONTOLOGY["base_uri"]
    assert "type" not in LEGACY_ONTOLOGY["properties"][0]
    types = {prop["name"]: prop["type"] for prop in adapted["properties"]}
    assert types == {
        "governedBy": "object",
        "soldVia": "object",
        "hasStockStatus": "object",
    }
    assert all(
        prop["uri"].startswith(LEGACY_ONTOLOGY["base_uri"])
        for prop in adapted["properties"]
    )
    assert all(
        cls["uri"].startswith(LEGACY_ONTOLOGY["base_uri"]) for cls in adapted["classes"]
    )


def test_adapter_marks_literal_ranges_as_data_properties():
    ontology = {
        "classes": [{"name": "Product"}],
        "properties": [
            {"name": "hasTitle", "domain": ["Product"], "range": ["xsd:string"]},
            {"name": "hasPrice", "domain": ["Product"], "range": ["decimal"]},
            {"name": "governedBy", "domain": ["Product"], "range": ["Product"]},
        ],
    }
    adapted = to_semantica_ontology(ontology)
    types = {prop["name"]: prop["type"] for prop in adapted["properties"]}
    assert types == {"hasTitle": "data", "hasPrice": "data", "governedBy": "object"}


# ---- stubbed Semantica wiring ---------------------------------------


class _FakeSemantica:
    """Stub symbol table injected through ``_semantica_attr``."""

    def __init__(
        self,
        *,
        validator_errors=(),
        validator_warnings=(),
        quality_issues=(),
        class_checks=None,
        property_checks=None,
        answerable=None,
        concepts=("Product",),
        predicates=("governedBy",),
    ):
        self.calls: list[tuple[str, str]] = []
        self.gate_ontologies: list[dict] = []
        self.validator_ontologies: list[dict] = []
        self.schema_ontologies: list[dict] = []
        self.questions_seen: list[str] = []
        self.engine_ontologies: list[dict] = []
        fake = self

        class FakeValidator:
            def validate(self, ontology):
                fake.validator_ontologies.append(ontology)
                return SimpleNamespace(
                    valid=not validator_errors,
                    consistent=True,
                    satisfiable=True,
                    errors=list(validator_errors),
                    warnings=list(validator_warnings),
                )

        class FakeGate:
            def check(self, ontology, competency_questions=None):
                fake.gate_ontologies.append(ontology)
                return SimpleNamespace(
                    passed=not any(
                        getattr(issue.severity, "name", "") == "ERROR"
                        for issue in quality_issues
                    ),
                    issues=list(quality_issues),
                )

        class FakeConventions:
            def validate_class_name(self, name):
                return (class_checks or {}).get(name, (True, None))

            def validate_property_name(self, name, property_type="object"):
                return (property_checks or {}).get(name, (True, None))

            def normalize_class_name(self, name):
                return {
                    "product model": "ProductModel",
                    "productmodel": "ProductModel",
                }.get(name, name)

            def normalize_property_name(self, name, property_type="object"):
                return {"governed_by": "governedBy"}.get(name, name)

        class FakeQuestions:
            def __init__(self):
                self.questions = []

            def add_question(self, question, **metadata):
                fake.questions_seen.append(question)
                entry = SimpleNamespace(
                    question=question,
                    answerable=(answerable or {}).get(question, True),
                )
                self.questions.append(entry)
                return entry

            def validate_ontology(self, ontology):
                return {"total_questions": len(self.questions)}

        class FakeSchema:
            @staticmethod
            def from_ontology(ontology):
                fake.schema_ontologies.append(ontology)
                return SimpleNamespace(
                    concepts=list(concepts), predicates=list(predicates)
                )

        class FakeEngine:
            def to_shacl(self, ontology, base_uri=None, **kwargs):
                fake.engine_ontologies.append(ontology)
                return f"# shacl {base_uri}"

            def to_owl(self, ontology, format="turtle", **kwargs):
                fake.engine_ontologies.append(ontology)
                return f"# owl {format}"

        self.symbols = {
            (
                "semantica.ontology.ontology_validator",
                "OntologyValidator",
            ): FakeValidator,
            ("semantica.ontology.quality_gate", "OntologyQualityGate"): FakeGate,
            (
                "semantica.ontology.naming_conventions",
                "NamingConventions",
            ): FakeConventions,
            (
                "semantica.ontology.competency_questions",
                "CompetencyQuestionsManager",
            ): FakeQuestions,
            (
                "semantica.semantic_extract.schema",
                "ExtractionSchema",
            ): FakeSchema,
            ("semantica.ontology.engine", "OntologyEngine"): FakeEngine,
        }

    def attr(self, module_name: str, attr: str):
        self.calls.append((module_name, attr))
        try:
            return self.symbols[(module_name, attr)]
        except KeyError as exc:  # pragma: no cover - guard against typos
            raise AssertionError(
                f"unexpected semantica symbol {module_name}.{attr}"
            ) from exc

    def install(self, monkeypatch):
        monkeypatch.setattr(
            "ktem.index.file.semantica.obie.ontology._semantica_attr", self.attr
        )


def _issue(code, severity, element_id=None, details=None, message=""):
    return SimpleNamespace(
        code=code,
        severity=SimpleNamespace(name=severity),
        element_id=element_id,
        details=details or {},
        message=message or code,
    )


def test_validation_calls_every_semantica_api(monkeypatch):
    fake = _FakeSemantica()
    fake.install(monkeypatch)

    report = validate_ontology_report(LEGACY_ONTOLOGY)

    assert report.ok
    called = {attr for _, attr in fake.calls}
    assert {
        "OntologyValidator",
        "OntologyQualityGate",
        "NamingConventions",
        "CompetencyQuestionsManager",
        "ExtractionSchema",
    } <= called
    # gate and validator must see the adapted ontology (type/uri present)
    assert fake.validator_ontologies[0]["properties"][0]["type"] == "object"
    assert fake.gate_ontologies[0]["properties"][0]["uri"].startswith(
        LEGACY_ONTOLOGY["base_uri"]
    )
    # the consumer gate gets the storage shape, not the adapted one
    assert "type" not in fake.schema_ontologies[0]["properties"][0]
    assert fake.questions_seen == LEGACY_ONTOLOGY["competency_questions"]


def test_quality_gate_issues_are_split_by_severity(monkeypatch):
    fake = _FakeSemantica(
        quality_issues=(
            _issue("UNKNOWN_RANGE", "ERROR", "governedBy", {"range": "NoSuchClass"}),
            _issue("ORPHAN_CLASS", "WARNING", "Channel"),
        )
    )
    fake.install(monkeypatch)

    report = validate_ontology_report(LEGACY_ONTOLOGY)

    assert not report.ok
    assert report.errors == ["关系 governedBy 引用了未定义的类：NoSuchClass"]
    assert report.warnings == ["类 Channel 没有被任何关系引用。"]
    # validate_ontology keeps the flat list contract, errors first.
    assert validate_ontology(LEGACY_ONTOLOGY) == report.errors + report.warnings


def test_validator_errors_and_warnings_are_propagated(monkeypatch):
    fake = _FakeSemantica(
        validator_errors=("broken axiom",), validator_warnings=("empty hierarchy",)
    )
    fake.install(monkeypatch)

    report = validate_ontology_report(LEGACY_ONTOLOGY)

    assert "本体结构校验未通过：broken axiom" in report.errors
    assert "（结构提示）empty hierarchy" in report.warnings


def test_naming_deviations_are_warnings_with_semantica_suggestion(monkeypatch):
    fake = _FakeSemantica(
        class_checks={"product model": (False, "ProductModel")},
        property_checks={"governed_by": (False, "governedBy")},
    )
    fake.install(monkeypatch)
    ontology = json.loads(json.dumps(LEGACY_ONTOLOGY))
    ontology["classes"].append({"name": "product model", "label": "车型"})
    ontology["properties"].append(
        {"name": "governed_by", "domain": ["Product"], "range": ["Policy"]}
    )

    report = validate_ontology_report(ontology)

    assert report.errors == []
    assert any("类 product model 改为 ProductModel" in issue for issue in report.warnings)
    assert any("关系 governed_by 改为 governedBy" in issue for issue in report.warnings)


def test_verb_phrase_or_plural_heuristics_are_not_surfaced(monkeypatch):
    # Semantica flags these but suggests the same name / a truncated plural;
    # naming must not nag when the name already follows case conventions.
    fake = _FakeSemantica(
        class_checks={"StockStatus": (False, "Stockstatu")},
        property_checks={"soldVia": (False, "soldVia")},
    )
    fake.install(monkeypatch)

    assert validate_ontology_report(LEGACY_ONTOLOGY).warnings == []


def test_unanswerable_english_question_is_a_warning_but_chinese_is_skipped(monkeypatch):
    fake = _FakeSemantica(
        answerable={
            "Which product is governed by this policy?": False,
            "退货期限是多久？": False,
        }
    )
    fake.install(monkeypatch)
    ontology = json.loads(json.dumps(LEGACY_ONTOLOGY))
    ontology["competency_questions"].append("Which product is governed by this policy?")

    report = validate_ontology_report(ontology)

    assert report.errors == []
    assert any(
        "Which product is governed by this policy?" in issue
        for issue in report.warnings
    )
    assert not any("退货期限是多久" in issue for issue in report.warnings)


def test_missing_semantica_falls_back_to_legacy_checks(monkeypatch):
    def raise_import(module_name, attr):
        raise ImportError("no sidecar")

    monkeypatch.setattr(
        "ktem.index.file.semantica.obie.ontology._semantica_attr", raise_import
    )
    broken = {"classes": [{"name": "A"}], "properties": [{"name": "rel"}]}

    report = validate_ontology_report(broken)

    assert any("缺少 domain 或 range" in issue for issue in report.warnings)
    # The extractor consumer still reports its own import failure as an error.
    assert any("本体无法被抽取器加载" in issue for issue in report.errors)


def test_export_helpers_pass_the_adapted_ontology_to_the_engine(monkeypatch):
    fake = _FakeSemantica()
    fake.install(monkeypatch)

    assert ontology_to_shacl(LEGACY_ONTOLOGY).startswith("# shacl")
    assert ontology_to_owl(LEGACY_ONTOLOGY, format="turtle") == "# owl turtle"
    assert fake.engine_ontologies[0]["properties"][0]["type"] == "object"


# ---- generation path -------------------------------------------------


@pytest.fixture(autouse=True)
def _endpoint_env(monkeypatch):
    monkeypatch.setenv("KH_GROVE_ONTOLOGY_API_BASE", "https://example.invalid/v1")
    monkeypatch.setenv("KH_GROVE_ONTOLOGY_API_KEY", "test-key")
    monkeypatch.setenv("KH_GROVE_ONTOLOGY_MODEL", "test-model")


def _fake_response(payload: dict):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {
        "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]
    }
    response.text = json.dumps(payload)
    return response


def test_generate_normalises_names_and_validates_through_semantica(monkeypatch):
    fake = _FakeSemantica()
    fake.install(monkeypatch)
    generated = {
        "name": "EbikeAfterSales",
        "base_uri": "https://example.org/ontology/",
        "classes": [
            {"name": "product model", "label": "车型"},
            {"name": "Policy", "label": "政策"},
        ],
        "properties": [
            {
                "name": "governed_by",
                "domain": ["product model"],
                "range": ["Policy"],
                "label": "受政策约束",
            }
        ],
        "competency_questions": ["退货期限是多久？"],
    }
    with patch("requests.post", return_value=_fake_response(generated)):
        result = generate_ontology(SCENARIO)

    assert result.ok
    assert [c["name"] for c in result.ontology["classes"]] == ["ProductModel", "Policy"]
    prop = result.ontology["properties"][0]
    assert prop["name"] == "governedBy"
    assert prop["domain"] == ["ProductModel"]
    # The Semantica quality gate saw the normalised ontology.
    assert fake.gate_ontologies[0]["classes"][0]["name"] == "ProductModel"


# ---- normalisation contract -----------------------------------------


def test_normalize_names_remaps_domain_range_and_keeps_valid_names(monkeypatch):
    fake = _FakeSemantica()
    fake.install(monkeypatch)
    ontology = json.loads(json.dumps(LEGACY_ONTOLOGY))
    ontology["classes"].append({"name": "product model", "label": "车型"})
    ontology["properties"].append(
        {"name": "governed_by", "domain": ["product model"], "range": ["Policy"]}
    )

    normalized = normalize_ontology_names(ontology)

    names = [c["name"] for c in normalized["classes"]]
    assert "ProductModel" in names
    assert "StockStatus" in names, "already-conforming names are left alone"
    prop = normalized["properties"][-1]
    assert prop["name"] == "governedBy"
    assert prop["domain"] == ["ProductModel"]
    # the caller's dict is not mutated in place
    assert "product model" in [c["name"] for c in ontology["classes"]]


# ---- real Semantica 0.7.0 (skipped when the sidecar is absent) --------


@needs_semantica
def test_legacy_stored_ontology_validates_without_issues():
    report = validate_ontology_report(LEGACY_ONTOLOGY)

    assert report.errors == []
    assert report.warnings == []


@needs_semantica
def test_real_quality_gate_unknown_range_is_error_and_orphan_class_is_warning():
    ontology = json.loads(json.dumps(LEGACY_ONTOLOGY))
    ontology["properties"][0]["range"] = ["NoSuchClass"]
    ontology["classes"].append({"name": "Unused", "label": "未使用"})

    report = validate_ontology_report(ontology)

    assert any("关系 governedBy 引用了未定义的类：NoSuchClass" in issue for issue in report.errors)
    assert any("类 Unused 没有被任何关系引用" in issue for issue in report.warnings)
    # warnings never become errors: the panel can still save the ontology
    assert not any("Unused" in issue for issue in report.errors)


@needs_semantica
def test_real_naming_conventions_flag_case_deviations_as_warnings():
    ontology = json.loads(json.dumps(LEGACY_ONTOLOGY))
    ontology["classes"].append({"name": "productModel", "label": "车型"})
    ontology["properties"].append(
        {"name": "GovernedBy", "domain": ["Product"], "range": ["Policy"]}
    )

    report = validate_ontology_report(ontology)

    assert report.errors == []
    assert any(
        "命名建议：类 productModel" in issue and "NamingConventions" in issue
        for issue in report.warnings
    )
    assert any(
        "命名建议：关系 GovernedBy" in issue and "NamingConventions" in issue
        for issue in report.warnings
    )
    # while the legacy ontology's StockStatus/soldVia stay quiet
    quiet = validate_ontology_report(LEGACY_ONTOLOGY)
    assert quiet.warnings == []


@needs_semantica
def test_real_normalize_names_uses_semantica_naming_conventions():
    ontology = json.loads(json.dumps(LEGACY_ONTOLOGY))
    ontology["classes"].append({"name": "product model", "label": "车型"})
    ontology["properties"].append(
        {"name": "governed_by", "domain": ["product model"], "range": ["Policy"]}
    )

    normalized = normalize_ontology_names(ontology)

    assert [c["name"] for c in normalized["classes"]][-1] == "ProductModel"
    assert normalized["properties"][-1]["name"] == "governedBy"
    assert normalized["properties"][-1]["domain"] == ["ProductModel"]
    # Semantica's plural heuristic would mangle StockStatus -> Stockstatu; the
    # normaliser must not be reached for names that already match case rules.
    assert "StockStatus" in [c["name"] for c in normalized["classes"]]
    assert "soldVia" in [p["name"] for p in normalized["properties"]]


@needs_semantica
def test_real_exports_produce_turtle_shacl_and_owl():
    shacl = ontology_to_shacl(LEGACY_ONTOLOGY)
    owl = ontology_to_owl(LEGACY_ONTOLOGY)

    assert "sh:" in shacl or "http://www.w3.org/ns/shacl#" in shacl
    assert LEGACY_ONTOLOGY["base_uri"] in owl
    assert "owl:Ontology" in owl or "owl#" in owl


def test_report_dataclass_orders_errors_before_warnings():
    report = OntologyValidationReport(errors=["e"], warnings=["w"])
    assert report.issues == ["e", "w"]
    assert not report.ok
    assert OntologyValidationReport().ok
