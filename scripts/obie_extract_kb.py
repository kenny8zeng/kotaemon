"""Backfill OBIE extraction for one existing knowledge base.

Reads the kb's ``obie_ontology`` from ``ktem__index``, walks the collection's
``GroveChunk`` nodes in FalkorDB and runs the same ontology-gated extraction
used by the indexing pipeline, MERGE-ing ``GroveEntity`` / ``MENTION`` /
predicate edges into the graph. Idempotent: MERGE keys are business ids and
the file's previous extraction is cleared before its new results are written.

Usage (inside the deployment container, where the model env is present):

    GB=/app/.venv/bin/python
    $GB scripts/obie_extract_kb.py --kb-id 2 --dry-run
    $GB scripts/obie_extract_kb.py --kb-id 2
    $GB scripts/obie_extract_kb.py --kb-id 2 --force   # ignore switch=false
    $GB scripts/obie_extract_kb.py --kb-id 2 --rebuild  # wipe the collection's
                                                        # entities/edges first

Credentials are never printed: the OpenAI-compatible endpoint comes from
``GROVE_OBIE_*`` (falling back to ``GROVE_CHAT_*``) and the key stays in the
request header.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (REPO_ROOT / "libs" / "ktem", Path("/app/libs/ktem")):
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))
os.chdir(REPO_ROOT)  # theflow resolves flowsettings.py from the cwd

CHUNK_QUERY = """
MATCH (n:GroveChunk) WHERE n.collection = $c
RETURN n.biz_id, n.text, n.file_id, n.file_name
"""

GRAPH_SUMMARY_QUERIES = {
    "entities": ("MATCH (e:GroveEntity) WHERE e.collection = $c RETURN count(e)"),
    "mentions": (
        "MATCH (c:GroveChunk)-[m:MENTION]->(e:GroveEntity) "
        "WHERE m.collection = $c RETURN count(m)"
    ),
    "relations": (
        "MATCH (a:GroveEntity)-[r]->(b:GroveEntity) "
        "WHERE r.collection = $c RETURN count(r)"
    ),
}


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="按本体回填一个知识库的实体/关系图（OBIE）")
    parser.add_argument("--kb-id", required=True, type=int, help="知识库 id（如 2）")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将处理的 chunk 数，不调用模型、不写图",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略 kb config 的 graph_retrieval_enabled=false（旧键 obie_enabled，本体仍需存在）",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="重抽前先清空该 collection 的 GroveEntity/MENTION/关系边（幂等）",
    )
    return parser.parse_args(argv)


def _count(store, query: str, collection: str) -> int:
    try:
        records = (store.execute_query(query, {"c": collection}) or {}).get(
            "records"
        ) or []
    except Exception:  # noqa: BLE001 - summary is informational
        return -1
    if not records or not records[0]:
        return 0
    try:
        return int(records[0][0])
    except (TypeError, ValueError):
        return -1


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    from ktem.api.index_store import (  # type: ignore  # noqa: E402
        load_index_row,
        semantica_collection_name,
        stored_ontology,
    )
    from ktem.graph_retrieval import (  # type: ignore  # noqa: E402
        GRAPH_RETRIEVAL_ENABLED,
        LEGACY_OBIE_ENABLED,
        resolve_graph_retrieval_enabled,
    )
    from ktem.index.file.semantica.obie.extractor import (  # type: ignore  # noqa: E402
        extraction_schema_from_ontology,
        obi_model_config,
        parse_ontology,
    )
    from ktem.index.file.semantica.obie.runner import (  # type: ignore  # noqa: E402
        ObieChunk,
        run_extraction,
    )
    from ktem.index.file.semantica.pipelines import (  # type: ignore  # noqa: E402
        _evict_graph_store,
        _get_graph_store,
    )

    try:
        row = load_index_row(str(args.kb_id))
    except Exception as exc:  # noqa: BLE001 - user-facing startup failure
        print(f"[kb{args.kb_id}] 读取 ktem__index 失败：{exc}", file=sys.stderr)
        return 2
    if row is None:
        print(f"[kb{args.kb_id}] 知识库不存在", file=sys.stderr)
        return 2

    config = dict(row.config or {})
    ontology = stored_ontology(config)
    if ontology is None:
        print(
            f"[kb{args.kb_id}] 缺少 config.obie_ontology（JSON 本体），无法抽取",
            file=sys.stderr,
        )
        return 2
    try:
        parse_ontology(ontology)
        schema = extraction_schema_from_ontology(ontology)
    except Exception as exc:  # noqa: BLE001 - bad ontology is a user-facing error
        print(f"[kb{args.kb_id}] 本体无法加载：{exc}", file=sys.stderr)
        return 2
    if not schema.concepts:
        print(f"[kb{args.kb_id}] 本体没有任何类，抽取会被全部拦掉", file=sys.stderr)
        return 2

    enabled = resolve_graph_retrieval_enabled(config)
    switch_key = (
        GRAPH_RETRIEVAL_ENABLED
        if GRAPH_RETRIEVAL_ENABLED in config
        else LEGACY_OBIE_ENABLED
    )
    if not enabled and not args.force:
        print(
            f"[kb{args.kb_id}] {switch_key}=false；加 --force 可忽略该开关回填",
            file=sys.stderr,
        )
        return 2
    if not enabled and args.force:
        print(f"[kb{args.kb_id}] --force 生效：忽略 {switch_key}=false")

    ontology_name = str(parse_ontology(ontology).get("name") or "<unnamed>")
    print(
        f"[kb{args.kb_id}] ontology={ontology_name}: {len(schema.concepts)} 类 / "
        f"{len(schema.predicates)} 关系 ({switch_key}={enabled})"
    )

    collection = semantica_collection_name(str(args.kb_id))
    try:
        store = _get_graph_store(collection)
        records = (store.execute_query(CHUNK_QUERY, {"c": collection}) or {}).get(
            "records"
        ) or []
    except Exception as exc:  # noqa: BLE001 - FalkorDB unreachable is fatal here
        _evict_graph_store(collection)
        print(
            f"[kb{args.kb_id}] 读取 {collection} 的 GroveChunk 失败：{exc}",
            file=sys.stderr,
        )
        return 2

    chunks = []
    for record in records:
        biz_id = str(record[0] or "")
        text = str(record[1] or "")
        file_id = str(record[2] or "")
        if not biz_id or not text:
            continue
        chunks.append(ObieChunk(chunk_biz_id=biz_id, text=text, file_id=file_id))
    chunks.sort(key=lambda chunk: (chunk.file_id, chunk.chunk_biz_id))
    files = sorted({chunk.file_id for chunk in chunks if chunk.file_id})
    print(
        f"[kb{args.kb_id}] {collection}: {len(chunks)} chunk(s), {len(files)} file(s)"
    )

    if not chunks:
        print(f"[kb{args.kb_id}] 没有可抽取的 GroveChunk，结束")
        return 0

    if args.dry_run:
        print(f"[dry-run] 将处理 {len(chunks)} 个 chunk（{len(files)} 个文件）；" "不调用模型、不写图")
        return 0

    if obi_model_config() is None:
        print(
            "[kb] 缺少 OBIE 模型配置：需要 GROVE_OBIE_API_BASE/KEY/MODEL "
            "或 GROVE_CHAT_API_BASE/KEY/MODEL",
            file=sys.stderr,
        )
        return 2

    if args.rebuild:
        from ktem.index.file.semantica.obie.writer import (  # type: ignore
            ObieGraphWriter,
        )

        try:
            cleared = ObieGraphWriter(
                collection, store=store
            ).delete_collection_extraction()
        except Exception as exc:  # noqa: BLE001 - rebuild cleanup is fatal here
            _evict_graph_store(collection)
            print(
                f"[kb{args.kb_id}] 清理旧抽取失败：{exc}",
                file=sys.stderr,
            )
            return 2
        print(
            f"[kb{args.kb_id}] rebuild: 已清理 {cleared} 个 GroveEntity" "（含 MENTION/关系边）"
        )

    started = time.perf_counter()
    try:
        stats = run_extraction(
            ontology,
            chunks,
            collection=collection,
            store=store,
            reset_files=True,
            cleanup_orphans=True,
        )
    except Exception as exc:  # noqa: BLE001 - report the real failure
        _evict_graph_store(collection)
        print(f"[kb{args.kb_id}] 抽取失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    elapsed = time.perf_counter() - started

    print(
        f"[kb{args.kb_id}] summary: chunks={stats.chunks} "
        f"entities={stats.entities} relations={stats.relations} "
        f"rejected={stats.rejected} tokens={stats.tokens} "
        f"(prompt={stats.prompt_tokens} completion={stats.completion_tokens}) "
        f"calls={stats.calls} failed={stats.chunks_failed} "
        f"skipped={stats.chunks_skipped} write_errors={stats.write_errors} "
        f"seconds={elapsed:.1f}"
    )
    for line in stats.rejected_examples[:5]:
        print(f"[kb{args.kb_id}] rejected: {line}")

    summary = {
        name: _count(store, query, collection)
        for name, query in GRAPH_SUMMARY_QUERIES.items()
    }
    print(
        f"[kb{args.kb_id}] graph: entities={summary['entities']} "
        f"mentions={summary['mentions']} relations={summary['relations']}"
    )
    if stats.chunks == 0 and chunks:
        print(f"[kb{args.kb_id}] 没有任何 chunk 抽取成功", file=sys.stderr)
        return 1
    return 1 if (stats.chunks_failed or stats.write_errors) else 0


if __name__ == "__main__":
    raise SystemExit(main())
