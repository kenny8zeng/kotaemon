"""Ontology-Based Information Extraction (OBIE) for the Grove index.

The knowledge base cannot ask a customer to hand-write OWL. It asks them to
describe their business in plain language; this package turns that description
into an ontology, and the ontology then gates entity/relation extraction from
whatever documents get imported (see ``semantica/semantic_extract/schema.py``
and ``schema_validator.py`` for the constraint side, which Semantica owns).

Three pieces:

``DEFAULT_ONTOLOGY_PROMPT``
    The default prompt. Operators can override it per index; the default is
    what most deployments will actually run, so its wording is a product
    surface, not an implementation detail.

``generate_ontology``
    Business scenario -> ontology dict (via an OpenAI-compatible endpoint).
    The LLM call and its tolerant JSON parsing stay ours (the gateway narrates
    inside JSON, and the prompt carries product rules + competency questions
    that Semantica's ``LLMOntologyGenerator`` drops); Semantica finishes the
    result: ``NamingConventions`` normalises new names, then the quality gate
    and validator check it.

``validate_ontology``
    Ontology dict -> readable problems. Semantica-first:

    * ``OntologyValidator`` -- structural check;
    * ``OntologyQualityGate`` -- deterministic quality gate over the adapted
      ontology (single ontology dict, no instance graph);
    * ``NamingConventions`` -- PascalCase classes / camelCase properties;
    * ``CompetencyQuestionsManager`` -- can the ontology answer its questions;
    * ``ExtractionSchema.from_ontology`` -- can the extractor consume it. An
      ontology that parses but drops every entity is worse than no ontology,
      because the extraction looks like it ran.

    The hand-written structural checks remain only as the fallback when the
    Semantica sidecar venv is absent (local dev without the sidecar).
"""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "DEFAULT_ONTOLOGY_PROMPT",
    "SCENARIO_PLACEHOLDER",
    "OntologyError",
    "OntologyMissingScenario",
    "OntologyGenerationError",
    "OntologyValidationReport",
    "GeneratedOntology",
    "generate_ontology",
    "validate_ontology",
    "validate_ontology_report",
    "normalize_ontology_names",
    "to_semantica_ontology",
    "ontology_to_shacl",
    "ontology_to_owl",
    "build_ontology_prompt",
]


#: Where the business scenario is substituted into the prompt. A custom prompt
#: without this placeholder gets the scenario appended instead of silently
#: never seeing it.
SCENARIO_PLACEHOLDER = "{business_scenario}"


#: The default prompt. Requirements, in the order they bit us in testing:
#:
#: 1. Classes must be things that actually appear in documents. The first draft
#:    of our own ontology had no "product spec" class, so an entire document type
#:    extracted zero entities -- the gate passed everything and produced nothing.
#: 2. Attributes are not classes. "Warranty period" is a relation to a time
#:    window, not a class called WarrantyPeriod.
#: 3. Every relation needs domain/range, because that is what the gate checks.
#: 4. Competency questions are required: they are how a non-technical reviewer
#:    judges whether the ontology covers their business, and they double as a
#:    ready-made retrieval eval set.
DEFAULT_ONTOLOGY_PROMPT = """你是知识建模专家。客户用日常语言描述了他们的业务，你要把它转换成一套**能被机器用来抽取实体和关系**的本体。

## 硬性要求

1. 类（classes）必须是文档中**真实出现**的业务实体类型。命名用 PascalCase 英文（如 `Product`、`PolicyTerm`）。
2. **不要把属性或数值当成类**。"保修期"是对 `TimeWindow` 的关系，不是类；"30 天"是值，不是类。
3. 每条关系（properties）必须有 `domain` 和 `range`，两端都必须是已定义的类名。
4. **类必须覆盖客户提到的全部问题域**。漏掉一个领域，该领域的文档在抽取时就会一条都抽不出来——这比抽错更隐蔽。
5. 关系名用 camelCase 英文（如 `hasReturnWindow`），语义要具体，不要用 `relatedTo` 这类万能关系。
6. 额外输出 6-10 条**能力问题**（competency_questions）：用客户的口吻写的、这套本体应该能回答的问题。它们会作为该知识库的验收标准。

## 业务场景说明（客户原文）

{business_scenario}

## 输出格式

只输出严格 JSON，不要解释、不要 markdown 代码块：

{
  "name": "本体的英文名",
  "base_uri": "https://example.org/ontology/",
  "classes": [
    {"name": "PascalCaseName", "label": "中文名", "comment": "一句话说明这个类代表什么"}
  ],
  "properties": [
    {"name": "camelCaseName", "domain": ["ClassName"], "range": ["ClassName"],
     "label": "中文名", "comment": "一句话说明这条关系的含义"}
  ],
  "competency_questions": ["用客户口吻写的问题", "..."]
}"""


