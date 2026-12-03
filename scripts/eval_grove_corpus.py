"""Grove acceptance eval: 3-arm retrieval + end-to-end QA over a markdown corpus.

Corpus: a directory of Chinese markdown files (default: the bundled sample
corpus scripts/sample_docs; override with ``--corpus <dir>``). Ground truth: a
jsonl evalset (default: scripts/sample_docs/sample_evalset.jsonl; override with
``--evalset <path>``), one object per line:

    {"id": ..., "query": ..., "expected_file": ..., "anchor": ...,
     "answer_key": [...], "difficulty": ...}

where ``anchor`` is a substring of the answer chunk in the expected file and
``answer_key`` lists the facts an answer must contain. Both files are
parameters, so no corpus content is shipped inside the code.

Three retrieval arms, same corpus and same queries:

    A  qwen3-embedding-4b via the OpenAI-compatible /v1/embeddings endpoint,
       vector recall only (no reranking)
    B  the same vectors + qwen3-reranker-0.6b via /v1/rerank (rerank pool 16)
    C  local bge-small-zh-v1.5 (512-dim) + local ONNX bge-reranker-base, i.e.
       the current code default (KH_GROVE_EMBEDDING_PROVIDER=local,
       KH_SEMANTICA_RERANKER_BACKEND=onnx)

Each arm reads its own collection so arms cannot contaminate each other:
``grove_arm_a`` / ``grove_arm_b`` / ``grove_arm_c`` (faiss store under
KH_USER_DATA_DIR/semantica/, FalkorDB graph named after the collection).
Indexing runs once per embedding model: arm A builds ``grove_arm_a`` and
``grove_arm_b`` is a byte copy of that store (same embedder, same chunks ->
identical vectors, so re-embedding would only burn API calls); arm C indexes
with the local model. Arms are therefore independent at query time but share
the vector leg within an embedding model.

Metrics per arm (top-10 retrieved, chunk-level relevance = the normalized
``anchor`` occurs in the chunk text; markup ``[[ ]]`` / ``**`` and all
whitespace are stripped on both sides before matching):

    hit@1 / hit@5      relevant *chunk* in the top-1 / top-5
    file_hit@1/@5      a chunk from ``expected_file`` in the top-1 / top-5
    MRR                1 / rank of the first relevant chunk within the top-10
    p50 / p95          retrieval latency per query (embedding + rerank + search)

End-to-end QA (default: the best arm by hit@1, override with --qa-arm) runs
each query once: retrieve top-5 -> numbered context -> LLM answer with [n]
citations. Every Q&A row is scored twice:

    rule    answer_key coverage (each key phrase present after removing
            whitespace/punctuation) and citation correctness (the files behind
            the [n] markers == expected_file)
    judge   the same LLM as judge over query/answer/answer_key/expected_file,
            pass|fail + reason; disagreements with the rule verdict are listed

Usage (from the repo root; API base/key only from the environment):

    export GROVE_API_BASE="$API_BASE" GROVE_API_KEY="$API_KEY"
    nohup .venv/bin/python scripts/eval_grove_corpus.py \
        --out-dir "$OUT_DIR" > "$OUT_DIR/run.log" 2>&1 &

Repeatability: --stages all|retrieval|qa, --arms A,B,C, --limit N (queries),
--qa-limit N, --reuse-collections (skip indexing when the stores already
exist). Index ids 9921 (API embedding) / 9923 (local embedding) are reserved
in the app sqlite for this script; their tables and stores are dropped at the
start of every index build (fresh slate).
"""

import argparse
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
os.chdir(REPO_ROOT)  # theflow resolves flowsettings.py from the cwd

# Offline stubs, same rationale as smoke_semantica_poc.py: the token splitter is
# tiktoken-based and llama-index ships the punkt_tab cache; never let a flaky
# GitHub connection hang the run.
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
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

import nltk  # noqa: E402

nltk.download = lambda *args, **kwargs: True  # type: ignore[method-assign]

DEFAULT_CORPUS_DIR = REPO_ROOT / "scripts" / "sample_docs"
DEFAULT_EVALSET = REPO_ROOT / "scripts" / "sample_docs" / "sample_evalset.jsonl"
DEFAULT_OUT_DIR = Path(tempfile.gettempdir()) / "grove-eval"

#: sqlite index ids reserved for this script (README.grove.md reserved ids are
#: 9901/9902/9905/9906/9911/9912); the collection names, not these ids, are the
#: per-arm identifiers (store dir + FalkorDB graph).
INDEX_ID_API = 9921
INDEX_ID_LOCAL = 9923

COLLECTION_A = "grove_arm_a"
COLLECTION_B = "grove_arm_b"
COLLECTION_C = "grove_arm_c"

