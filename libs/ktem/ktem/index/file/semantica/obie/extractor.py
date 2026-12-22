"""Ontology-gated extraction: prompt rendering, LLM call and JSON parsing.

Semantica's own extraction side (``LLMExtraction``) does not take an ontology,
so the prompt is ours: the allowed entity classes and the allowed predicates
with their domain/range are rendered into every request. That is the step that
made entity conformance 100% in the OBIE experiment; ``SchemaValidator`` in
``validator.py`` is the deterministic gate behind it.

The LLM is an OpenAI-compatible ``/chat/completions`` endpoint. Configuration
defaults to the deployment's ``GROVE_CHAT_*`` variables and can be overridden
with ``GROVE_OBIE_*`` (model / base / key / concurrency / guardrails). Missing
configuration is reported by :func:`obi_model_config` returning ``None`` so the
caller can skip extraction without failing indexing.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

#: Per-request timeout for one chunk extraction (seconds).
DEFAULT_REQUEST_TIMEOUT = 60.0
#: Default parallelism inside one extraction run.
DEFAULT_CONCURRENCY = 2
#: Default upper bound of chunks extracted per run (indexing batch or backfill).
DEFAULT_MAX_CHUNKS = 200
#: Default wall-clock budget of one extraction run (seconds).
DEFAULT_RUN_TIMEOUT = 600.0

#: Chat request retried once: a gateway hiccup or a reply that is not JSON
#: should not drop the chunk from the graph.
DEFAULT_RETRIES = 1


class ObiExtractionError(RuntimeError):
    """The model call or response parsing failed after the retry."""


@dataclass(frozen=True)
class ObiModelConfig:
    """OpenAI-compatible endpoint chosen for OBIE extraction."""

    base_url: str
    api_key: str
    model: str


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def obi_model_config() -> ObiModelConfig | None:
    """Resolve the OBIE model endpoint, or ``None`` when it is incomplete.

    ``GROVE_OBIE_*`` wins over the deployment-wide ``GROVE_CHAT_*`` so OBIE can
    use a different model without changing answer synthesis.
    """
    base = _env("GROVE_OBIE_API_BASE") or _env("GROVE_CHAT_API_BASE")
    key = _env("GROVE_OBIE_API_KEY") or _env("GROVE_CHAT_API_KEY")
    model = _env("GROVE_OBIE_MODEL") or _env("GROVE_CHAT_MODEL")
    if not base or not key or not model:
        return None
    return ObiModelConfig(base_url=base.rstrip("/"), api_key=key, model=model)


def _env_number(name: str, default: float, minimum: float = 0.0) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("invalid %s=%r; using %s", name, raw, default)
        return default
    return max(value, minimum)


def obie_concurrency() -> int:
    """Chunks extracted in parallel inside one run (``GROVE_OBIE_CONCURRENCY``)."""
    return int(_env_number("GROVE_OBIE_CONCURRENCY", DEFAULT_CONCURRENCY, 1))


def obie_max_chunks() -> int:
    """Upper bound of chunks per run (``GROVE_OBIE_MAX_CHUNKS``)."""
    return int(_env_number("GROVE_OBIE_MAX_CHUNKS", DEFAULT_MAX_CHUNKS, 1))


def obie_run_timeout_seconds() -> float:
    """Wall-clock budget of one run (``GROVE_OBIE_RUN_TIMEOUT``)."""
    return _env_number("GROVE_OBIE_RUN_TIMEOUT", DEFAULT_RUN_TIMEOUT, 1.0)


def obie_request_timeout_seconds() -> float:
    """Timeout of one ``/chat/completions`` call (``GROVE_OBIE_TIMEOUT``)."""
    return _env_number("GROVE_OBIE_TIMEOUT", DEFAULT_REQUEST_TIMEOUT, 1.0)


# ---------------------------------------------------------------------------
# Ontology -> prompt vocabulary
# ---------------------------------------------------------------------------


def parse_ontology(ontology: Any) -> dict:
    """Normalize the stored ontology (JSON text or dict) to a dict."""
    if isinstance(ontology, Mapping):
        return dict(ontology)
    if isinstance(ontology, str):
        text = ontology.strip()
        if not text:
            raise ValueError("本体为空")
        try:
            parsed = json.loads(text, strict=False)
        except ValueError as exc:
            raise ValueError(f"本体不是合法 JSON：{exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("本体必须是一个 JSON 对象")
        return parsed
    raise ValueError("本体必须是一个 JSON 对象或 JSON 字符串")


def extraction_schema_from_ontology(ontology: Any):
    """Build Semantica's ``ExtractionSchema`` from the stored ontology JSON.

    Semantica lives in the sidecar venv; ``ensure_semantica_importable`` adds
    its site-packages to ``sys.path`` before the lazy import.
    """
    from ..syspath import ensure_semantica_importable

    ensure_semantica_importable()
    # Resolved dynamically: semantica lives in the sidecar venv (syspath.py),
    # not on the app environment's static import path.
    schema_module = importlib.import_module("semantica.semantic_extract.schema")
    return schema_module.ExtractionSchema.from_ontology(parse_ontology(ontology))


def ontology_glosses(ontology: Any) -> dict[str, str]:
    """Chinese gloss per class/predicate, for the prompt only.

    The gate matches names exactly, so the gloss never enters the schema: it
    only tells the model what each PascalCase/camelCase name means.
    """
    data = parse_ontology(ontology)
    glosses: dict[str, str] = {}
    for cls in data.get("classes") or []:
        if not isinstance(cls, Mapping):
            continue
        name = cls.get("name") or cls.get("label")
        if not name:
            continue
        label = str(cls.get("label") or "").strip()
        comment = str(cls.get("comment") or "").strip()
        glosses[str(name)] = " — ".join(part for part in (label, comment) if part)
    for prop in data.get("properties") or []:
        if not isinstance(prop, Mapping):
            continue
        name = prop.get("name") or prop.get("label")
        if not name:
            continue
        label = str(prop.get("label") or "").strip()
        comment = str(prop.get("comment") or "").strip()
        glosses[str(name)] = " — ".join(part for part in (label, comment) if part)
    return glosses


def ontology_prompt_block(schema, glosses: dict[str, str]) -> str:
    """Render the allowed types / predicates+domain+range block for the prompt."""
    lines = ["## 允许的实体类型（label 必须逐字使用这些名字）"]
    for concept in sorted(schema.concepts):
        gloss = glosses.get(concept, "")
        lines.append(f"- {concept}：{gloss}" if gloss else f"- {concept}")
    lines.append("")
    lines.append("## 允许的关系（predicate / domain / range 必须逐字使用）")
    for name in sorted(schema.predicates):
        pred = schema.predicates[name]
        dom = "|".join(sorted(pred.domain)) or "任意"
        rng = "|".join(sorted(pred.range)) or "任意"
        gloss = glosses.get(name, "")
        suffix = f"：{gloss}" if gloss else ""
        lines.append(f"- {name}[{dom} -> {rng}]{suffix}")
    return "\n".join(lines)


PROMPT_TEMPLATE = """你是知识图谱抽取器。只依据给定文本，按本体抽取实体与关系，输出严格 JSON。

