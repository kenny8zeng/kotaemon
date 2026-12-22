"""Write OBIE entities/relations into the collection's FalkorDB graph.

Shape (additive on top of the existing ``GroveChunk`` nodes):

``GroveEntity``
    ``biz_id = {collection}:entity:{ontology_class}:{normalized_name}``,
    properties ``name`` / ``ontology_class`` / ``collection``. MERGE by
    ``biz_id`` keeps re-extraction and retries idempotent.

``MENTION``
    ``(GroveChunk)-[:MENTION]->(GroveEntity)``, MERGE so the same chunk
    re-extracted never adds a second edge.

ontology predicate edges
    ``(GroveEntity)-[:<safe predicate name>]->(GroveEntity)`` with
    ``collection`` + ``file_id`` properties so a file's relations can be
    cleaned up and are not duplicated on re-extraction. ``predicate`` keeps the
    original ontology name even when the relationship type had to be sanitized.

Connections go through ``pipelines._get_graph_store`` (same host/port cache
and connect discipline as the chunk-node leg); callers may inject a store for
tests. ``GroveChunk`` writes and their queries stay untouched.
"""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

ENTITY_LABEL = "GroveEntity"
MENTION_TYPE = "MENTION"

MERGE_ENTITIES_QUERY = f"""
UNWIND $rows AS row
MERGE (e:{ENTITY_LABEL} {{biz_id: row.biz_id}})
ON CREATE SET e.name = row.name, e.ontology_class = row.ontology_class,
              e.collection = row.collection
ON MATCH SET e.name = row.name, e.ontology_class = row.ontology_class,
             e.collection = row.collection
"""

MERGE_MENTIONS_QUERY = f"""
UNWIND $rows AS row
MATCH (c:GroveChunk {{biz_id: row.chunk_biz_id}})
MATCH (e:{ENTITY_LABEL} {{biz_id: row.entity_biz_id}})
MERGE (c)-[m:{MENTION_TYPE}]->(e)
ON CREATE SET m.collection = row.collection, m.file_id = row.file_id
ON MATCH SET m.collection = row.collection, m.file_id = row.file_id
"""


def merge_relations_query(relationship_type: str) -> str:
    """MERGE query for one sanitized ontology predicate type."""
    return f"""
UNWIND $rows AS row
MATCH (s:{ENTITY_LABEL} {{biz_id: row.subject_biz_id}})
MATCH (o:{ENTITY_LABEL} {{biz_id: row.object_biz_id}})
MERGE (s)-[r:`{relationship_type}` {{collection: row.collection,
                                 file_id: row.file_id}}]->(o)
ON CREATE SET r.predicate = row.predicate, r.chunk_biz_id = row.chunk_biz_id,
              r.confidence = row.confidence
ON MATCH SET r.predicate = row.predicate, r.chunk_biz_id = row.chunk_biz_id,
             r.confidence = row.confidence
"""


DELETE_FILE_MENTIONS_QUERY = f"""
MATCH (c:GroveChunk)-[m:{MENTION_TYPE}]->(e:{ENTITY_LABEL})
WHERE c.collection = $c AND c.file_id = $fid
DELETE m RETURN count(m)
"""

DELETE_FILE_RELATIONS_QUERY = f"""
MATCH (s:{ENTITY_LABEL})-[r]->(o:{ENTITY_LABEL})
WHERE r.collection = $c AND r.file_id = $fid AND type(r) <> '{MENTION_TYPE}'
DELETE r RETURN count(r)
"""

FIND_ORPHAN_ENTITIES_QUERY = f"""
MATCH (e:{ENTITY_LABEL})
WHERE e.collection = $c
OPTIONAL MATCH (c:GroveChunk)-[:{MENTION_TYPE}]->(e)
WITH e, count(c) AS mentions
WHERE mentions = 0
RETURN e.biz_id
"""

