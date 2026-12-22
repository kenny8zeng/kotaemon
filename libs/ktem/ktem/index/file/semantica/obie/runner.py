"""Orchestrate one OBIE extraction run over a set of chunks.

Shared by the indexing hook (``semantica/pipelines.py``) and the backfill
script (``scripts/obie_extract_kb.py``):

    chunk text -> prompt (ontology vocabulary injected) -> OpenAI-compatible
    model -> JSON parse -> SchemaValidator gate -> MERGE into FalkorDB ->
    ``obie.complete`` structured event.

Guardrails live here: a run never touches more than ``GROVE_OBIE_MAX_CHUNKS``
chunks, stops submitting new work after ``GROVE_OBIE_RUN_TIMEOUT`` seconds, and
extracts at most ``GROVE_OBIE_CONCURRENCY`` chunks in parallel. A failed chunk
is counted and logged; it never fails the batch (the vector leg stays usable).
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from ..logging import log_event
from .extractor import (
    ObiChatClient,
    ObiExtractionError,
    build_extraction_prompt,
    extraction_schema_from_ontology,
    obi_model_config,
    obie_concurrency,
    obie_max_chunks,
    obie_run_timeout_seconds,
    ontology_glosses,
    ontology_prompt_block,
)
from .validator import ValidatedExtraction, validate_extraction
from .writer import ObieGraphWriter

logger = logging.getLogger(__name__)

#: How many rejected examples a run keeps in its stats (for reports/logs).
MAX_REJECTED_EXAMPLES = 20


@dataclass(frozen=True)
class ObieChunk:
    """One chunk to extract, already carrying its graph coordinates."""

    chunk_biz_id: str
    text: str
    file_id: str = ""


@dataclass
class ExtractionStats:
    """Counters of one run (the payload of ``obie.complete``)."""

    chunks: int = 0
    chunks_skipped: int = 0
    chunks_failed: int = 0
    entities: int = 0
    relations: int = 0
    rejected: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    write_errors: int = 0
    ms: float = 0.0
    skipped_reason: str = ""
    rejected_examples: list[str] = field(default_factory=list)

    @property
    def tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


def _rejection_line(item: Any) -> str:
    return f"[{item.kind}] {item.text} — {item.reason}"


def _extract_one(client: ObiChatClient, ontology_block: str, schema, chunk: ObieChunk):
    prompt = build_extraction_prompt(chunk.text, ontology_block)
    raw = client.extract_json(prompt)
    validated = validate_extraction(
        schema,
        raw.get("entities") or [],
        raw.get("relations") or [],
        chunk.text,
    )
    return validated


def run_extraction(
    ontology: Any,
    chunks: list[ObieChunk],
    *,
    collection: str,
    store: Any = None,
    client: Any = None,
    emit_event: bool = True,
    reset_files: bool = False,
    cleanup_orphans: bool = False,
) -> ExtractionStats:
    """Extract every chunk and write the surviving entities/relations to the graph.

    ``client`` and ``store`` are injectable for tests. ``reset_files`` clears a
    file's previous extraction before writing the new results (used by the
    backfill script so a changed extraction cannot leave stale edges behind);
    the indexing hook relies on the existing delete path for that.
    """
    stats = ExtractionStats()
    started = time.perf_counter()
    if not chunks:
        return stats

    schema = extraction_schema_from_ontology(ontology)
    glosses = ontology_glosses(ontology)
    ontology_block = ontology_prompt_block(schema, glosses)

    if client is None:
        config = obi_model_config()
        if config is None:
            stats.skipped_reason = "model-not-configured"
            logger.warning(
                "OBIE extraction skipped: GROVE_OBIE_* / GROVE_CHAT_* model "
                "configuration is incomplete"
            )
            if emit_event:
                log_event(
                    "obie.complete",
                    level=logging.WARNING,
                    collection=collection,
                    file_id=None,
                    chunks=0,
                    entities=0,
                    relations=0,
                    rejected=0,
                    tokens=0,
                    ms=round((time.perf_counter() - started) * 1000, 1),
                    skipped=len(chunks),
                    reason=stats.skipped_reason,
                )
            return stats
        client = ObiChatClient(config)

    limit = max(1, obie_max_chunks())
    work = list(chunks)
    if len(work) > limit:
        stats.chunks_skipped += len(work) - limit
        logger.warning(
            "OBIE extraction truncated to %d/%d chunks (GROVE_OBIE_MAX_CHUNKS)",
            limit,
            len(work),
        )
        work = work[:limit]

    deadline = time.monotonic() + max(1.0, obie_run_timeout_seconds())
    concurrency = max(1, obie_concurrency())

    validated_results: list[tuple[ObieChunk, ValidatedExtraction]] = []
    with ThreadPoolExecutor(
        max_workers=concurrency, thread_name_prefix="grove-obie"
    ) as pool:
        cursor = 0
        while cursor < len(work):
            if time.monotonic() >= deadline:
                remaining = len(work) - cursor
                stats.chunks_skipped += remaining
                logger.warning(
                    "OBIE run timeout reached after %d chunks; %d chunk(s) skipped",
                    stats.chunks,
                    remaining,
                )
                break
            batch = work[cursor : cursor + concurrency]
            cursor += len(batch)
            futures = [
                (
                    chunk,
                    pool.submit(_extract_one, client, ontology_block, schema, chunk),
                )
                for chunk in batch
            ]
            for chunk, future in futures:
                try:
                    validated = future.result()
                except ObiExtractionError as exc:
                    stats.chunks_failed += 1
                    logger.warning(
                        "OBIE chunk %s extraction failed: %s",
                        chunk.chunk_biz_id,
                        exc,
                    )
                    continue
                except Exception as exc:  # noqa: BLE001 - keep the run alive
                    stats.chunks_failed += 1
                    logger.warning(
                        "OBIE chunk %s extraction failed: %s: %s",
                        chunk.chunk_biz_id,
                        type(exc).__name__,
                        exc,
                    )
                    continue
                validated_results.append((chunk, validated))

    for _chunk, validated in validated_results:
        stats.chunks += 1
        stats.entities += len(validated.entities)
        stats.relations += len(validated.relations)
        stats.rejected += validated.rejected_total
        for item in validated.rejected:
            if len(stats.rejected_examples) >= MAX_REJECTED_EXAMPLES:
                break
            stats.rejected_examples.append(_rejection_line(item))

    if validated_results:
        writer = ObieGraphWriter(collection, store=store)
        if reset_files:
            for file_id in sorted(
                {item.file_id for item, _ in validated_results if item.file_id}
            ):
                try:
                    writer.delete_file_extraction(file_id)
                except Exception as exc:  # noqa: BLE001 - graph write is best-effort
                    logger.warning("OBIE reset failed for file %s: %s", file_id, exc)
        for chunk, validated in validated_results:
            entity_rows = [
                {"name": entity.text, "ontology_class": entity.label}
                for entity in validated.entities
            ]
            relation_rows = [
                {
                    "subject": relation.subject.text,
                    "subject_class": relation.subject.label,
                    "predicate": relation.predicate,
                    "object": relation.object.text,
                    "object_class": relation.object.label,
                    "confidence": relation.confidence,
                }
                for relation in validated.relations
            ]
            try:
                writer.write_chunk(
                    chunk.file_id, chunk.chunk_biz_id, entity_rows, relation_rows
                )
            except Exception as exc:  # noqa: BLE001 - graph write is best-effort
                stats.write_errors += 1
                logger.warning(
                    "OBIE write failed for chunk %s: %s: %s",
                    chunk.chunk_biz_id,
                    type(exc).__name__,
                    exc,
                )
        if cleanup_orphans:
            try:
                writer.delete_orphan_entities()
            except Exception as exc:  # noqa: BLE001 - best-effort cleanup
                logger.warning("OBIE orphan cleanup failed: %s", exc)

    stats.prompt_tokens = int(getattr(client, "prompt_tokens", 0) or 0)
    stats.completion_tokens = int(getattr(client, "completion_tokens", 0) or 0)
    stats.calls = int(getattr(client, "calls", 0) or 0)
    stats.ms = round((time.perf_counter() - started) * 1000, 1)

    if emit_event:
        file_ids = {item.file_id for item, _ in validated_results if item.file_id}
        event_file_id = next(iter(file_ids)) if len(file_ids) == 1 else None
        log_event(
            "obie.complete",
            level=logging.WARNING
            if (stats.chunks_failed or stats.write_errors)
            else logging.INFO,
            collection=collection,
            file_id=event_file_id,
            files=len(file_ids),
            chunks=stats.chunks,
            entities=stats.entities,
            relations=stats.relations,
            rejected=stats.rejected,
            tokens=stats.tokens,
            prompt_tokens=stats.prompt_tokens,
            completion_tokens=stats.completion_tokens,
            calls=stats.calls,
            skipped=stats.chunks_skipped,
            failed=stats.chunks_failed,
            write_errors=stats.write_errors,
            ms=stats.ms,
        )
    return stats