{ontology}

## 硬约束
1. entity.label 必须逐字等于上面列出的某个类型名，不许自创、不许翻译。
2. relation.predicate 必须逐字等于上面列出的某个关系名。
3. 关系的 subject / object 必须是本次输出中已列出的实体 text。
4. relation 的 subject 类型必须等于 domain、object 类型必须等于 range；不满足就不要输出。
5. entity.text 必须是简洁规范的名词短语（建议 ≤20 字）：去掉整句、主谓宾和解释性从句，
   保留区分性限定与数字/单位；不要带引号、书名号或句号；同一实体在全文用同一种写法。
6. 实体只抽本体内类型的实例；本体未列出的品牌名、邮箱、URL 不抽。
7. 文本没写的信息不要脑补。

## entity.text 写法示例
- ✅「12 元基础运费」（不要写「未满额收取 12 元基础运费」）
- ✅「七天无理由退货」（不要写「商品自签收之日起支持七天无理由退货」）
- ✅「Soleil01 美国认证」（不要写「Soleil01 美国市场已通过 UL 2272 认证」）

## 输出格式
{{"entities":[{{"text":"30 个日历日","label":"TimeWindow","confidence":0.9}}],
  "relations":[{{"subject":"退货条款","predicate":"HAS_RETURN_WINDOW",
                 "object":"30 个日历日","confidence":0.9}}]}}