class OntologyError(Exception):
    """Base class for ontology generation problems (message is user-facing)."""


class OntologyMissingScenario(OntologyError):
    """Raised when generation is requested without a business scenario."""


class OntologyGenerationError(OntologyError):
    """Raised when the model call or the response parsing fails."""


@dataclass
class GeneratedOntology:
    """A generated ontology plus whatever the validator found wrong with it."""

    ontology: dict[str, Any]
    issues: list[str] = field(default_factory=list)
    competency_questions: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues

    def to_json(self) -> str:
        return json.dumps(self.ontology, ensure_ascii=False, indent=2)


def build_ontology_prompt(business_scenario: str, custom_prompt: str = "") -> str:
    """Render the prompt for one generation.

    A custom prompt replaces the default entirely. If it does not contain
    ``{business_scenario}`` the scenario is appended, so a operator who pastes
    a bare instruction still gets their own words through to the model.
    """
    scenario = (business_scenario or "").strip()
    if not scenario:
        raise OntologyMissingScenario("请先填写「业务场景说明」再生成或校验本体。")

    prompt = (custom_prompt or "").strip()
    if not prompt:
        template = DEFAULT_ONTOLOGY_PROMPT
    elif SCENARIO_PLACEHOLDER in prompt:
        template = prompt
    else:
        template = prompt + "\n\n## 业务场景说明\n\n" + SCENARIO_PLACEHOLDER

    return template.replace(SCENARIO_PLACEHOLDER, scenario)


def _endpoint() -> tuple[str, str, str]:
    """Read the OpenAI-compatible endpoint used for ontology generation.

    Reuses the embedding/rerank configuration so a deployment configures the
    gateway once. The ontology prompt is a chat completion, so it falls back to
    the embedding base URL only when no separate chat endpoint is configured.
    """
    base = (
        os.environ.get("KH_GROVE_ONTOLOGY_API_BASE")
        or os.environ.get("KH_GROVE_EMBEDDING_API_BASE")
        or ""
    ).rstrip("/")
    key = os.environ.get("KH_GROVE_ONTOLOGY_API_KEY") or os.environ.get(
        "KH_GROVE_EMBEDDING_API_KEY", ""
    )
    model = (
        os.environ.get("KH_GROVE_ONTOLOGY_MODEL")
        or os.environ.get("KH_GROVE_RERANK_MODEL")
        or ""
    )
    missing = [
        name
        for name, value in (
            ("KH_GROVE_ONTOLOGY_API_BASE", base),
            ("KH_GROVE_ONTOLOGY_API_KEY", key),
            ("KH_GROVE_ONTOLOGY_MODEL", model),
        )
        if not value
    ]
    if missing:
        raise OntologyGenerationError("本体生成需要配置模型服务，缺少：" + ", ".join(missing))
    return base, key, model


def _strip_code_fence(text: str) -> str:
    text = text.strip()
    if not text.startswith("```"):
        return text
    parts = text.split("```")
    body = parts[1] if len(parts) > 1 else text
    if body.lstrip().lower().startswith("json"):
        body = body.lstrip()[4:]
    return body.strip()


