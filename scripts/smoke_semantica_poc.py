"""Grove P2a (r2a) end-to-end smoke test for the Semantica index type.

Indexes Chinese markdown docs (read-only) through the real
``SemanticaIndexingPipeline`` (vector leg + FalkorDB graph leg), then queries
the real ``SemanticaRetrievalPipeline`` with Chinese queries and asserts top-5
results carry file_name/file_id metadata. The graph leg is verified against
FalkorDB itself: GroveChunk node count must equal the chunk count and shrink in
sync when a file is deleted; indexing the same corpus twice must not double the
node count (MERGE discipline).

Usage (from the kotaemon repo root, repeatable):
    .venv/bin/python scripts/smoke_semantica_poc.py
    .venv/bin/python scripts/smoke_semantica_poc.py --corpus /path/to/md/docs

Notes:
    - ``--corpus`` defaults to the bundled sample corpus (scripts/sample_docs,
      self-authored demo documents); pass it once per extra corpus root.
      Candidate files are deduplicated by resolved path, so naming the same
      directory twice (relative + absolute) cannot index a file twice.
    - Uses index id 9901 in the app's sqlite (ktem_app_data) and reindexes on
      every run; the corpus is only read.
    - The retriever is obtained via its real ``get_pipeline`` classmethod; the
      gradio FileSelector glue around it cannot run headless.
    - The FalkorDB graph leg degrades gracefully: if the graph instance
      (KH_SEMANTICA_GRAPH_HOST/PORT) is unreachable, the vector leg still runs
      and the script reports the graph leg as SKIPPED.
    - The graph name equals the collection name (kh_index_9901); the fresh
      slate at step 1 wipes the GroveChunk nodes of that graph only.
"""

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
os.chdir(REPO_ROOT)  # theflow resolves flowsettings.py from the cwd

# Offline HF lookups: the embedding/rerank snapshots are local, so never let a
# HEAD check against the Hub stall or fail the smoke (same as the other smokes).
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

# Surface the T6 structured events (ktem.semantica logger) as single-line JSON.
logging.getLogger("ktem.semantica").addHandler(logging.StreamHandler(sys.stdout))
logging.getLogger("ktem.semantica").setLevel(logging.INFO)

# Use the punkt_tab tokenizer shipped with llama-index instead of letting
# nltk download it at runtime (direct GitHub access is blocked/reset here).
_nltk_cache = (
    Path(sys.prefix)
    / "lib"
    / "python3.10"
    / "site-packages"
    / "llama_index"
    / "core"
    / "_static"
    / "nltk_cache"
)
if _nltk_cache.is_dir():
    os.environ.setdefault("NLTK_DATA", str(_nltk_cache))

# The PoC path needs no nltk download (punkt_tab ships with llama-index and is
# on the nltk path above; the token splitter is tiktoken-based). Stub the
# downloader out so a flaky GitHub connection can never hang the smoke run.
import nltk  # noqa: E402

nltk.download = lambda *args, **kwargs: True  # type: ignore[method-assign]

#: Default corpus root (self-authored demo documents bundled with the repo).
SAMPLE_CORPUS = REPO_ROOT / "scripts" / "sample_docs"

SMOKE_INDEX_ID = 9901
SMOKE_INDEX_NAME = "Semantica Smoke"

#: Chinese queries over the bundled sample corpus (natural phrasing).
QUERIES = [
    "退货的运费由谁承担？",
    "同一订单同一商品可以换几次？",
    "PS-500 的额定容量是多少？",
    "市电充电需要多长时间充满？",
    "偏远地区配送要加收多少运费？",
    "电池的保修期是多长？",
]


def find_chinese_md_docs(roots: list[Path], limit: int) -> list[Path]:
    """Deterministically pick up to ``limit`` Chinese markdown docs.

    Candidates are deduplicated by resolved path and sorted: one directory
    reached through two spellings (relative on the command line, absolute from
    the default) must yield one candidate per file, otherwise the same document
    is indexed twice under the same basename.
    """
    candidates: list[Path] = []
    for root in roots:
        if root.is_dir():
            candidates.extend(root.rglob("*.md"))
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in sorted(candidates):
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(path)
    candidates = unique
    selected: list[Path] = []
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        cjk_chars = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        if cjk_chars >= 200:
            selected.append(path)
        if len(selected) >= limit:
            break
    return selected


