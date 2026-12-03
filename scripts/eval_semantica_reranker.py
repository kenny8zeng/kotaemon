"""Grove P1b/P2b: reranker OFF/ON quality + latency comparison on a corpus.

Indexes the same Chinese md docs as scripts/smoke_semantica_poc.py (default:
the bundled scripts/sample_docs) into a dedicated eval collection
(kh_index_9902), then runs the real ``SemanticaRetrievalPipeline`` in these
arms:

    OFF      use_reranking=False, top_k=5            (P1a behaviour)
    DEFAULT  use_reranking=True with the *current code defaults*
             (pipelines.SEMANTICA_RERANKER_MAX_LENGTH / RERANK_POOL_SIZE),
             plus every ``--matrix`` arm for the P2b r4 latency sweep.
             A matrix arm looks like ``ml192-p16-th6``: reranker truncation
             length, rerank pool size, torch intra-op threads (0 = default).

Ground truth comes from a jsonl evalset (default:
scripts/sample_docs/sample_evalset.jsonl): each row carries a query, the
expected file and a unique anchor substring locating the answer chunk
(validated at runtime against the indexed chunks: the anchor must appear in the
expected file and in no other corpus file). A retrieved chunk "hits" when its
text contains the anchor; file-level hit@5 is reported as a secondary metric.

Usage (from the kotaemon repo root, repeatable):
    .venv/bin/python scripts/eval_semantica_reranker.py \
        --matrix ml192-p20-th8,ml160-p20-th8,ml128-p12-th8
    .venv/bin/python scripts/eval_semantica_reranker.py \
        --corpus /path/to/md/docs --evalset /path/to/evalset.jsonl

Note: the P2b r4 quality floor (hit@1 0.70) was calibrated on a larger eval
set; re-calibrate it when the evalset changes.
"""

import argparse
import json
import multiprocessing
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
os.chdir(REPO_ROOT)  # theflow resolves flowsettings.py from the cwd

# Offline stubs, same rationale as smoke_semantica_poc.py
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
import nltk  # noqa: E402

nltk.download = lambda *args, **kwargs: True  # type: ignore[method-assign]

import smoke_semantica_poc as smoke  # noqa: E402

EVAL_INDEX_ID = 9902

DEFAULT_CORPUS = REPO_ROOT / "scripts" / "sample_docs"
DEFAULT_EVALSET = DEFAULT_CORPUS / "sample_evalset.jsonl"


def load_evalset(path: Path) -> list[dict]:
    """{query, file, anchor} rows of a jsonl evalset.

    The evalset schema is the one of scripts/sample_docs/sample_evalset.jsonl:
    ``id`` / ``query`` / ``expected_file`` / ``anchor`` (+ optional fields that
    this script ignores). ``anchor`` is a substring of the answer chunk that
    occurs in the expected file and in no other corpus file.
    """
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        entries.append(
            {
                "query": row["query"],
                "file": Path(row["expected_file"]).name,
                "anchor": row["anchor"],
            }
        )
    if not entries:
        raise SystemExit(f"evalset {path} has no entries")
    return entries


def build_chunk_map(store_dir: str, file_names: list[str]) -> dict[str, list[str]]:
    """file_name -> [chunk texts] from the semantica store metadata (diagnostic)."""
    from ktem.index.file.semantica.pipelines import _get_vector_store

    store = _get_vector_store(store_dir)
    metadata_by_id: dict[str, dict] = store._backend_store.index.metadata
    chunk_map: dict[str, list[str]] = {name: [] for name in file_names}
    for meta in metadata_by_id.values():
        name = meta.get("file_name", "")
        if name in chunk_map:
            chunk_map[name].append(meta.get("text", ""))
    return chunk_map


def validate_ground_truth(entries: list[dict], chunk_map: dict[str, list[str]]) -> None:
    """Abort if an anchor is missing from its file or leaks into another file."""
    problems = []
    for entry in entries:
        expected, anchor = entry["file"], entry["anchor"]
        if not any(anchor in text for text in chunk_map.get(expected, [])):
            problems.append(f"anchor {anchor!r} not found in {expected}")
        for name, texts in chunk_map.items():
            if name != expected and any(anchor in text for text in texts):
                problems.append(f"anchor {anchor!r} also present in {name}")
    if problems:
        raise SystemExit(
            "ground truth anchors are not file-unique:\n  " + "\n  ".join(problems)
        )
    print(f"ground truth validated: {len(entries)} queries, file-unique anchors")