def _parse_json_object(text: str) -> dict:
    """Pull the ontology object out of a model response.

    Models wrap the JSON in prose, in code fences, or emit raw newlines inside
    string values that strict JSON rejects -- all three turned up against a real
    gateway. Worse, some responses are *structurally* broken (commentary spliced
    into the middle of the object), and a tolerant scan then happily returns a
    nested fragment: a single property object parses fine, but it is not an
    ontology, and it validates as "no classes" -- which reads as a modelling
    failure instead of a parsing one.

    So: try the whole payload first, and only fall back to scanning for
    fragments. A fragment is accepted only if it carries ``classes``, because
    every real ontology has them; anything else means the response has to be
    retried rather than salvaged.
    """
    decoder = json.JSONDecoder(strict=False)

    for candidate in (_strip_code_fence(text), text):
        stripped = candidate.strip()
        # 1. The whole payload is one JSON object (the common case).
        start = stripped.find("{")
        if start != -1:
            try:
                value, _ = decoder.raw_decode(stripped, start)
            except json.JSONDecodeError:
                pass
            else:
                if isinstance(value, dict):
                    return value

        # 2. Salvage: the object is embedded in surrounding prose. Only accept
        #    something recognisably an ontology; a bare fragment means the
        #    payload is broken and the caller should retry.
        best: dict | None = None
        best_size = -1
        for index, char in enumerate(stripped):
            if char != "{":
                continue
            try:
                value, _ = decoder.raw_decode(stripped, index)
            except json.JSONDecodeError:
                continue
            if not isinstance(value, dict) or not value.get("classes"):
                continue
            encoded = json.dumps(value, ensure_ascii=False)
            if len(encoded) > best_size:
                best, best_size = value, len(encoded)
        if best is not None:
            return best

    raise OntologyGenerationError(
        "模型没有返回可用的 JSON 本体。请重试，或在「本体生成 Prompt」里更明确地" "要求“只输出 JSON、不要任何解释文字”。"
    )


def _call_chat(prompt: str, timeout: float) -> str:
    """One chat-completion round trip; returns the raw assistant text."""
    base, key, model = _endpoint()

    import requests

    try:
        response = requests.post(
            f"{base}/chat/completions",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
            },
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - network errors are user-facing here
        raise OntologyGenerationError(f"调用模型服务失败：{type(exc).__name__}") from exc

    if response.status_code != 200:
        raise OntologyGenerationError(
            f"模型服务返回 {response.status_code}：{response.text[:200]}"
        )

    try:
        return response.json()["choices"][0]["message"]["content"]
    except Exception as exc:  # noqa: BLE001
        raise OntologyGenerationError("模型返回的结构不符合预期。") from exc


#: Appended on a retry. The failure it addresses is specific: models interleave
#: commentary *inside* the object, which breaks the JSON grammar mid-document and
#: cannot be repaired after the fact.
_JSON_ONLY_REMINDER = (
    "\n\n【重要】上一次的输出不是合法 JSON（你在 JSON 中间插入了说明文字）。"
    "本次只输出一个完整的 JSON 对象：不要前后加任何说明、不要在对象内部写注释或解释、"
    "不要在 JSON 里换行写大段中文说明。"
)


def generate_ontology(
    business_scenario: str,
    custom_prompt: str = "",
    *,
    timeout: float = 180.0,
    attempts: int = 2,
) -> GeneratedOntology:
    """Turn a plain-language business scenario into an ontology.

    Raises :class:`OntologyMissingScenario` when there is nothing to work from
    and :class:`OntologyGenerationError` when the model call or its output is
    unusable. Validation problems do not raise; they come back on the result so
    the UI can show them next to the generated ontology.

    ``attempts`` retries cover the one failure that cannot be repaired after the
    fact: a response that is not valid JSON because the model narrated inside
    the object. Retrying with an explicit reminder is cheaper and more reliable
    than showing the operator a parse error.
    """
    prompt = build_ontology_prompt(business_scenario, custom_prompt)
    last_error: Exception | None = None

    for attempt in range(max(1, attempts)):
        content = _call_chat(
            prompt if attempt == 0 else prompt + _JSON_ONLY_REMINDER, timeout
        )
        try:
            ontology = _parse_json_object(content)
        except OntologyGenerationError as exc:
            last_error = exc
            continue
        ontology = normalize_ontology_names(ontology)
        report = validate_ontology_report(ontology)
        return GeneratedOntology(
            ontology=ontology,
            issues=report.issues,
            competency_questions=list(ontology.get("competency_questions") or []),
        )

    assert last_error is not None
    raise last_error


# ---------------------------------------------------------------------------
# Semantica ontology integration
# ---------------------------------------------------------------------------