def _failure_reason(err: str | None) -> str:
    """Per-file failure text, made readable when the exception message is empty."""
    if err:
        return err
    return "<exception with no message, see the pipeline traceback above>"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--corpus",
        action="append",
        type=Path,
        help="corpus root(s) of Chinese markdown docs "
        "(default: the bundled scripts/sample_docs)",
    )
    parser.add_argument("--num-files", type=int, default=12)
    parser.add_argument("--top-k", type=int, default=5)
    args = parser.parse_args()
    # argparse appends to a non-empty default, so a default list would scan the
    # bundled corpus a second time whenever the user also passes it.
    if not args.corpus:
        args.corpus = [SAMPLE_CORPUS]

    from ktem.index.file.semantica import SemanticaFileIndex
    from ktem.index.file.semantica.pipelines import (
        SemanticaRetrievalPipeline,
        _delete_graph_nodes_for_files,
        _get_graph_store,
        _get_vector_store,
        get_semantica_graph_endpoint,
        semantica_store_dir,
    )

    report: dict = {"queries_ok": 0, "queries_total": len(QUERIES)}

    # -- 0. index type registration sanity -------------------------------
    admin_settings = SemanticaFileIndex.get_admin_settings()
    assert "embedding" not in admin_settings, "embedding must be removed for Semantica"
    print(
        f"[0] SemanticaFileIndex registered, "
        f"admin settings keys: {sorted(admin_settings)}"
    )

    # -- 1. build the index object through the real class ----------------
    # fresh slate for repeatable runs: drop smoke tables + semantica store so
    # the faiss-vs-Index-rows invariants below hold without orphan history
    import shutil

    from ktem.db.models import engine
    from sqlalchemy import text as sa_text
    from sqlalchemy.orm import Session

    store_dir = semantica_store_dir(f"kh_index_{SMOKE_INDEX_ID}")
    with Session(engine) as session:
        for table in (
            f"index__{SMOKE_INDEX_ID}__source",
            f"index__{SMOKE_INDEX_ID}__index",
            f"index__{SMOKE_INDEX_ID}__group",
        ):
            session.execute(sa_text(f"DROP TABLE IF EXISTS {table}"))
        session.commit()
    shutil.rmtree(store_dir, ignore_errors=True)

    index = SemanticaFileIndex(
        app=None,
        id=SMOKE_INDEX_ID,
        name=SMOKE_INDEX_NAME,
        config={
            "supported_file_types": ".md, .txt",
            "private": True,
            "chunk_size": 0,
            "chunk_overlap": 0,
        },
    )
    index.on_create()
    index.on_start()
    collection_name = f"kh_index_{SMOKE_INDEX_ID}"
    store_dir = semantica_store_dir(collection_name)
    print(
        f"[1] index built: id={SMOKE_INDEX_ID} "
        f"collection={collection_name} store={store_dir}"
    )

    # -- 2. FalkorDB graph leg availability (+ fresh slate for the graph) --
    graph_store = None
    graph_available = False
    try:
        graph_store = _get_graph_store(collection_name)
        graph_available = True
        cleared = graph_store.execute_query(
            "MATCH (n:GroveChunk) DETACH DELETE n RETURN count(n)", {}
        )["records"][0][0]
        print(
            f"[2] FalkorDB graph leg reachable at {get_semantica_graph_endpoint()} "
            f"(graph {collection_name!r}); cleared {cleared} nodes for fresh slate"
        )
    except Exception as exc:
        print(
            f"[2] FalkorDB graph leg NOT reachable at "
            f"{get_semantica_graph_endpoint()} ({exc}); graph assertions skipped"
        )

    def count_graph_nodes() -> int:
        assert graph_store is not None
        result = graph_store.execute_query("MATCH (n:GroveChunk) RETURN count(n)", {})
        return int(result["records"][0][0])

    # -- 3. pick corpus ---------------------------------------------------
    files = find_chinese_md_docs(args.corpus, args.num_files)
    assert files, f"no Chinese md docs found under {args.corpus}"
    print(f"[3] corpus: {len(files)} Chinese md files")
    for path in files:
        print(f"    - {path}")

    # -- 4. index through the real indexing pipeline ----------------------
    indexing = index.get_indexing_pipeline({}, "admin")
    t0 = time.perf_counter()
    output_stream = indexing.stream([str(p) for p in files], reindex=True)
    while True:
        try:
            message = next(output_stream)
        except StopIteration as stop:
            file_ids, errors, _docs = stop.value
            break
        if message is not None and message.channel == "debug":
            print("   ", message.text)
    index_seconds = time.perf_counter() - t0

    # ``errors`` carries the exception text per file (None on success). Count by
    # position, not by truthiness: a bare ``AssertionError`` stringifies to "",
    # so a truthy count reported "success=0 errors=0" and hid the cause.
    n_success = sum(1 for fid in file_ids if fid)
    failures = [
        (path, err) for path, fid, err in zip(files, file_ids, errors) if not fid
    ]
    print(
        f"[4] indexing done in {index_seconds:.1f}s: "
        f"success={n_success} errors={len(failures)}"
    )
    for path, err in failures:
        print(f"    ! not indexed: {path}\n      reason: {_failure_reason(err)}")
    failure_detail = "; ".join(
        f"{path.name}: {_failure_reason(err)}" for path, err in failures
    )
    assert not failures, (
        f"need all {len(files)} files indexed, got {n_success}; " + failure_detail
    )

    # vector leg + docstore leg recorded in the Index table
    from sqlalchemy import select

    with Session(engine) as session:
        vector_rows = session.execute(
            select(index._resources["Index"]).where(
                index._resources["Index"].relation_type == "vector"
            )
        ).all()
        document_rows = session.execute(
            select(index._resources["Index"]).where(
                index._resources["Index"].relation_type == "document"
            )
        ).all()
    print(
        f"[4] Index table rows: vector={len(vector_rows)} document={len(document_rows)}"
    )
    assert len(vector_rows) > 0, "no vector rows recorded"

    vector_store = _get_vector_store(store_dir)
    n_vectors = vector_store.count()
    print(f"[4] semantica faiss store vectors: {n_vectors}")
    assert n_vectors >= len(vector_rows), "faiss store missing vectors"

    # graph leg: FalkorDB node count must equal the chunk (vector row) count
    if graph_available:
        n_graph_nodes = count_graph_nodes()
        report["graph_nodes_after_index"] = n_graph_nodes
        print(
            f"[4] FalkorDB GroveChunk nodes: {n_graph_nodes} "
            f"(vector rows: {len(vector_rows)})"
        )
        assert n_graph_nodes == len(
            vector_rows
        ), f"graph nodes {n_graph_nodes} != vector rows {len(vector_rows)}"
    else:
        print("[4] graph leg SKIPPED (FalkorDB unreachable); vector leg independent")

    # -- 4b. graph idempotency: MERGE must not double the node count --------
    if graph_available:
        n_nodes_round1 = count_graph_nodes()

        # direct double-MERGE through the production write path (same biz_id
        # twice must upsert, not duplicate; P2a probe d discipline)
        probe_pipeline = indexing.route(files[0])
        probe_file_id = "smoke-idempotency-probe"
        probe_chunks = [
            SimpleNamespace(
                text=f"merge-probe text {i}",
                doc_id=f"probe-chunk-{i}",
                metadata={"file_name": "probe.md", "page_label": ""},
            )
            for i in range(1, 4)
        ]
        probe_pipeline._merge_chunk_nodes(probe_file_id, probe_chunks)
        probe_pipeline._merge_chunk_nodes(probe_file_id, probe_chunks)
        n_after_double_merge = count_graph_nodes()
        assert n_after_double_merge == n_nodes_round1 + len(probe_chunks), (
            f"double MERGE changed node count: {n_nodes_round1} -> "
            f"{n_after_double_merge} (expected {n_nodes_round1 + len(probe_chunks)})"
        )
        cleaned = _delete_graph_nodes_for_files(collection_name, [probe_file_id])
        assert cleaned.get(probe_file_id) == len(
            probe_chunks
        ), f"probe cleanup deleted {cleaned.get(probe_file_id)} != {len(probe_chunks)}"
        assert count_graph_nodes() == n_nodes_round1, "probe cleanup left nodes behind"
        print(
            f"[4b] double MERGE idempotent (same biz_id twice): nodes stayed at "
            f"{n_nodes_round1} + {len(probe_chunks)} probe nodes, cleaned back "
            f"to {n_nodes_round1}"
        )

        # second full indexing round of the same corpus (reindex=True):
        # delete_file must clean the old file_ids' nodes, MERGE writes the new
        # ones -> total node count must stay flat, not double
        output_stream = indexing.stream([str(p) for p in files], reindex=True)
        while True:
            try:
                next(output_stream)
            except StopIteration as stop:
                file_ids_round2, errors_round2, _docs = stop.value
                break
        assert (
            sum(1 for err in errors_round2 if err) == 0
        ), f"unexpected reindex errors: {errors_round2}"
        file_ids = [fid for fid in file_ids_round2 if fid]
        n_nodes_round2 = count_graph_nodes()
        with Session(engine) as session:
            n_vector_rows_round2 = len(
                session.execute(
                    select(index._resources["Index"]).where(
                        index._resources["Index"].relation_type == "vector"
                    )
                ).all()
            )
        report["graph_nodes_after_round2"] = n_nodes_round2
        print(
            f"[4b] round-2 (same corpus reindexed) graph nodes: {n_nodes_round2} "
            f"(round 1: {n_nodes_round1}, round-2 vector rows: "
            f"{n_vector_rows_round2})"
        )
        # graph must match this round's chunk count exactly (no orphans from
        # round-1 file_ids, no MERGE duplicates)
        assert n_nodes_round2 == n_vector_rows_round2, (
            f"round-2 graph nodes {n_nodes_round2} != vector rows "
            f"{n_vector_rows_round2}"
        )
        # and must not double: re-chunking can legitimately shift the total by
        # +-1 chunk/file because llama_index TokenTextSplitter reserves a
        # metadata budget sized by the file_id's BPE token length (uuid4 ->
        # 21..35 tokens), which changes every reindex round. A MERGE/CREATE
        # regression would land at ~2x, far outside that jitter.
        assert n_nodes_round2 < 2 * n_nodes_round1, (
            f"node count doubled across identical reindex: "
            f"{n_nodes_round1} -> {n_nodes_round2} (MERGE discipline broken)"
        )

    # -- 5. Chinese retrieval through the real retriever ------------------
    # a corpus smaller than --top-k can only return one chunk per document
    expected_top_k = min(args.top_k, len(files))
    user_settings = {"num_retrieval": args.top_k}
    retriever = SemanticaRetrievalPipeline.get_pipeline(user_settings, {}, file_ids)
    retriever.Source = index._resources["Source"]
    retriever.Index = index._resources["Index"]
    retriever.VS = None
    retriever.DS = index._resources["DocStore"]
    retriever.FSPath = index._resources["FileStoragePath"]
    retriever.user_id = "admin"
    retriever.collection_name = collection_name

    all_results = []
    for query in QUERIES:
        t0 = time.perf_counter()
        docs = retriever.run(query, doc_ids=file_ids)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert (
            len(docs) == expected_top_k
        ), f"query {query!r}: expected top-{expected_top_k}, got {len(docs)}"
        for doc in docs:
            assert doc.text, f"query {query!r}: empty text in result"
            assert doc.metadata.get("file_name"), f"query {query!r}: missing file_name"
            assert doc.metadata.get("file_id"), f"query {query!r}: missing file_id"
            assert (
                doc.metadata["file_id"] in file_ids
            ), f"query {query!r}: file_id not in doc_ids"
        top = docs[0]
        all_results.append(
            {
                "query": query,
                "top1_file": top.metadata["file_name"],
                "top1_score": round(top.score, 4),
                "latency_ms": round(elapsed_ms, 1),
            }
        )
        print(
            f"[5] Q: {query}\n"
            f"    -> {len(docs)} docs in {elapsed_ms:.0f}ms; "
            f"top1={top.metadata['file_name']!r} score={top.score:.3f} "
            f"file_id={top.metadata['file_id'][:8]}... text={top.text[:40]!r}..."
        )
    report["retrieval"] = all_results
    report["queries_ok"] = len(QUERIES)

    # -- 6. UI-style deletion verification (FileIndexPage.delete_event path) --
    # Mirror libs/ktem/ktem/index/file/ui.py delete_event: delete Source row +
    # Index rows, then index._vs.delete(vs_ids) and docstore.delete(ds_ids).
    # The SemanticaVectorStoreFacade on index._vs must clean the vector leg.
    from sqlalchemy import delete as sa_delete

    with Session(engine) as session:
        source_row = session.execute(
            select(index._resources["Source"]).limit(1)
        ).first()
        target_file_id, target_file_name = source_row[0].id, source_row[0].name
        vs_ids, ds_ids = [], []
        index_rows = session.execute(
            select(index._resources["Index"]).where(
                index._resources["Index"].source_id == target_file_id
            )
        ).all()
        for each in index_rows:
            if each[0].relation_type == "vector":
                vs_ids.append(each[0].target_id)
            elif each[0].relation_type == "document":
                ds_ids.append(each[0].target_id)

    # BEFORE counts (fresh slate at step 1 guarantees faiss == vector rows)
    store = _get_vector_store(store_dir)
    n_vectors_before = store.count()
    n_graph_before = count_graph_nodes() if graph_available else None
    with Session(engine) as session:
        n_vector_rows_before = len(
            session.execute(
                select(index._resources["Index"]).where(
                    index._resources["Index"].relation_type == "vector"
                )
            ).all()
        )
    assert n_vectors_before == n_vector_rows_before, (
        f"precondition broken: faiss {n_vectors_before} != "
        f"vector rows {n_vector_rows_before}"
    )

    # UI-style deletion: rows first (as delete_event does), then the exact UI
    # calls on the index-level stores
    with Session(engine) as session:
        session.execute(
            sa_delete(index._resources["Source"]).where(
                index._resources["Source"].id == target_file_id
            )
        )
        session.execute(
            sa_delete(index._resources["Index"]).where(
                index._resources["Index"].source_id == target_file_id
            )
        )
        session.commit()
    index._vs.delete(vs_ids)
    index._docstore.delete(ds_ids)

    store_after = _get_vector_store(store_dir)
    n_vectors_after = store_after.count()
    with Session(engine) as session:
        n_vector_rows_after = len(
            session.execute(
                select(index._resources["Index"]).where(
                    index._resources["Index"].relation_type == "vector"
                )
            ).all()
        )
    n_graph_after = count_graph_nodes() if graph_available else None
    print(
        f"[6] UI-style delete of {target_file_name!r}: vs_ids={len(vs_ids)} "
        f"faiss {n_vectors_before}->{n_vectors_after}, "
        f"vector rows {n_vector_rows_before}->{n_vector_rows_after}, "
        f"graph nodes {n_graph_before}->{n_graph_after}"
    )
    assert (
        n_vectors_after == n_vector_rows_after
    ), f"orphan vectors: faiss {n_vectors_after} != vector rows {n_vector_rows_after}"
    assert n_vectors_after == n_vectors_before - len(
        vs_ids
    ), "facade did not delete the expected number of vectors"
    if graph_available:
        assert n_graph_after == n_graph_before - len(vs_ids), (
            f"graph nodes did not shrink in sync: {n_graph_before} -> "
            f"{n_graph_after} (deleted {len(vs_ids)} vectors)"
        )
        assert (
            n_graph_after == n_vector_rows_after
        ), f"graph nodes {n_graph_after} != remaining vector rows {n_vector_rows_after}"
    report["ui_delete_verify"] = {
        "file": target_file_name,
        "vs_ids": len(vs_ids),
        "faiss_after": n_vectors_after,
        "vector_rows_after": n_vector_rows_after,
        "graph_nodes_after": n_graph_after,
    }

    print("\nSMOKE OK: indexing + Chinese retrieval end-to-end passed")
    print(
        json.dumps(
            {k: v for k, v in report.items() if k != "retrieval"}, ensure_ascii=False
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