## 待抽取文本
{chunk}
"""


def build_extraction_prompt(chunk: str, ontology_block: str) -> str:
    return PROMPT_TEMPLATE.format(ontology=ontology_block, chunk=chunk)


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


def _strip_code_fence(text: str) -> str:
    text = (text or "").strip()
    if not text.startswith("```"):
        return text
    parts = text.split("```")
    body = parts[1] if len(parts) > 1 else text
    if body.lstrip().lower().startswith("json"):
        body = body.lstrip()[4:]
    return body.strip()


def first_json_value(text: str) -> dict | None:
    """Return the first usable JSON object in a model reply.

    Models wrap the JSON in prose, in a ```json fence, or emit raw newlines in
    string values; ``JSONDecoder(strict=False)`` accepts the last. Objects that
    carry ``entities`` / ``relations`` are preferred over incidental fragments
    such as a quoted example.
    """
    candidate = _strip_code_fence(text)
    decoder = json.JSONDecoder(strict=False)
    fallback: dict | None = None
    for index, char in enumerate(candidate):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(candidate, index)
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict):
            continue
        if "entities" in value or "relations" in value:
            return value
        if fallback is None:
            fallback = value
    return fallback


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def parse_extraction_response(text: str) -> dict | None:
    """Raw reply -> normalized ``{"entities": [...], "relations": [...]}``.

    Returns ``None`` when no JSON object can be recovered so the client can
    retry instead of silently treating a broken reply as "nothing found".
    """
    value = first_json_value(text)
    if value is None:
        return None
    entities: list[dict[str, Any]] = []
    for item in value.get("entities") or []:
        if not isinstance(item, Mapping):
            continue
        name = _clean_text(item.get("text"))
        label = _clean_text(item.get("label"))
        if not name or not label:
            continue
        entity: dict[str, Any] = {"text": name, "label": label}
        if item.get("confidence") is not None:
            entity["confidence"] = item.get("confidence")
        entities.append(entity)
    relations: list[dict[str, Any]] = []
    for item in value.get("relations") or []:
        if not isinstance(item, Mapping):
            continue
        subject = _clean_text(item.get("subject"))
        predicate = _clean_text(item.get("predicate"))
        obj = _clean_text(item.get("object"))
        if not subject or not predicate or not obj:
            continue
        relation: dict[str, Any] = {
            "subject": subject,
            "predicate": predicate,
            "object": obj,
        }
        if item.get("confidence") is not None:
            relation["confidence"] = item.get("confidence")
        relations.append(relation)
    return {"entities": entities, "relations": relations}


# ---------------------------------------------------------------------------
# OpenAI-compatible client
# ---------------------------------------------------------------------------


class ObiChatClient:
    """Minimal OpenAI-compatible client with token accounting and one retry.

    The API key only lives in the session's Authorization header; it is never
    logged or included in error messages.
    """

    def __init__(
        self,
        config: ObiModelConfig,
        *,
        timeout: float | None = None,
        retries: int = DEFAULT_RETRIES,
        retry_delay: float = 1.0,
        session: Any = None,
    ):
        self.base_url = config.base_url.rstrip("/")
        self.model = config.model
        self._timeout = (
            timeout if timeout is not None else obie_request_timeout_seconds()
        )
        self._retries = max(0, int(retries))
        self._retry_delay = retry_delay
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.calls = 0
        if session is None:
            import requests

            session = requests.Session()
            session.headers.update(
                {
                    "Authorization": f"Bearer {config.api_key}",
                    "Content-Type": "application/json",
                }
            )
        self._session = session

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def _complete(self, prompt: str) -> str:
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
        }
        response = self._session.post(
            f"{self.base_url}/chat/completions", json=payload, timeout=self._timeout
        )
        status = getattr(response, "status_code", 200)
        if status != 200:
            raise RuntimeError(f"HTTP {status}")
        body = response.json()
        usage = body.get("usage") or {}
        self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        self.completion_tokens += int(usage.get("completion_tokens") or 0)
        choices = body.get("choices") or []
        if not choices:
            raise RuntimeError("response has no choices")
        return ((choices[0].get("message") or {}).get("content")) or ""

    def extract_json(self, prompt: str) -> dict:
        """Send one prompt; return normalized entities/relations."""
        last_error = "unknown"
        for attempt in range(self._retries + 1):
            self.calls += 1  # counted per attempt: retries also cost tokens
            try:
                content = self._complete(prompt)
            except Exception as exc:  # noqa: BLE001 - retried, then reported
                last_error = f"{type(exc).__name__}: {exc}"[:200]
            else:
                parsed = parse_extraction_response(content)
                if parsed is not None:
                    return parsed
                last_error = "no-json-in-response"
            if attempt < self._retries:
                time.sleep(self._retry_delay)
        raise ObiExtractionError(f"模型调用失败（{self.model}）：{last_error}")