#: Semantica's quality gate classifies properties as object vs data and the
#: stored OBIE schema has no ``type`` field (extraction never needed one).
#: The adapter fills it from the range: literal datatypes -> ``data``,
#: anything else -> ``object``. Without it the gate reports
#: MISSING_PROPERTY_TYPE on every property of an existing ontology.
_DATATYPE_RANGES = {
    "string",
    "boolean",
    "decimal",
    "float",
    "double",
    "integer",
    "int",
    "long",
    "short",
    "byte",
    "date",
    "datetime",
    "datetimestamp",
    "time",
    "duration",
    "anyuri",
}


def _semantica_attr(module_name: str, attr: str) -> Any:
    """Resolve one symbol from semantica in the sidecar venv (lazy import).

    Single seam for the sidecar dependency: semantica cannot be imported into
    the app environment (pydantic conflict, see syspath.py), and tests need to
    stub these calls without the venv being present.
    """
    from ..syspath import ensure_semantica_importable

    ensure_semantica_importable()
    import importlib

    return getattr(importlib.import_module(module_name), attr)


def _local_name(value: Any) -> str:
    """Last segment of an IRI/CURIE/name, lowercased (datatype comparison)."""
    text = str(value).strip().strip("<>")
    if "http://" in text or "https://" in text:
        text = text.rstrip("/").rsplit("#" if "#" in text else "/", 1)[-1]
    elif ":" in text:
        text = text.rsplit(":", 1)[-1]
    return text.lower()


def _property_type(prop: dict[str, Any]) -> str:
    """Infer semantica's object/data property type from the stored range."""
    ranges = prop.get("range") or []
    if isinstance(ranges, str):
        ranges = [ranges]
    if ranges and all(_local_name(item) in _DATATYPE_RANGES for item in ranges):
        return "data"
    return "object"


def to_semantica_ontology(ontology: dict[str, Any]) -> dict[str, Any]:
    """Pure adapter: stored OBIE shape -> the dict semantica.ontology expects.

    Storage and API responses keep the original shape; this only adds the
    fields semantica reads (``uri`` on the ontology and its elements, ``type``
    on properties). The input is never mutated.
    """
    base_uri = str(ontology.get("base_uri") or "https://example.org/ontology/")
    adapted = copy.deepcopy(ontology)
    adapted.setdefault("uri", base_uri)
    adapted.setdefault("base_uri", base_uri)

    classes = []
    for item in adapted.get("classes") or []:
        if isinstance(item, dict):
            entry = dict(item)
            name = str(entry.get("name") or entry.get("label") or "")
            if name:
                entry.setdefault("uri", base_uri + name)
            classes.append(entry)
        else:
            classes.append(item)
    adapted["classes"] = classes

    properties = []
    for item in adapted.get("properties") or []:
        if isinstance(item, dict):
            entry = dict(item)
            entry.setdefault("type", _property_type(entry))
            name = str(entry.get("name") or "")
            if name:
                entry.setdefault("uri", base_uri + name)
            properties.append(entry)
        else:
            properties.append(item)
    adapted["properties"] = properties
    return adapted


def _needs_shape_fix(name: str, *, is_class: bool) -> bool:
    """Whether a name really breaks Semantica's case/identifier convention.

    Semantica's ``NamingConventions`` also flags heuristics that are wrong for
    domain names: every name ending in ``s`` is called plural (``StockStatus``
    -> ``Stockstatu``) and object properties must start with a fixed verb list
    (``madeBy``/``soldVia`` fail, with the suggestion equal to the name).
    Only surface a suggestion when the name itself violates case or has
    separators, so existing ontologies are reported for real problems only.
    """
    if not name or not name.isalnum():
        return True
    return not (name[0].isupper() if is_class else name[0].islower())


