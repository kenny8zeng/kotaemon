"""Deterministic gate between extraction output and the graph.

Wraps Semantica's ``SchemaValidator`` (exact-name matching against the
ontology's classes and predicates with domain/range) and adds the reasoning a
caller can log or show an operator:

* an entity whose ``label`` is not an ontology class is dropped;
* a relation whose predicate is unknown, whose endpoints are not in this
  chunk's entity list, or whose endpoint classes violate domain/range is
  rejected with a readable reason.

No LLM is involved here: the same raw extraction always yields the same
verdicts.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RejectedItem:
    """One dropped entity/relation with a human-readable reason."""

    kind: str  # "entity" | "relation"
    text: str
    reason: str

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "text": self.text, "reason": self.reason}


@dataclass
class ValidatedExtraction:
    """Kept objects plus rejected items for one chunk."""

    entities: list[Any] = field(default_factory=list)
    relations: list[Any] = field(default_factory=list)
    rejected: list[RejectedItem] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    entity_metrics: dict[str, Any] = field(default_factory=dict)
    relation_metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def rejected_total(self) -> int:
        return len(self.rejected)


def _semantica():
    from ..syspath import ensure_semantica_importable

    ensure_semantica_importable()
    # Imported dynamically because semantica lives in the sidecar venv
    # (see syspath.py); a static import would not resolve outside the app.
    types_module = importlib.import_module("semantica.semantic_extract.types")
    validator_module = importlib.import_module(
        "semantica.semantic_extract.schema_validator"
    )
    return types_module.Entity, types_module.Relation, validator_module.SchemaValidator


def to_objects(
    raw_entities: list[dict], raw_relations: list[dict], chunk: str
) -> tuple[list[Any], list[Any], list[RejectedItem]]:
    """Raw LLM dicts -> Semantica ``Entity`` / ``Relation`` objects.

    Relations whose subject/object is not among this chunk's entities cannot be
    checked against domain/range at all; they are returned separately as
    rejections instead of being silently counted as conforming.
    """
    Entity, Relation, _ = _semantica()

    entities: list[Any] = []
    by_text: dict[str, Any] = {}
    for raw in raw_entities:
        text = str(raw["text"])
        start = chunk.find(text)
        entity = Entity(
            text=text,
            label=str(raw["label"]),
            start_char=max(start, 0),
            end_char=(max(start, 0) + len(text)) if start >= 0 else 0,
            confidence=raw.get("confidence"),
        )
        entities.append(entity)
        by_text.setdefault(text.strip().lower(), entity)

    relations: list[Any] = []
    unresolved: list[RejectedItem] = []
    for raw in raw_relations:
        subject_text = str(raw["subject"]).strip()
        predicate = str(raw["predicate"]).strip()
        object_text = str(raw["object"]).strip()
        subject = by_text.get(subject_text.lower())
        obj = by_text.get(object_text.lower())
        if subject is None or obj is None:
            missing = []
            if subject is None:
                missing.append(f"主语 {subject_text}")
            if obj is None:
                missing.append(f"宾语 {object_text}")
            unresolved.append(
                RejectedItem(
                    kind="relation",
                    text=f"({subject_text}) -[{predicate}]-> ({object_text})",
                    reason="端点无法解析：" + "、".join(missing) + " 不在本次实体列表",
                )
            )
            continue
        relations.append(
            Relation(
                subject=subject,
                predicate=predicate,
                object=obj,
                confidence=float(raw.get("confidence") or 1.0),
                context=chunk[:200],
            )
        )
    return entities, relations, unresolved


def reject_reason(schema, relation) -> str | None:
    """Readable reason a relation violates the schema, or ``None`` if it passes."""
    pred = schema.predicates.get(relation.predicate)
    if pred is None:
        return f"谓词 {relation.predicate} 不在本体"
    if relation.subject.label not in schema.concepts:
        return f"主语类型 {relation.subject.label} 不在本体"
    if relation.object.label not in schema.concepts:
        return f"宾语类型 {relation.object.label} 不在本体"
    if pred.domain and relation.subject.label not in pred.domain:
        return (
            f"domain 违规：{relation.subject.label} 不属于 {sorted(pred.domain)}"
        )
    if pred.range and relation.object.label not in pred.range:
        return f"range 违规：{relation.object.label} 不属于 {sorted(pred.range)}"
    return None


def validate_extraction(
    schema,
    raw_entities: list[dict],
    raw_relations: list[dict],
    chunk_text: str,
) -> ValidatedExtraction:
    """Gate one chunk's raw extraction against the ontology schema."""
    _, _, SchemaValidator = _semantica()
    entities, relations, unresolved = to_objects(raw_entities, raw_relations, chunk_text)
    validator = SchemaValidator(schema)

    entity_result = validator.validate_entities(entities)
    relation_result = validator.validate_relations(relations)
    kept_entities = validator.filter_by_schema(entities)
    kept_relations = validator.filter_relations_by_schema(relations)

    kept_entity_ids = {id(item) for item in kept_entities}
    kept_relation_ids = {id(item) for item in kept_relations}

    rejected: list[RejectedItem] = []
    for entity in entities:
        if id(entity) in kept_entity_ids:
            continue
        rejected.append(
            RejectedItem(
                kind="entity",
                text=f"({entity.text}) :: {entity.label}",
                reason=f"类型 {entity.label} 不在本体",
            )
        )
    rejected.extend(unresolved)
    for relation in relations:
        if id(relation) in kept_relation_ids:
            continue
        reason = reject_reason(schema, relation) or "不符合本体约束"
        rejected.append(
            RejectedItem(
                kind="relation",
                text=(
                    f"({relation.subject.text}) -[{relation.predicate}]-> "
                    f"({relation.object.text})"
                ),
                reason=reason,
            )
        )

    counts = {
        "entities_raw": len(entities),
        "entities_kept": len(kept_entities),
        "entities_rejected": len(entities) - len(kept_entities),
        "relations_raw": len(raw_relations),
        "relations_resolved": len(relations),
        "relations_kept": len(kept_relations),
        "relations_rejected": len(relations) - len(kept_relations)
        + len(unresolved),
        "rejected_total": len(rejected),
    }
    return ValidatedExtraction(
        entities=kept_entities,
        relations=kept_relations,
        rejected=rejected,
        counts=counts,
        entity_metrics=dict(getattr(entity_result, "metrics", {}) or {}),
        relation_metrics=dict(getattr(relation_result, "metrics", {}) or {}),
    )
