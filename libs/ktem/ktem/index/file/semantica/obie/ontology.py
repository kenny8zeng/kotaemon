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

``validate_ontology``
    Ontology dict -> readable problems, plus a check that
    ``ExtractionSchema.from_ontology`` can actually consume it. An ontology
    that parses but drops every entity is worse than no ontology, because the
    extraction looks like it ran.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List

__all__ = [
    "DEFAULT_ONTOLOGY_PROMPT",
    "SCENARIO_PLACEHOLDER",
    "OntologyError",
    "OntologyMissingScenario",
    "OntologyGenerationError",
    "GeneratedOntology",
    "generate_ontology",
    "validate_ontology",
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

    ontology: Dict[str, Any]
    issues: List[str] = field(default_factory=list)
    competency_questions: List[str] = field(default_factory=list)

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
        raise OntologyGenerationError(
            "本体生成需要配置模型服务，缺少：" + ", ".join(missing)
        )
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
        "模型没有返回可用的 JSON 本体。请重试，或在「本体生成 Prompt」里更明确地"
        "要求“只输出 JSON、不要任何解释文字”。"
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
        raise OntologyGenerationError(
            f"调用模型服务失败：{type(exc).__name__}"
        ) from exc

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
        issues = validate_ontology(ontology)
        return GeneratedOntology(
            ontology=ontology,
            issues=issues,
            competency_questions=list(ontology.get("competency_questions") or []),
        )

    assert last_error is not None
    raise last_error

    issues = validate_ontology(ontology)
    return GeneratedOntology(
        ontology=ontology,
        issues=issues,
        competency_questions=list(ontology.get("competency_questions") or []),
    )


def validate_ontology(ontology: Any) -> List[str]:
    """Return human-readable problems; an empty list means it is usable.

    Two layers, because they fail differently:

    * structural -- does it have classes, do relations point at known classes.
      These are the mistakes a model actually makes.
    * consumer -- can ``ExtractionSchema.from_ontology`` read it. An ontology
      that survives the structural check but yields zero concepts would gate
      every extraction away, which looks like "the model found nothing".
    """
    issues: List[str] = []

    if isinstance(ontology, str):
        try:
            # Same tolerant parse as generation: an operator pasting a JSON
            # block copied from the UI should not be rejected over a stray
            # newline inside a string.
            ontology = json.loads(ontology, strict=False)
        except json.JSONDecodeError:
            return ["本体不是合法 JSON。"]

    if not isinstance(ontology, dict):
        return ["本体必须是一个 JSON 对象。"]

    classes = ontology.get("classes") or []
    properties = ontology.get("properties") or []

    class_names = set()
    for item in classes:
        name = (
            (item.get("name") or item.get("label")) if isinstance(item, dict) else item
        )
        if name:
            class_names.add(str(name))
    if not class_names:
        issues.append("本体没有任何类（classes）——抽取时所有实体都会被过滤掉。")

    for prop in properties:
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
            issues.append(f"关系 {pname} 缺少 domain 或 range，无法校验抽取结果。")
        for endpoint in list(domain) + list(rng):
            endpoint = str(endpoint)
            # xsd:* and other literals are legitimately not classes.
            if endpoint.startswith("xsd:") or endpoint.startswith("http"):
                continue
            if endpoint not in class_names:
                issues.append(f"关系 {pname} 引用了未定义的类：{endpoint}")

    try:
        # Same lazy-import contract as pipelines.py: the sidecar venv is put on
        # sys.path by ensure_semantica_importable() before the import, because
        # semantica cannot live in the main environment (pydantic conflict).
        from ..syspath import ensure_semantica_importable

        ensure_semantica_importable()
        # Imported through importlib on purpose: semantica lives in the sidecar
        # venv, so neither the language server nor mypy can resolve it, even
        # though it is importable at run time (see syspath.py). A static
        # ``from ... import`` here would be a permanent false positive.
        import importlib

        ExtractionSchema = importlib.import_module(
            "semantica.semantic_extract.schema"
        ).ExtractionSchema

        schema = ExtractionSchema.from_ontology(ontology)
        if not schema.concepts:
            issues.append("本体解析后没有任何可用概念，抽取会被全部拦掉。")
        if not schema.predicates:
            issues.append("本体没有任何关系（properties），只能抽实体、抽不出关系。")
    except Exception as exc:  # noqa: BLE001 - the message is the payload
        issues.append(f"本体无法被抽取器加载：{type(exc).__name__}: {exc}")

    if not ontology.get("competency_questions"):
        issues.append(
            "建议补充能力问题（competency_questions）——它同时是本体覆盖度的验收标准。"
        )

    return issues