def normalize_ontology_names(ontology: dict[str, Any]) -> dict[str, Any]:
    """Normalise class/property names of a *newly generated* ontology.

    Runs Semantica's ``NamingConventions`` on generated output only; operator
    edited or stored ontologies are never rewritten (validation only warns).
    Returns the ontology unchanged when the Semantica sidecar is unavailable.
    """
    if not isinstance(ontology, dict):
        return ontology
    try:
        conventions = _semantica_attr(
            "semantica.ontology.naming_conventions", "NamingConventions"
        )()
    except ImportError:
        return ontology

    normalized = copy.deepcopy(ontology)
    class_renames: dict[str, str] = {}
    taken = {
        str(item.get("name"))
        for item in normalized.get("classes") or []
        if isinstance(item, dict) and item.get("name")
    }
    for item in normalized.get("classes") or []:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item["name"])
        if not _needs_shape_fix(name, is_class=True):
            continue
        suggestion = str(conventions.normalize_class_name(name) or "")
        if not suggestion or suggestion == name or suggestion in taken:
            continue
        class_renames[name] = suggestion
        taken.discard(name)
        taken.add(suggestion)
        item["name"] = suggestion

    for item in normalized.get("properties") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if name and _needs_shape_fix(name, is_class=False):
            suggestion = str(
                conventions.normalize_property_name(name, _property_type(item)) or ""
            )
            if suggestion and suggestion != name:
                item["name"] = suggestion
        for key in ("domain", "range"):
            values = item.get(key)
            if isinstance(values, str):
                item[key] = class_renames.get(values, values)
            elif isinstance(values, list):
                item[key] = [class_renames.get(str(v), v) for v in values]
    return normalized


@dataclass
class OntologyValidationReport:
    """Readable problems split by severity.

    ``errors`` are things that break extraction (or the ontology contract);
    ``warnings`` are suggestions -- naming, coverage, competency questions --
    that must not block saving an existing ontology.
    """

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def issues(self) -> list[str]:
        return self.errors + self.warnings


def _as_ontology_dict(
    ontology: Any, report: OntologyValidationReport
) -> dict[str, Any] | None:
    if isinstance(ontology, str):
        try:
            # Same tolerant parse as generation: an operator pasting a JSON
            # block copied from the UI should not be rejected over a stray
            # newline inside a string.
            ontology = json.loads(ontology, strict=False)
        except json.JSONDecodeError:
            report.errors.append("本体不是合法 JSON。")
            return None
    if not isinstance(ontology, dict):
        report.errors.append("本体必须是一个 JSON 对象。")
        return None
    return ontology