DELETE_ENTITY_BY_ID_QUERY = f"""
MATCH (e:{ENTITY_LABEL} {{biz_id: $biz_id}})
DETACH DELETE e RETURN count(e)
"""

DELETE_COLLECTION_ENTITIES_QUERY = f"""
MATCH (e:{ENTITY_LABEL}) WHERE e.collection = $c
DETACH DELETE e RETURN count(e)
"""

_UNSAFE_REL_CHARS = re.compile(r"[^0-9A-Za-z_]")
_WHITESPACE = re.compile(r"\s+")
#: Punctuation/quotes stripped from both ends of an entity name.
_EDGE_PUNCT = " \t\r\n\"'“”‘’「」『』《》〈〉【】〔〕()（）[]，,。.；;：:！!？?、·•—–-_/|~`"
#: Particles dropped from the end ("整车的" -> "整车"). Kept minimal on
#: purpose: aggressive rewriting would merge entities the ontology treats as
#: distinct.
_TRAILING_PARTICLES = ("的",)


def clean_entity_name(name: str) -> str:
    """Display form: trimmed, no edge punctuation/quotes, collapsed whitespace."""
    text = _WHITESPACE.sub(" ", str(name or "")).strip()
    while True:
        previous = text
        text = text.strip(_EDGE_PUNCT)
        for suffix in _TRAILING_PARTICLES:
            if text.endswith(suffix) and len(text) > len(suffix):
                text = text[: -len(suffix)].rstrip()
        text = text.strip(_EDGE_PUNCT)
        if text == previous:
            break
    return text


def normalize_entity_name(name: str) -> str:
    """Canonical entity name for the business key.

    Trim, strip edge punctuation/quotes, drop a trailing "的", collapse
    internal whitespace and lowercase ASCII (Chinese characters are unaffected
    by ``lower()`` and kept as written).
    """
    return clean_entity_name(name).lower()


def entity_biz_id(collection: str, ontology_class: str, name: str) -> str:
    """Unique business key of one entity node."""
    return f"{collection}:entity:{ontology_class}:{normalize_entity_name(name)}"


def safe_relationship_type(predicate: str) -> str:
    """Relationship type usable in Cypher for an ontology predicate name.

    Cypher relationship types are part of the query text (not parameters), so
    anything outside ``[0-9A-Za-z_]`` becomes ``_``. The original predicate is
    stored on the edge as a property.
    """
    cleaned = _UNSAFE_REL_CHARS.sub("_", str(predicate or "").strip())
    if not cleaned:
        return "RELATED"
    if cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    return cleaned


def _records(result: Any) -> list[list[Any]]:
    if isinstance(result, dict):
        return list(result.get("records") or [])
    return []


def _first_count(result: Any) -> int:
    records = _records(result)
    if not records or not records[0]:
        return 0
    try:
        return int(records[0][0])
    except (TypeError, ValueError):
        return 0


def _entity_fields(item: dict[str, Any]) -> tuple[str, str]:
    name = item.get("name")
    if name is None:
        name = item.get("text")
    ontology_class = item.get("ontology_class")
    if ontology_class is None:
        ontology_class = item.get("label")
    return str(name or "").strip(), str(ontology_class or "").strip()