#: rerank candidate pool for the reranking arms (P2b r4 quality floor).
RERANK_POOL_SIZE = 16
#: truncation length of the local ONNX reranker (current code default).
RERANK_MAX_LENGTH = 256
#: reranker model name fragment each arm should have scored with (None = the
#: arm does not rerank, so ``reranked_by`` is expected to stay empty).
EXPECTED_RERANKER = {"A": None, "B": "qwen3-reranker", "C": "bge-reranker"}

#: metrics depth: MRR looks at the top-10, hit@k/file_hit@k at the top-5.
MRR_DEPTH = 10
TOP_K = 5

RETRIEVAL_SYSTEM_PROMPT = (
    "你是中文知识库问答助手。只能依据下面给出的资料回答，"
    "资料里没有的内容直接说明“资料未提及”，禁止编造。"
    "回答用中文，尽量简短（不超过 180 字），并在每个关键事实后用 [编号] 标注来源。"
)

JUDGE_SYSTEM_PROMPT = (
    "你是严格的知识库问答评审。输入包含：问题、待评回答、标准答案要点、期望来源文件。"
    "请判断两件事：(a) 回答是否覆盖了全部标准答案要点（数值/条件不得缺失或相反）；"
    "(b) 回答标注的引用来源是否就是期望来源文件。两项都满足才算 pass。"
    '只输出 JSON：{"pass": true 或 false, "reason": "一句话理由"}'
)

#: [n] citation markers; the model sometimes appends the subsection it copied
#: from the chunk ("[3.4]"), which still points at context block 3.
CITATION_RE = re.compile(r"\[(\d+)(?:\.\d+)?\]")
MARKUP_RE = re.compile(r"\[\[|\]\]|\*\*")


# --------------------------------------------------------------------------
# text normalization / matching
# --------------------------------------------------------------------------
def normalize_markup(text: str) -> str:
    """Strip [[ ]] / ** markup and all whitespace (chunk-level match basis)."""
    return "".join(MARKUP_RE.sub("", text or "").split())


def normalize_phrase(text: str) -> str:
    """Strip whitespace and punctuation (answer_key coverage basis)."""
    kept = []
    for ch in text or "":
        if ch.isspace():
            continue
        if unicodedata.category(ch).startswith("P"):
            continue
        kept.append(ch.lower())
    return "".join(kept)


def basename(rel_path: str) -> str:
    return Path(rel_path).name


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile (p50/p95 of a small sample, no interpolation)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(q * len(ordered)))
    return float(ordered[rank - 1])


# --------------------------------------------------------------------------
# corpus / evalset
# --------------------------------------------------------------------------
def load_corpus(corpus_dir: Path) -> list[Path]:
    files = sorted(p for p in corpus_dir.rglob("*.md") if p.is_file())
    if not files:
        raise SystemExit(f"no markdown files under {corpus_dir}")
    names = [p.name for p in files]
    duplicates = {n for n in names if names.count(n) > 1}
    if duplicates:
        # chunk metadata only carries the basename, so file-level metrics need
        # corpus-wide unique basenames.
        raise SystemExit(f"corpus basenames are not unique: {sorted(duplicates)}")
    return files