def _class_names(ontology: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for item in ontology.get("classes") or []:
        name = (
            (item.get("name") or item.get("label")) if isinstance(item, dict) else item
        )
        if name:
            names.add(str(name))
    return names


def _competency_questions(ontology: dict[str, Any]) -> list[str]:
    return [
        str(question)
        for question in (ontology.get("competency_questions") or [])
        if str(question).strip()
    ]


def _quality_issue_message(issue: Any) -> str:
    """Map a Semantica quality-gate issue to the panel's reader-facing text."""
    code = str(getattr(issue, "code", "") or "").upper()
    element = getattr(issue, "element_id", None) or ""
    details = getattr(issue, "details", None) or {}
    message = str(getattr(issue, "message", "") or "")
    if code == "UNKNOWN_DOMAIN":
        return f"关系 {element} 引用了未定义的类：{details.get('domain')}"
    if code in ("UNKNOWN_RANGE", "UNRESOLVED_RELATIONSHIP_ENDPOINT"):
        unknown = details.get("range") or details.get("target") or message
        return f"关系 {element} 引用了未定义的类：{unknown}"
    if code in ("MISSING_DOMAIN", "MISSING_RANGE", "ORPHAN_PROPERTY"):
        return f"关系 {element or '<未命名>'} 缺少 domain 或 range，无法校验抽取结果。"
    if code == "MISSING_PROPERTY_TYPE":
        return f"关系 {element or '<未命名>'} 缺少 type（object/data）。"
    if code == "UNKNOWN_PROPERTY_TYPE":
        return f"关系 {element or '<未命名>'} 的 type 无法识别。"
    if code == "INVALID_DATATYPE_RANGE":
        bad_range = details.get("range") or message
        return f"关系 {element or '<未命名>'} 的 range 不是有效数据类型：{bad_range}"
    if code == "ORPHAN_CLASS":
        return f"类 {element} 没有被任何关系引用。"
    if code == "MISSING_PROPERTIES":
        return "本体没有任何关系（properties），只能抽实体、抽不出关系。"
    if code == "MISSING_PROPERTY_ID":
        return f"关系缺少名字（name）：索引 {details.get('index')}"
    if code == "INVALID_PROPERTY":
        return f"关系必须是对象：索引 {details.get('index')}"
    if code in ("MISSING_CLASSES",):
        return "本体没有任何类（classes）——抽取时所有实体都会被过滤掉。"
    if code == "INVALID_ONTOLOGY":
        return "本体必须是一个 JSON 对象。"
    return message


def _add_quality_gate_findings(
    adapted: dict[str, Any], questions: list[str], report: OntologyValidationReport
) -> None:
    gate_cls = _semantica_attr("semantica.ontology.quality_gate", "OntologyQualityGate")
    gate_report = gate_cls().check(adapted, competency_questions=questions or None)
    for issue in getattr(gate_report, "issues", None) or []:
        severity = str(getattr(issue.severity, "name", issue.severity)).upper()
        target = report.errors if severity in ("ERROR", "CRITICAL") else report.warnings
        target.append(_quality_issue_message(issue))


def _add_naming_findings(
    adapted: dict[str, Any], report: OntologyValidationReport
) -> None:
    conventions_cls = _semantica_attr(
        "semantica.ontology.naming_conventions", "NamingConventions"
    )
    conventions = conventions_cls()
    for item in adapted.get("classes") or []:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item["name"])
        valid, suggestion = conventions.validate_class_name(name)
        if valid or not suggestion or suggestion == name:
            continue
        if not _needs_shape_fix(name, is_class=True):
            continue
        report.warnings.append(
            f"命名建议：类 {name} 改为 {suggestion}（Semantica NamingConventions）。"
        )
    for item in adapted.get("properties") or []:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item["name"])
        valid, suggestion = conventions.validate_property_name(
            name, _property_type(item)
        )
        if valid or not suggestion or suggestion == name:
            continue
        if not _needs_shape_fix(name, is_class=False):
            continue
        report.warnings.append(
            f"命名建议：关系 {name} 改为 {suggestion}（Semantica NamingConventions）。"
        )


def _add_competency_question_findings(
    adapted: dict[str, Any], questions: list[str], report: OntologyValidationReport
) -> None:
    if not questions:
        return
    manager_cls = _semantica_attr(
        "semantica.ontology.competency_questions", "CompetencyQuestionsManager"
    )
    manager = manager_cls()
    for question in questions:
        manager.add_question(question)
    manager.validate_ontology(adapted)
    for entry in getattr(manager, "questions", None) or []:
        text = str(getattr(entry, "question", "") or "")
        if getattr(entry, "answerable", True):
            continue
        # Semantica matches space-separated English keywords against element
        # names; a Chinese question (even one naming a product) has no such
        # keywords and would always come back unanswerable, so it must not be
        # reported as a coverage gap.
        if re.search(r"[\u4e00-\u9fff]", text):
            continue
        report.warnings.append(f"能力问题可能无法由当前本体回答：{text}")


def _add_semantica_findings(
    data: dict[str, Any], questions: list[str], report: OntologyValidationReport
) -> None:
    adapted = to_semantica_ontology(data)
    validator_cls = _semantica_attr(
        "semantica.ontology.ontology_validator", "OntologyValidator"
    )
    validation = validator_cls().validate(adapted)
    for message in getattr(validation, "errors", None) or []:
        report.errors.append(f"本体结构校验未通过：{message}")
    for message in getattr(validation, "warnings", None) or []:
        report.warnings.append(f"（结构提示）{message}")
    _add_quality_gate_findings(adapted, questions, report)
    _add_naming_findings(adapted, report)
    _add_competency_question_findings(adapted, questions, report)


def _add_legacy_structure_findings(
    data: dict[str, Any], report: OntologyValidationReport
) -> None:
    """Structural checks used only when the Semantica sidecar is absent."""
    class_names = _class_names(data)
    for prop in data.get("properties") or []:
        if not isinstance(prop, dict):
            continue
        pname = prop.get("name") or prop.get("label") or "<未命名>"
        domain = prop.get("domain") or []
        rng = prop.get("range") or []
        if isinstance(domain, str):
            domain = [domain]
        if isinstance(rng, str):
            rng = [rng]
        if not domain or not rng:
            report.warnings.append(f"关系 {pname} 缺少 domain 或 range，无法校验抽取结果。")
        for endpoint in list(domain) + list(rng):
            endpoint = str(endpoint)
            # xsd:* and other literals are legitimately not classes.
            if endpoint.startswith("xsd:") or endpoint.startswith("http"):
                continue
            if endpoint not in class_names:
                report.errors.append(f"关系 {pname} 引用了未定义的类：{endpoint}")