class ObieGraphWriter:
    """Graph writer for one collection (FalkorDB via GraphStore)."""

    def __init__(self, collection: str, store: Any = None):
        self.collection = collection
        self._store = store

    def _graph(self) -> Any:
        if self._store is None:
            from ..pipelines import _get_graph_store

            self._store = _get_graph_store(self.collection)
        return self._store

    def _execute(self, query: str, params: dict[str, Any]) -> Any:
        return self._graph().execute_query(query, params)

    def write_chunk(
        self,
        file_id: str,
        chunk_biz_id: str,
        entities: list[dict[str, Any]],
        relations: list[dict[str, Any]],
    ) -> dict[str, int]:
        """MERGE one chunk's entities, MENTION edges and relation edges."""
        entity_rows: dict[str, dict[str, Any]] = {}
        for item in entities:
            raw_name, ontology_class = _entity_fields(item)
            name = clean_entity_name(raw_name)
            if not name or not ontology_class:
                continue
            biz_id = entity_biz_id(self.collection, ontology_class, name)
            if biz_id in entity_rows:
                continue
            entity_rows[biz_id] = {
                "biz_id": biz_id,
                "name": name,
                "ontology_class": ontology_class,
                "collection": self.collection,
            }

        mention_rows: list[dict[str, Any]] = []
        for biz_id in entity_rows:
            mention_rows.append(
                {
                    "chunk_biz_id": chunk_biz_id,
                    "entity_biz_id": biz_id,
                    "collection": self.collection,
                    "file_id": file_id,
                }
            )

        relation_rows: dict[str, list[dict[str, Any]]] = {}
        seen_relations: set[tuple[str, str, str]] = set()
        for item in relations:
            subject_name = clean_entity_name(str(item.get("subject") or ""))
            object_name = clean_entity_name(str(item.get("object") or ""))
            subject_class = str(item.get("subject_class") or "").strip()
            object_class = str(item.get("object_class") or "").strip()
            predicate = str(item.get("predicate") or "").strip()
            if not (
                subject_name
                and object_name
                and subject_class
                and object_class
                and predicate
            ):
                continue
            subject_biz_id = entity_biz_id(self.collection, subject_class, subject_name)
            object_biz_id = entity_biz_id(self.collection, object_class, object_name)
            key = (subject_biz_id, predicate, object_biz_id)
            if key in seen_relations:
                continue
            seen_relations.add(key)
            rel_type = safe_relationship_type(predicate)
            relation_rows.setdefault(rel_type, []).append(
                {
                    "subject_biz_id": subject_biz_id,
                    "object_biz_id": object_biz_id,
                    "predicate": predicate,
                    "confidence": float(item.get("confidence") or 1.0),
                    "chunk_biz_id": chunk_biz_id,
                    "collection": self.collection,
                    "file_id": file_id,
                }
            )

        if entity_rows:
            self._execute(MERGE_ENTITIES_QUERY, {"rows": list(entity_rows.values())})
        if mention_rows:
            self._execute(MERGE_MENTIONS_QUERY, {"rows": mention_rows})
        relation_total = 0
        for rel_type, rows in relation_rows.items():
            self._execute(merge_relations_query(rel_type), {"rows": rows})
            relation_total += len(rows)
        return {
            "entities": len(entity_rows),
            "mentions": len(mention_rows),
            "relations": relation_total,
        }

    def delete_orphan_entities(self) -> int:
        """Delete entity nodes of this collection with no MENTION left."""
        result = self._execute(FIND_ORPHAN_ENTITIES_QUERY, {"c": self.collection})
        deleted = 0
        for record in _records(result):
            if not record or not record[0]:
                continue
            result = self._execute(
                DELETE_ENTITY_BY_ID_QUERY, {"biz_id": str(record[0])}
            )
            deleted += _first_count(result)
        return deleted

    def delete_file_extraction(self, file_id: str) -> dict[str, int]:
        """Remove a file's MENTION edges, relation edges and orphan entities."""
        mentions = _first_count(
            self._execute(
                DELETE_FILE_MENTIONS_QUERY,
                {"c": self.collection, "fid": file_id},
            )
        )
        relations = _first_count(
            self._execute(
                DELETE_FILE_RELATIONS_QUERY,
                {"c": self.collection, "fid": file_id},
            )
        )
        entities = self.delete_orphan_entities()
        return {"mentions": mentions, "relations": relations, "entities": entities}

    def delete_collection_extraction(self) -> int:
        """Remove all entity nodes (and their edges) of this collection."""
        return _first_count(
            self._execute(DELETE_COLLECTION_ENTITIES_QUERY, {"c": self.collection})
        )