def load_evalset(evalset: Path, corpus_files: list[Path], limit: int) -> list[dict]:
    entries = [
        json.loads(line)
        for line in evalset.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    known = {p.name for p in corpus_files}
    missing = [
        entry["id"]
        for entry in entries
        if basename(entry["expected_file"]) not in known
    ]
    if missing:
        raise SystemExit(f"ground truth points outside the corpus: {missing}")
    return entries[:limit] if limit else entries


# --------------------------------------------------------------------------
# runtime configuration (flowsettings is read dynamically by the pipelines)
# --------------------------------------------------------------------------
def configure_api(api_base: str, api_key: str, embedding_model: str, rerank_model: str):
    from theflow.settings import settings as flowsettings

    flowsettings.KH_GROVE_EMBEDDING_API_BASE = api_base
    flowsettings.KH_GROVE_EMBEDDING_API_KEY = api_key
    flowsettings.KH_GROVE_EMBEDDING_MODEL = embedding_model
    flowsettings.KH_GROVE_RERANK_API_BASE = api_base
    flowsettings.KH_GROVE_RERANK_API_KEY = api_key
    flowsettings.KH_GROVE_RERANK_MODEL = rerank_model


def configure_embedding_provider(provider: str) -> None:
    from theflow.settings import settings as flowsettings

    flowsettings.KH_GROVE_EMBEDDING_PROVIDER = provider


def configure_rerank_backend(backend: str) -> None:
    from theflow.settings import settings as flowsettings

    flowsettings.KH_SEMANTICA_RERANKER_BACKEND = backend


# --------------------------------------------------------------------------
# index build / reuse
# --------------------------------------------------------------------------
def drop_index_sqlite(index_id: int) -> None:
    from sqlalchemy import text as sa_text
    from sqlalchemy.orm import Session

    from ktem.db.models import engine

    with Session(engine) as session:
        for table in (
            f"index__{index_id}__source",
            f"index__{index_id}__index",
            f"index__{index_id}__group",
        ):
            session.execute(sa_text(f"DROP TABLE IF EXISTS {table}"))
        session.commit()


def clear_collection(collection: str) -> None:
    """Remove a collection's faiss store dir and its GroveChunk graph nodes."""
    from ktem.index.file.semantica.pipelines import (
        _delete_collection_graph,
        _evict_graph_store,
        semantica_store_dir,
    )

    shutil.rmtree(semantica_store_dir(collection), ignore_errors=True)
    try:
        deleted = _delete_collection_graph(collection)
        print(f"[index] cleared graph {collection!r} ({deleted} chunk nodes)")
    except Exception as exc:  # noqa: BLE001 - graph leg is not used for retrieval
        _evict_graph_store(collection)
        print(f"[index] graph {collection!r} not cleared: {exc}")


def build_index(index_id: int, collection: str, files: list[Path], fresh: bool):
    """Index ``files`` into ``collection`` through the real indexing pipeline."""
    from ktem.index.file.semantica import SemanticaFileIndex
    from ktem.index.file.semantica.pipelines import semantica_store_dir

    if fresh:
        drop_index_sqlite(index_id)
        clear_collection(collection)

    index = SemanticaFileIndex(
        app=None,
        id=index_id,
        name=f"Grove eval {collection}",
        config={
            "supported_file_types": ".md, .txt",
            "private": True,
            "chunk_size": 0,
            "chunk_overlap": 0,
        },
    )
    index.on_create()
    index.on_start()

    indexing = index.get_indexing_pipeline({}, "admin")
    # the collection name (store dir + graph name), not the sqlite index id, is
    # what separates the arms
    indexing.collection_name = collection

    started = time.perf_counter()
    output_stream = indexing.stream([str(p) for p in files], reindex=True)
    while True:
        try:
            next(output_stream)
        except StopIteration as stop:
            file_ids, errors, _docs = stop.value
            break
    elapsed = time.perf_counter() - started
    ok_ids = [fid for fid in file_ids if fid]
    if len(ok_ids) != len(files) or any(err for err in errors):
        raise SystemExit(f"indexing failed: errors={[e for e in errors if e]}")
    print(
        f"[index] {collection}: {len(ok_ids)} files in {elapsed:.1f}s "
        f"store={semantica_store_dir(collection)}"
    )
    return index, ok_ids, elapsed


def existing_file_ids(index, files: list[Path]) -> list[str]:
    """file_ids of an already indexed corpus (name -> id from the Source table)."""
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from ktem.db.models import engine

    with Session(engine) as session:
        rows = session.execute(select(index._resources["Source"])).all()
    by_name = {row[0].name: row[0].id for row in rows}
    missing = [p.name for p in files if p.name not in by_name]
    if missing:
        raise SystemExit(f"files missing from the existing index: {missing}")
    return [by_name[p.name] for p in files]


def copy_store(src_collection: str, dst_collection: str) -> None:
    """Copy a faiss store dir (same embedding model -> identical vectors)."""
    from ktem.index.file.semantica.pipelines import semantica_store_dir

    src = semantica_store_dir(src_collection)
    dst = semantica_store_dir(dst_collection)
    if not Path(src, "store_data.json").is_file():
        raise SystemExit(f"cannot copy {src_collection}: {src} has no store_data.json")
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst)
    shutil.rmtree(Path(dst) / "__pycache__", ignore_errors=True)
    print(f"[index] {dst_collection} store copied from {src_collection} ({dst})")


def chunk_map(index, collection: str) -> dict[str, list[str]]:
    """file_name -> normalized chunk texts of one collection (diagnostics)."""
    from ktem.index.file.semantica.pipelines import (
        _get_vector_store,
        semantica_store_dir,
    )

    store = _get_vector_store(semantica_store_dir(collection))
    metadata = dict(store._backend_store.index.metadata)  # noqa: SLF001
    result: dict[str, list[str]] = {}
    for meta in metadata.values():
        name = meta.get("file_name", "")
        result.setdefault(name, []).append(normalize_markup(meta.get("text", "")))
    return result


def validate_anchors(entries: list[dict], chunks: dict[str, list[str]]) -> dict:
    """Anchor sanity check on the *chunk* granularity.

    An anchor that no single chunk contains (it straddles a chunk boundary, or
    the splitter dropped a table row) can never be retrieved, so its query is
    reported separately instead of silently counting as a retrieval miss.
    """
    missing, leaking = [], []
    for entry in entries:
        expected, anchor = basename(entry["expected_file"]), normalize_markup(
            entry["anchor"]
        )
        if not any(anchor in text for text in chunks.get(expected, [])):
            missing.append(entry["id"])
        for name, texts in chunks.items():
            if name != expected and any(anchor in text for text in texts):
                leaking.append(entry["id"])
                break
    return {"anchor_not_in_any_chunk": missing, "anchor_in_other_file": leaking}