def _check_extraction_consumer(
    data: dict[str, Any], report: OntologyValidationReport
) -> None:
    """Can ``ExtractionSchema.from_ontology`` actually read this ontology."""
    try:
        schema_cls = _semantica_attr(
            "semantica.semantic_extract.schema", "ExtractionSchema"
        )
        schema = schema_cls.from_ontology(data)
        if not schema.concepts:
            report.errors.append("本体解析后没有任何可用概念，抽取会被全部拦掉。")
        if not schema.predicates:
            report.warnings.append("本体没有任何关系（properties），只能抽实体、抽不出关系。")
    except Exception as exc:  # noqa: BLE001 - the message is the payload
        report.errors.append(f"本体无法被抽取器加载：{type(exc).__name__}: {exc}")


def _dedupe(report: OntologyValidationReport) -> None:
    """Collapse identical messages, keeping the first (highest-severity) one."""
    seen: set[str] = set()
    for bucket in (report.errors, report.warnings):
        kept: list[str] = []
        for message in bucket:
            if message in seen:
                continue
            seen.add(message)
            kept.append(message)
        bucket[:] = kept


def validate_ontology_report(ontology: Any) -> OntologyValidationReport:
    """Validate an ontology with Semantica and split errors from warnings."""
    report = OntologyValidationReport()
    data = _as_ontology_dict(ontology, report)
    if data is None:
        return report

    if not _class_names(data):
        report.errors.append("本体没有任何类（classes）——抽取时所有实体都会被过滤掉。")

    questions = _competency_questions(data)
    try:
        _add_semantica_findings(data, questions, report)
    except ImportError:
        _add_legacy_structure_findings(data, report)
    except Exception as exc:  # noqa: BLE001 - never crash the panel over a gate bug
        report.warnings.append(f"Semantica 本体校验未完成：{type(exc).__name__}: {exc}")
        _add_legacy_structure_findings(data, report)

    _check_extraction_consumer(data, report)
    if not questions:
        report.warnings.append("建议补充能力问题（competency_questions）——它同时是本体覆盖度的验收标准。")
    _dedupe(report)
    return report


def validate_ontology(ontology: Any) -> list[str]:
    """Return human-readable problems; an empty list means it is usable.

    Errors first, then warnings; both are shown in the operator panel (the
    warnings are prefixed/labelled) so an existing ontology is never blocked
    by a stylistic suggestion.
    """
    return validate_ontology_report(ontology).issues


def _require_ontology_dict(ontology: Any) -> dict[str, Any]:
    if isinstance(ontology, str):
        ontology = json.loads(ontology, strict=False)
    if not isinstance(ontology, dict):
        raise ValueError("本体必须是一个 JSON 对象")
    return ontology


def ontology_to_shacl(ontology: Any) -> str:
    """Export Semantica SHACL shapes (turtle) for a stored ontology.

    Internal capability only -- no API endpoint exposes it yet, and running
    the shapes needs ``pyshacl``, which is not installed in the sidecar.
    """
    data = _require_ontology_dict(ontology)
    adapted = to_semantica_ontology(data)
    engine_cls = _semantica_attr("semantica.ontology.engine", "OntologyEngine")
    return engine_cls().to_shacl(adapted, base_uri=adapted.get("base_uri"))


def ontology_to_owl(ontology: Any, format: str = "turtle") -> str:
    """Export OWL (turtle by default) via ``OntologyEngine.to_owl``.

    Internal capability only -- no API endpoint exposes it yet.
    """
    data = _require_ontology_dict(ontology)
    engine_cls = _semantica_attr("semantica.ontology.engine", "OntologyEngine")
    return engine_cls().to_owl(to_semantica_ontology(data), format=format)