def metrics_for(ranked_docs, entry: dict) -> dict:
    """Anchor-chunk hit@1/hit@5/MRR (cap 5) + file-level hit@5."""
    anchor_rank = 0
    file_rank = 0
    for i, doc in enumerate(ranked_docs[:5], start=1):
        if not anchor_rank and entry["anchor"] in (doc.text or ""):
            anchor_rank = i
        if not file_rank and doc.metadata.get("file_name") == entry["file"]:
            file_rank = i
    return {
        "hit@1": 1.0 if anchor_rank == 1 else 0.0,
        "hit@5": 1.0 if 1 <= anchor_rank <= 5 else 0.0,
        "mrr": (1.0 / anchor_rank) if anchor_rank else 0.0,
        "file_hit@5": 1.0 if file_rank else 0.0,
        "latency_ms": 0.0,
    }


def run_arm(arm: str, retriever, file_ids: list[str], entries: list[dict]) -> dict:
    # warmup (model load / faiss handles) untimed
    retriever.run(entries[0]["query"], doc_ids=file_ids)

    results = []
    for entry in entries:
        t0 = time.perf_counter()
        docs = retriever.run(entry["query"], doc_ids=file_ids)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        m = metrics_for(docs, entry)
        m["latency_ms"] = elapsed_ms
        m["query"] = entry["query"]
        results.append(m)

    latencies = sorted(r["latency_ms"] for r in results)
    p50 = latencies[len(latencies) // 2]
    p95 = latencies[max(0, int(0.95 * len(latencies)) - 1)]
    summary = {
        "arm": arm,
        "hit@1": round(sum(r["hit@1"] for r in results) / len(results), 3),
        "hit@5": round(sum(r["hit@5"] for r in results) / len(results), 3),
        "mrr": round(sum(r["mrr"] for r in results) / len(results), 3),
        "file_hit@5": round(sum(r["file_hit@5"] for r in results) / len(results), 3),
        "latency_p50_ms": round(p50, 0),
        "latency_p95_ms": round(p95, 0),
    }
    return {"summary": summary, "per_query": results}


def make_retriever(
    index,
    file_ids: list[str],
    use_reranking: bool,
    pool_size: int,
    max_length: Optional[int] = None,
):
    """Build a SemanticaRetrievalPipeline wired to the eval index resources.

    ``max_length=None`` keeps the pipeline's code default (DEFAULT arm).
    """
    from ktem.index.file.semantica.pipelines import SemanticaRetrievalPipeline

    retriever = SemanticaRetrievalPipeline.get_pipeline(
        {"num_retrieval": 5, "use_reranking": use_reranking}, {}, file_ids
    )
    retriever.Source = index._resources["Source"]
    retriever.Index = index._resources["Index"]
    retriever.VS = None
    retriever.DS = index._resources["DocStore"]
    retriever.FSPath = index._resources["FileStoragePath"]
    retriever.user_id = "admin"
    retriever.collection_name = f"kh_index_{EVAL_INDEX_ID}"
    retriever.rerank_pool_size = pool_size
    if max_length is not None:
        retriever.rerank_max_length = max_length
    return retriever


MATRIX_SPEC_RE = re.compile(r"ml(\d+)-p(\d+)-th(\d+)$")


def parse_matrix(spec: str) -> list[dict]:
    """Parse --matrix arm specs: ``ml{tokens}-p{pool}-th{threads}`` (th0=auto)."""
    arms = []
    for token in [t.strip() for t in spec.split(",") if t.strip()]:
        match = MATRIX_SPEC_RE.match(token)
        if not match:
            raise SystemExit(f"bad --matrix arm spec: {token!r}")
        ml, pool, th = (int(g) for g in match.groups())
        arms.append({"label": token, "max_length": ml, "pool": pool, "threads": th})
    return arms


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--corpus",
        action="append",
        type=Path,
        help="corpus root(s) of Chinese markdown docs "
        "(default: the bundled scripts/sample_docs)",
    )
    parser.add_argument(
        "--evalset",
        type=Path,
        default=DEFAULT_EVALSET,
        help="jsonl evalset (id/query/expected_file/anchor); default: the "
        "bundled scripts/sample_docs/sample_evalset.jsonl",
    )
    parser.add_argument("--num-files", type=int, default=12)
    parser.add_argument(
        "--matrix",
        default="",
        help="comma-separated extra rerank arms, each ml{tokens}-p{pool}-th{threads} "
        "(e.g. ml128-p12-th6; th0 = torch default threads)",
    )
    args = parser.parse_args()
    # argparse appends to a non-empty default, so a default list would scan the
    # bundled corpus a second time whenever the user also passes it.
    if not args.corpus:
        args.corpus = [DEFAULT_CORPUS]
    matrix = parse_matrix(args.matrix)

    from ktem.index.file.semantica import SemanticaFileIndex
    from ktem.index.file.semantica.pipelines import semantica_store_dir

    files = smoke.find_chinese_md_docs(args.corpus, args.num_files)
    assert files, f"no Chinese md docs found under {args.corpus}"
    entries = load_evalset(args.evalset)
    print(f"corpus: {len(files)} Chinese md files, evalset: {len(entries)} queries")

    index = SemanticaFileIndex(
        app=None,
        id=EVAL_INDEX_ID,
        name="Semantica Eval",
        config={
            "supported_file_types": ".md, .txt",
            "private": True,
            "chunk_size": 0,
            "chunk_overlap": 0,
        },
    )
    index.on_create()
    index.on_start()
    store_dir = semantica_store_dir(f"kh_index_{EVAL_INDEX_ID}")

    indexing = index.get_indexing_pipeline({}, "admin")
    output_stream = indexing.stream([str(p) for p in files], reindex=True)
    while True:
        try:
            next(output_stream)
        except StopIteration as stop:
            file_ids, errors, _docs = stop.value
            break
    n_success = sum(1 for fid in file_ids if fid)
    print(f"indexing: success={n_success} errors={sum(1 for e in errors if e)}")
    assert n_success == len(files), "indexing failed"

    chunk_map = build_chunk_map(store_dir, [p.name for p in files])
    validate_ground_truth(entries, chunk_map)

    from ktem.index.file.semantica.pipelines import (
        RERANK_POOL_SIZE,
        SEMANTICA_RERANKER_MAX_LENGTH,
    )

    arms: list[tuple] = [
        ("OFF", make_retriever(index, file_ids, use_reranking=False, pool_size=0), 0),
        # DEFAULT = the current code defaults (SEMANTICA_RERANK_* constants)
        (
            "DEFAULT",
            make_retriever(
                index,
                file_ids,
                use_reranking=True,
                pool_size=RERANK_POOL_SIZE,
                max_length=SEMANTICA_RERANKER_MAX_LENGTH,
            ),
            0,
        ),
    ]
    for spec in matrix:
        arms.append(
            (
                spec["label"],
                make_retriever(
                    index,
                    file_ids,
                    use_reranking=True,
                    pool_size=spec["pool"],
                    max_length=spec["max_length"],
                ),
                spec["threads"],
            )
        )

    import torch

    print(
        "single-process check: "
        f"pid={os.getpid()} "
        f"main={multiprocessing.current_process().name == 'MainProcess'}"
    )
    all_arms = {}
    for arm, retriever, threads in arms:
        if threads:
            torch.set_num_threads(threads)
        print(
            f"\nrunning arm {arm} ... "
            f"(torch intra-op threads = {torch.get_num_threads()})"
        )
        all_arms[arm] = run_arm(arm, retriever, file_ids, entries)
        print(json.dumps(all_arms[arm]["summary"], ensure_ascii=False))

    print("\n=== comparison (anchor-chunk level, top_k=5) ===")
    header = (
        f"{'arm':16} {'hit@1':>6} {'hit@5':>6} {'MRR':>6} "
        f"{'fileH@5':>8} {'p50(ms)':>8} {'p95(ms)':>8}"
    )
    print(header)
    for arm, _retriever, _threads in arms:
        s = all_arms[arm]["summary"]
        print(
            f"{arm:16} {s['hit@1']:>6} {s['hit@5']:>6} {s['mrr']:>6} "
            f"{s['file_hit@5']:>8} {s['latency_p50_ms']:>8.0f} "
            f"{s['latency_p95_ms']:>8.0f}"
        )

    d = all_arms["DEFAULT"]["summary"]
    delta = d["hit@1"] - all_arms["OFF"]["summary"]["hit@1"]
    decision = (
        "DEFAULT ON"
        if d["hit@1"] >= 0.70 and d["latency_p50_ms"] <= 1000
        else "DEFAULT OFF (quality floor 0.70 / p50<=1000ms missed)"
    )
    print(
        f"\nP2b r4 gate on DEFAULT: hit@1={d['hit@1']} (floor 0.70), "
        f"p50={d['latency_p50_ms']:.0f}ms (target <=1000ms), "
        f"delta ON-OFF={delta:+.3f} -> {decision}"
    )
    print(
        json.dumps({k: v["summary"] for k, v in all_arms.items()}, ensure_ascii=False)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