# --------------------------------------------------------------------------
# retrieval arms
# --------------------------------------------------------------------------
def make_retriever(
    index,
    collection: str,
    file_ids: list[str],
    top_k: int,
    use_reranking: bool,
    pool_size: int,
):
    from ktem.index.file.semantica.pipelines import SemanticaRetrievalPipeline

    retriever = SemanticaRetrievalPipeline.get_pipeline(
        {"num_retrieval": top_k, "use_reranking": use_reranking}, {}, file_ids
    )
    retriever.Source = index._resources["Source"]
    retriever.Index = index._resources["Index"]
    retriever.VS = None
    retriever.DS = index._resources["DocStore"]
    retriever.FSPath = index._resources["FileStoragePath"]
    retriever.user_id = "admin"
    retriever.collection_name = collection
    retriever.rerank_pool_size = pool_size
    retriever.rerank_max_length = RERANK_MAX_LENGTH
    return retriever


def recall_rank_of(query: str, anchor: str, collection: str, depth: int) -> int:
    """Rank of the anchor chunk in the raw vector recall (no reranking).

    Separates the two ways a query can miss: the answer chunk was never in the
    vector candidate pool (embeddings/chunking) or the reranker pushed it out of
    the top-k. Uses the same vector-store call the pipeline makes, so the depth
    must match its candidate limit.
    """
    from ktem.index.file.semantica.pipelines import (
        _get_vector_store,
        semantica_store_dir,
    )

    store = _get_vector_store(semantica_store_dir(collection))
    results = store.search(query, limit=depth)
    for rank, result in enumerate(results, start=1):
        metadata = result.get("metadata") or {}
        if anchor in normalize_markup(metadata.get("text", "")):
            return rank
    return 0


def recall_depth(top_k: int) -> int:
    """Candidate depth the retrieval pipeline actually searches with."""
    from ktem.index.file.semantica.pipelines import (
        SEARCH_CANDIDATE_MAX,
        SEARCH_CANDIDATE_MIN,
        SEARCH_CANDIDATE_MULTIPLIER,
    )

    return min(
        max(top_k * SEARCH_CANDIDATE_MULTIPLIER, SEARCH_CANDIDATE_MIN),
        SEARCH_CANDIDATE_MAX,
    )


def rank_of(ranked_docs, predicate) -> int:
    for rank, doc in enumerate(ranked_docs, start=1):
        if predicate(doc):
            return rank
    return 0


def score_query(docs, entry: dict) -> dict:
    anchor = normalize_markup(entry["anchor"])
    expected = basename(entry["expected_file"])

    def chunk_relevant(doc) -> bool:
        return anchor in normalize_markup(doc.text or "")

    def from_expected_file(doc) -> bool:
        return basename(doc.metadata.get("file_name", "")) == expected

    chunk_rank = rank_of(docs, chunk_relevant)
    file_rank = rank_of(docs, from_expected_file)
    return {
        "chunk_rank": chunk_rank,
        "file_rank": file_rank,
        "hit@1": 1.0 if chunk_rank == 1 else 0.0,
        "hit@5": 1.0 if 1 <= chunk_rank <= TOP_K else 0.0,
        "file_hit@1": 1.0 if file_rank == 1 else 0.0,
        "file_hit@5": 1.0 if 1 <= file_rank <= TOP_K else 0.0,
        "mrr": (1.0 / chunk_rank) if 1 <= chunk_rank <= MRR_DEPTH else 0.0,
    }


def summarize_arm(arm: str, per_query: list[dict], index_seconds: float) -> dict:
    n = len(per_query)
    latencies = [row["latency_ms"] for row in per_query]
    return {
        "arm": arm,
        "queries": n,
        "hit@1": round(sum(r["hit@1"] for r in per_query) / n, 3),
        "hit@5": round(sum(r["hit@5"] for r in per_query) / n, 3),
        "file_hit@1": round(sum(r["file_hit@1"] for r in per_query) / n, 3),
        "file_hit@5": round(sum(r["file_hit@5"] for r in per_query) / n, 3),
        "mrr": round(sum(r["mrr"] for r in per_query) / n, 3),
        "latency_p50_ms": round(percentile(latencies, 0.50), 1),
        "latency_p95_ms": round(percentile(latencies, 0.95), 1),
        "index_seconds": round(index_seconds, 1),
        "rerank_fallbacks": sum(1 for r in per_query if r.get("rerank_fallback")),
    }


def run_arm(
    arm: str,
    retriever,
    file_ids: list[str],
    entries: list[dict],
    out_path: Path,
    status: dict,
    recall_probe: bool = False,
    recall_depth: int = 0,
) -> dict:
    warmup = retriever.run(entries[0]["query"], doc_ids=file_ids)  # untimed
    if not warmup:
        raise SystemExit(
            f"arm {arm}: warmup query returned no chunk; the collection's "
            "chunk metadata file_ids do not match the indexed file_ids "
            "(stale store?), re-index without --reuse-collections"
        )
    per_query = []
    with out_path.open("w", encoding="utf-8") as handle:
        for done, entry in enumerate(entries, start=1):
            started = time.perf_counter()
            docs = retriever.run(entry["query"], doc_ids=file_ids)
            elapsed_ms = (time.perf_counter() - started) * 1000
            scores = score_query(docs, entry)
            # reranked_by records the model that actually scored the candidates
            # (the api backend falls back to the local one on failure); the
            # local pipeline stamps the HF model id "BAAI/bge-reranker-base".
            expected_rerank = EXPECTED_RERANKER.get(arm)
            reranked_by = {doc.metadata.get("reranked_by") for doc in docs}
            # only misses need the attribution, and the probe costs one extra
            # embedding call (the chunk texts are compared, not re-embedded)
            recall_rank = (
                recall_rank_of(
                    entry["query"],
                    normalize_markup(entry["anchor"]),
                    retriever.collection_name,
                    recall_depth,
                )
                if recall_probe and scores["hit@5"] == 0
                else None
            )
            record = {
                "id": entry["id"],
                "query": entry["query"],
                "expected_file": entry["expected_file"],
                "difficulty": entry["difficulty"],
                "anchor": entry["anchor"],
                **scores,
                "latency_ms": round(elapsed_ms, 1),
                "recall_rank": recall_rank,
                "reranked_by": sorted(x for x in reranked_by if x),
                "rerank_fallback": bool(
                    expected_rerank
                    and reranked_by
                    and not any(expected_rerank in name for name in reranked_by)
                ),
                "topk": [
                    {
                        "rank": rank,
                        "file": basename(doc.metadata.get("file_name", "")),
                        "score": round(float(doc.score), 4),
                        "chunk_id": doc.metadata.get("chunk_id", ""),
                        "chunk_relevant": scores["chunk_rank"] == rank,
                        "text_head": normalize_markup(doc.text or "")[:80],
                    }
                    for rank, doc in enumerate(docs, start=1)
                ],
            }
            per_query.append(record)
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            status.update(
                stage=f"retrieval_{arm}",
                done=done,
                total=len(entries),
                updated=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
            write_status(status)
    return {"summary": summarize_arm(arm, per_query, status.get("index_seconds", 0))}


# --------------------------------------------------------------------------
# end-to-end QA
# --------------------------------------------------------------------------
def chat(api_base: str, api_key: str, model: str, messages: list[dict], timeout=180):
    """One OpenAI-compatible chat completion (returns the message text)."""
    import requests

    url = f"{api_base.rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0,
        "max_tokens": 700,
    }
    last_error = None
    for attempt in range(3):
        try:
            response = requests.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=timeout,
            )
            response.raise_for_status()
            body = response.json()
            return body["choices"][0]["message"]["content"] or ""
        except Exception as exc:  # noqa: BLE001 - retried, then surfaced
            last_error = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"chat completion failed after 3 attempts: {last_error}")


def build_qa_messages(query: str, docs) -> list[dict]:
    blocks = []
    for index, doc in enumerate(docs, start=1):
        name = doc.metadata.get("file_name", "unknown")
        blocks.append(f"[{index}] 文件：{name}\n{doc.text or ''}")
    user = "资料：\n\n" + "\n\n".join(blocks) + f"\n\n问题：{query}"
    return [
        {"role": "system", "content": RETRIEVAL_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def rule_score(answer: str, entry: dict, docs) -> dict:
    """answer_key coverage + citation correctness, both purely rule based."""
    normalized_answer = normalize_phrase(answer)
    key_hits = [
        key for key in entry["answer_key"] if normalize_phrase(key) in normalized_answer
    ]
    coverage = len(key_hits) / len(entry["answer_key"]) if entry["answer_key"] else 0.0
    tier = "完全覆盖" if coverage == 1.0 else ("部分覆盖" if key_hits else "未覆盖")

    cited_ranks = sorted({int(m) for m in CITATION_RE.findall(answer)})
    cited_files = []
    for rank in cited_ranks:
        if 1 <= rank <= len(docs):
            name = basename(docs[rank - 1].metadata.get("file_name", ""))
            if name not in cited_files:
                cited_files.append(name)
    expected = basename(entry["expected_file"])
    return {
        "answer_key_coverage": round(coverage, 3),
        "coverage_tier": tier,
        "answer_key_hits": key_hits,
        "answer_key_missed": [k for k in entry["answer_key"] if k not in key_hits],
        "cited_ranks": cited_ranks,
        "cited_files": cited_files,
        "citation_correct": bool(cited_files) and cited_files == [expected],
        "citation_has_expected": expected in cited_files,
    }


def judge_qa(api_base, api_key, llm_model, entry: dict, answer: str, rule: dict):
    messages = [
        {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"问题：{entry['query']}\n\n"
                f"标准答案要点：{json.dumps(entry['answer_key'], ensure_ascii=False)}\n\n"
                f"期望来源文件：{basename(entry['expected_file'])}\n\n"
                f"回答标注的引用文件：{json.dumps(rule['cited_files'], ensure_ascii=False)}\n\n"
                f"待评回答：\n{answer}\n\n"
                "只输出 JSON。"
            ),
        },
    ]
    raw = chat(api_base, api_key, llm_model, messages)
    match = re.search(r"\{.*\}", raw, re.S)
    verdict = None
    reason = raw.strip()[:300]
    if match:
        try:
            parsed = json.loads(match.group(0))
            verdict = bool(parsed.get("pass"))
            reason = str(parsed.get("reason", ""))[:300]
        except json.JSONDecodeError:
            verdict = None
    return {"judge_pass": verdict, "judge_reason": reason, "judge_raw": raw[:400]}


def run_qa(
    arm: str,
    retriever,
    file_ids: list[str],
    entries: list[dict],
    api_base: str,
    api_key: str,
    llm_model: str,
    out_path: Path,
    status: dict,
) -> dict:
    rows = []
    with out_path.open("w", encoding="utf-8") as handle:
        for done, entry in enumerate(entries, start=1):
            started = time.perf_counter()
            docs = retriever.run(entry["query"], doc_ids=file_ids)
            answer = chat(
                api_base, api_key, llm_model, build_qa_messages(entry["query"], docs)
            )
            qa_ms = (time.perf_counter() - started) * 1000
            rule = rule_score(answer, entry, docs)
            judged = judge_qa(api_base, api_key, llm_model, entry, answer, rule)
            rule_pass = rule["coverage_tier"] == "完全覆盖" and rule["citation_correct"]
            row = {
                "id": entry["id"],
                "query": entry["query"],
                "expected_file": entry["expected_file"],
                "difficulty": entry["difficulty"],
                "answer_key": entry["answer_key"],
                "answer": answer,
                "context_chunks": [
                    {
                        "rank": rank,
                        "file": basename(doc.metadata.get("file_name", "")),
                        "chunk_id": doc.metadata.get("chunk_id", ""),
                    }
                    for rank, doc in enumerate(docs, start=1)
                ],
                **rule,
                "rule_pass": rule_pass,
                **judged,
                "rule_vs_judge_agree": (
                    judged["judge_pass"] == rule_pass
                    if judged["judge_pass"] is not None
                    else None
                ),
                "latency_ms": round(qa_ms, 1),
            }
            rows.append(row)
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()
            status.update(
                stage="qa",
                done=done,
                total=len(entries),
                updated=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
            write_status(status)

    n = len(rows)
    tiers = {
        tier: sum(1 for row in rows if row["coverage_tier"] == tier)
        for tier in ("完全覆盖", "部分覆盖", "未覆盖")
    }
    judged_rows = [row for row in rows if row["judge_pass"] is not None]
    disagreements = [
        {
            "id": row["id"],
            "query": row["query"],
            "answer": row["answer"][:200],
            "coverage_tier": row["coverage_tier"],
            "answer_key_missed": row["answer_key_missed"],
            "cited_files": row["cited_files"],
            "expected_file": row["expected_file"],
            "rule_pass": row["rule_pass"],
            "judge_pass": row["judge_pass"],
            "judge_reason": row["judge_reason"],
        }
        for row in rows
        if row["rule_vs_judge_agree"] is False
    ]
    return {
        "arm": arm,
        "queries": n,
        "coverage_tiers": tiers,
        "mean_answer_key_coverage": round(
            sum(row["answer_key_coverage"] for row in rows) / n, 3
        ),
        "citation_correct_rate": round(
            sum(1 for row in rows if row["citation_correct"]) / n, 3
        ),
        "citation_has_expected_rate": round(
            sum(1 for row in rows if row["citation_has_expected"]) / n, 3
        ),
        "no_citation": sum(1 for row in rows if not row["cited_files"]),
        "rule_pass_rate": round(sum(1 for row in rows if row["rule_pass"]) / n, 3),
        "judge_pass_rate": (
            round(
                sum(1 for row in judged_rows if row["judge_pass"]) / len(judged_rows), 3
            )
            if judged_rows
            else None
        ),
        "judge_unparsed": n - len(judged_rows),
        "rule_vs_judge_disagreements": len(disagreements),
        "disagreement_examples": disagreements[:3],
    }


# --------------------------------------------------------------------------
# status file (nohup supervision)
# --------------------------------------------------------------------------
def write_status(status: dict) -> None:
    path = Path(status["path"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--corpus",
        type=Path,
        default=DEFAULT_CORPUS_DIR,
        help="corpus directory of Chinese markdown docs "
        "(default: the bundled scripts/sample_docs)",
    )
    parser.add_argument(
        "--evalset",
        type=Path,
        default=DEFAULT_EVALSET,
        help="jsonl evalset (id/query/expected_file/anchor/answer_key); "
        "default: scripts/sample_docs/sample_evalset.jsonl",
    )
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--arms", default="A,B,C", help="comma separated arms")
    parser.add_argument("--stages", default="all", choices=["all", "retrieval", "qa"])
    parser.add_argument("--qa-arm", default="best", help="A|B|C|best")
    parser.add_argument("--limit", type=int, default=0, help="retrieval queries")
    parser.add_argument("--qa-limit", type=int, default=0, help="QA queries")
    parser.add_argument(
        "--reuse-collections", action="store_true", help="skip indexing when present"
    )
    parser.add_argument("--api-base", default="")
    parser.add_argument("--api-key", default="")
    parser.add_argument(
        "--recall-probe",
        default="B,C",
        help="arms whose retrieval misses get the raw vector-recall rank "
        "(attribution: never recalled vs reranked out of the top-k)",
    )
    parser.add_argument("--embedding-model", default="qwen3-embedding-4b")
    parser.add_argument("--rerank-model", default="qwen3-reranker-0.6b")
    parser.add_argument("--llm-model", default="qwen3.8-27b")
    args = parser.parse_args()

    arms = [a.strip().upper() for a in args.arms.split(",") if a.strip()]
    args.recall_probe = {
        a.strip().upper() for a in args.recall_probe.split(",") if a.strip()
    }
    unknown = set(arms) - {"A", "B", "C"}
    if unknown:
        raise SystemExit(f"unknown arms: {sorted(unknown)}")

    api_base = args.api_base or os.environ.get("GROVE_API_BASE", "")
    api_key = args.api_key or os.environ.get("GROVE_API_KEY", "")
    if ({"A", "B"} & set(arms) or args.stages in ("all", "qa")) and not (
        api_base and api_key
    ):
        raise SystemExit(
            "API base/key missing: set GROVE_API_BASE / GROVE_API_KEY in the "
            "environment (keys must never be written into a file)"
        )

    args.out_dir.mkdir(parents=True, exist_ok=True)
    status = {
        "path": str(args.out_dir / "status.json"),
        "stage": "init",
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    write_status(status)

    configure_api(api_base, api_key, args.embedding_model, args.rerank_model)

    files = load_corpus(args.corpus)
    entries = load_evalset(args.evalset, files, args.limit)
    print(f"[setup] corpus={len(files)} files, queries={len(entries)}")

    from ktem.index.file.semantica import SemanticaFileIndex
    from ktem.index.file.semantica.pipelines import semantica_store_dir

    summaries: dict[str, dict] = {}
    anchor_reports: dict[str, dict] = {}
    indexes: dict[str, tuple] = {}

    def ensure_index(kind: str):
        """('api'|'local') -> (index, file_ids, index_seconds, collection_source)"""
        if kind in indexes:
            return indexes[kind]
        if kind == "api":
            configure_embedding_provider("api")
            collection = COLLECTION_A
            index_id = INDEX_ID_API
        else:
            configure_embedding_provider("local")
            collection = COLLECTION_C
            index_id = INDEX_ID_LOCAL
        store_ready = Path(semantica_store_dir(collection), "store_data.json").is_file()
        if args.reuse_collections and store_ready:
            print(f"[index] {collection}: reusing existing store")
            index = SemanticaFileIndex(
                app=None, id=index_id, name=f"Grove eval {collection}", config={}
            )
            index.on_create()
            index.on_start()
            file_ids = existing_file_ids(index, files)
            index_seconds = 0.0
        else:
            index, file_ids, index_seconds = build_index(
                index_id, collection, files, fresh=True
            )
        indexes[kind] = (index, file_ids, index_seconds, collection)
        return indexes[kind]

    def arm_context(arm: str):
        """(index, file_ids, collection, use_reranking, index_seconds) of an arm.

        The embedding provider and the reranker backend are process-wide
        settings, so they are (re)applied every time an arm is used.
        """
        if arm == "A":
            index, file_ids, index_seconds, collection = ensure_index("api")
            configure_embedding_provider("api")
            configure_rerank_backend("onnx")  # arm A keeps the vector order
            return index, file_ids, collection, False, index_seconds
        if arm == "B":
            index, file_ids, index_seconds, _ = ensure_index("api")
            configure_embedding_provider("api")
            configure_rerank_backend("api")
            # arm B shares arm A's vectors: same chunks, same embedding model.
            # The copy must be refreshed whenever grove_arm_a was (re)indexed
            # in this process, because re-indexing assigns new file_ids and the
            # copied chunks would then be filtered out by doc_ids.
            if (
                index_seconds > 0
                or not Path(
                    semantica_store_dir(COLLECTION_B), "store_data.json"
                ).is_file()
            ):
                copy_store(COLLECTION_A, COLLECTION_B)
            return index, file_ids, COLLECTION_B, True, index_seconds
        index, file_ids, index_seconds, collection = ensure_index("local")
        configure_embedding_provider("local")
        configure_rerank_backend("onnx")
        return index, file_ids, collection, True, index_seconds

    try:
        if args.stages in ("all", "retrieval"):
            for arm in arms:
                status.update(stage=f"index_{arm}", done=0, total=0)
                write_status(status)
                index, file_ids, collection, use_reranking, index_seconds = arm_context(
                    arm
                )
                status["index_seconds"] = index_seconds
                write_status(status)

                if collection not in anchor_reports:
                    anchor_reports[collection] = validate_anchors(
                        entries, chunk_map(index, collection)
                    )
                    print(f"[check] anchors {collection}: {anchor_reports[collection]}")

                retriever = make_retriever(
                    index,
                    collection,
                    file_ids,
                    top_k=MRR_DEPTH,
                    use_reranking=use_reranking,
                    pool_size=RERANK_POOL_SIZE,
                )
                arm_result = run_arm(
                    arm,
                    retriever,
                    file_ids,
                    entries,
                    args.out_dir / f"retrieval_{arm}.jsonl",
                    status,
                    recall_probe=arm in args.recall_probe,
                    recall_depth=recall_depth(MRR_DEPTH),
                )
                summaries[arm] = arm_result["summary"]
                print(f"[arm {arm}] {json.dumps(summaries[arm], ensure_ascii=False)}")

        if args.stages in ("all", "qa"):
            qa_arm = args.qa_arm.upper()
            if qa_arm == "BEST":
                if not summaries:
                    raise SystemExit("--stages qa needs the retrieval stage: run all")
                qa_arm = max(
                    summaries,
                    key=lambda a: (summaries[a]["hit@1"], summaries[a]["mrr"]),
                )
            print(f"[qa] arm={qa_arm} (rule: 'best' = highest hit@1, then MRR)")
            index, file_ids, collection, use_reranking, index_seconds = arm_context(
                qa_arm
            )
            qa_entries = entries[: args.qa_limit] if args.qa_limit else entries
            retriever = make_retriever(
                index,
                collection,
                file_ids,
                top_k=TOP_K,
                use_reranking=use_reranking,
                pool_size=RERANK_POOL_SIZE,
            )
            qa_summary = run_qa(
                qa_arm,
                retriever,
                file_ids,
                qa_entries,
                api_base,
                api_key,
                args.llm_model,
                args.out_dir / "qa.jsonl",
                status,
            )
            summaries["qa"] = qa_summary
            print(f"[qa] {json.dumps(qa_summary, ensure_ascii=False)}")
    finally:
        status.update(
            stage="done" if sys.exc_info()[0] is None else "failed",
            updated=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        write_status(status)

    payload = {
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "corpus_dir": str(args.corpus),
        "evalset": str(args.evalset),
        "queries": len(entries),
        "embedding_model": args.embedding_model,
        "rerank_model": args.rerank_model,
        "llm_model": args.llm_model,
        "rerank_pool": RERANK_POOL_SIZE,
        "arms": summaries,
        "anchor_checks": anchor_reports,
    }
    (args.out_dir / "summary.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    if any(left in summaries for left in ("A", "B", "C")):
        print("\n=== retrieval arms (top-10 depth, chunk-level relevance) ===")
        header = (
            f"{'arm':4} {'hit@1':>6} {'hit@5':>6} {'file@1':>7} {'file@5':>7} "
            f"{'MRR':>6} {'p50ms':>8} {'p95ms':>8}"
        )
        print(header)
        for arm in ("A", "B", "C"):
            if arm not in summaries:
                continue
            s = summaries[arm]
            print(
                f"{arm:4} {s['hit@1']:>6} {s['hit@5']:>6} {s['file_hit@1']:>7} "
                f"{s['file_hit@5']:>7} {s['mrr']:>6} {s['latency_p50_ms']:>8} "
                f"{s['latency_p95_ms']:>8}"
            )
    print(f"\nout: {args.out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
