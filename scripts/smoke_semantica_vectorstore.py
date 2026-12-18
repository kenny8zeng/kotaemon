"""Grove P2a r2b smoke: standard File Collection "core swap" onto SemanticaVectorStore.

Builds a real ``ktem.index.file.FileIndex`` with ``KH_VECTORSTORE`` swapped to
``ktem.index.file.semantica.vectorstore.SemanticaVectorStore`` (Qdrant vectors +
FalkorDB ``GroveChunk`` mirror), then drives the official
IndexDocumentPipeline / DocumentRetrievalPipeline (all-default pipelines) over a
small Chinese markdown corpus and asserts:

    1. indexing lands in Qdrant (count == Index-table vector rows == graph nodes)
    2. Chinese queries through the official retrieval pipeline return chunks with
       file_name/file_id, scoped precisely by file selection (the real scope
       path: doc_ids=chunk_ids + filters=file_id IN)
    3. direct VS contract: (embeddings, scores, ids) triple aligned; filters
       (file_id IN) precise; ids/doc_ids point-id filtering; MMR and raw
       Chroma-syntax ``where`` raise NotImplementedError
    4. file deletion (official IndexPipeline.delete_file) shrinks Qdrant count
       and graph nodes in sync
    5. index deletion (official FileIndex.on_delete -> VS.drop) removes the
       Qdrant collection and the FalkorDB graph
    6. r2a leftover #2: SemanticaFileIndex.on_delete cleans the FalkorDB graph
       of its collection (no GroveChunk residue)

Usage (from the kotaemon repo root):
    .venv/bin/python scripts/smoke_semantica_vectorstore.py
    .venv/bin/python scripts/smoke_semantica_vectorstore.py \
        --corpus /path/to/md/docs --num-files 4

Notes:
    - ``--corpus`` defaults to the bundled sample corpus (scripts/sample_docs,
      self-authored demo documents); pass it once per extra corpus root. At
      least 3 Chinese markdown docs are needed.
    - Uses index ids 9905 (swapped File Collection) and 9906 (Semantica
      Collection) in the app's sqlite and reindexes on every run; Qdrant target
      is KH_SEMANTICA_QDRANT_URL (default http://127.0.0.1:6333), FalkorDB
      target is KH_SEMANTICA_GRAPH_HOST/PORT.
    - The embedding model is injected into the ktem embedding pool as
      "local_bge_zh" (offline BAAI/bge-small-zh-v1.5 snapshot, same local model
      as the Semantica PoC leg) because the default pool entry points at a
      remote OpenAI-compatible endpoint that is not reachable here. Everything
      else is the stock pipeline.
    - FileIndex.get_retriever_pipelines is mirrored manually (Source/Index/VS/
      DS wiring + selected ids) because the gradio FileSelector glue cannot run
      headless (same deviation as the r2a PoC smoke).
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
os.chdir(REPO_ROOT)  # theflow resolves flowsettings.py from the cwd

# Keep every HF lookup offline: the app venv's default embedding endpoint is
# unreachable, and HEAD-check retries would stall the smoke for minutes. The
# local bge-small-zh snapshot resolves from KH_HUB_CACHE (set by flowsettings).
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
# This smoke asserts a qdrant-backed deployment (counts, collection checks);
# the deployment backend stays an environment value, supplied here when unset.
os.environ.setdefault("GROVE_VECTOR_BACKEND", "qdrant")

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

from theflow.settings import settings as flowsettings  # noqa: E402

SMOKE_INDEX_ID = 9905
TASK_C_INDEX_ID = 9906
SWAP_COLLECTION = f"index_{SMOKE_INDEX_ID}"

#: Chinese queries over the bundled sample corpus.
QUERIES = [
    "退货的运费由谁承担？",
    "偏远地区配送要加收多少运费？",
    "电池的保修期是多长？",
]

RETRIEVER_SETTINGS = {
    "prioritize_table": False,
    "num_retrieval": 5,
    "mmr": False,
    "retrieval_mode": "hybrid",
    "use_reranking": False,
    "use_llm_reranking": False,
    "reranking_llm": "default",
}


def find_chinese_md_docs(roots: list[Path], limit: int) -> list[Path]:
    """Deterministically pick up to ``limit`` real Chinese markdown docs.

    Candidates are deduplicated by resolved path and sorted, so one directory
    reached through two spellings yields one candidate per file.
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


def bge_snapshot() -> str:
    """Resolve the local BAAI/bge-small-zh-v1.5 snapshot (no network)."""
    cache = os.environ.get("HF_HUB_CACHE") or str(
        Path(flowsettings.KH_APP_DATA_DIR) / "huggingface"
    )
    for base in (Path(cache), Path(cache) / "hub"):
        snapshots = base / "models--BAAI--bge-small-zh-v1.5" / "snapshots"
        if snapshots.is_dir():
            for snap in sorted(snapshots.iterdir()):
                if (snap / "config.json").exists():
                    return str(snap)
    raise RuntimeError("BAAI/bge-small-zh-v1.5 snapshot not found in HF cache")


def graph_chunk_count(graph_name: str, collection: str | None = None) -> int:
    """GroveChunk node count via a fresh FalkorDB connection (no stale cache)."""
    from ktem.index.file.semantica.pipelines import get_semantica_graph_endpoint
    from ktem.index.file.semantica.syspath import ensure_semantica_importable

    assert ensure_semantica_importable(), "semantica sidecar venv not found"
    from semantica.graph_store import GraphStore

    host, port = get_semantica_graph_endpoint()
    store = GraphStore(backend="falkordb", host=host, port=port, graph_name=graph_name)
    store.connect()
    if collection is None:
        result = store.execute_query("MATCH (n:GroveChunk) RETURN count(n)", {})
    else:
        result = store.execute_query(
            "MATCH (n:GroveChunk) WHERE n.collection=$c RETURN count(n)",
            {"c": collection},
        )
    return int(result["records"][0][0])


def drop_graph(graph_name: str) -> None:
    from ktem.index.file.semantica.pipelines import _delete_collection_graph

    try:
        _delete_collection_graph(graph_name)
    except Exception:
        pass  # graph absent on a fresh run is fine for a fresh slate


def vector_rows_by_file(index) -> dict[str, list[str]]:
    """{source_id: [vector row target_ids]} from the index's Index table."""
    from ktem.db.models import engine
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    grouped: dict[str, list[str]] = {}
    with Session(engine) as session:
        rows = session.execute(
            select(index._resources["Index"]).where(
                index._resources["Index"].relation_type == "vector"
            )
        ).all()
    for row in rows:
        grouped.setdefault(row[0].source_id, []).append(row[0].target_id)
    return grouped


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--corpus",
        action="append",
        type=Path,
        help="corpus root(s) of Chinese markdown docs "
        "(default: the bundled scripts/sample_docs)",
    )
    parser.add_argument("--num-files", type=int, default=4)
    parser.add_argument("--top-k", type=int, default=5)
    args = parser.parse_args()
    # argparse appends to a non-empty default, so a default list would scan the
    # bundled corpus a second time whenever the user also passes it.
    if not args.corpus:
        args.corpus = [REPO_ROOT / "scripts" / "sample_docs"]

    from ktem.db.models import engine
    from ktem.embeddings.manager import embedding_models_manager
    from ktem.index.file import FileIndex
    from ktem.index.file.pipelines import DocumentRetrievalPipeline
    from ktem.index.file.semantica.vectorstore import SemanticaVectorStore
    from llama_index.core.vector_stores.types import (
        FilterOperator,
        MetadataFilter,
        MetadataFilters,
        VectorStoreQueryMode,
    )
    from sqlalchemy import text as sa_text
    from sqlalchemy.orm import Session

    from kotaemon.base import DocumentWithEmbedding
    from kotaemon.embeddings.base import BaseEmbeddings

    report: dict = {}

    # -- 0. swap KH_VECTORSTORE onto SemanticaVectorStore ------------------
    # get_vectorstore deep-copies settings.KH_VECTORSTORE at call time, so the
    # in-process override below is exactly what the flowsettings example does.
    flowsettings.KH_VECTORSTORE = {
        "__type__": "ktem.index.file.semantica.vectorstore.SemanticaVectorStore",
    }
    print(f"[0] KH_VECTORSTORE swapped: {flowsettings.KH_VECTORSTORE}")

    qdrant_url = getattr(
        flowsettings, "KH_SEMANTICA_QDRANT_URL", "http://127.0.0.1:6333"
    )

    # -- 1. fresh slate: tables + Qdrant collection + FalkorDB graph -------
    with Session(engine) as session:
        for table in (
            f"index__{SMOKE_INDEX_ID}__source",
            f"index__{SMOKE_INDEX_ID}__index",
            f"index__{SMOKE_INDEX_ID}__group",
            f"index__{TASK_C_INDEX_ID}__source",
            f"index__{TASK_C_INDEX_ID}__index",
            f"index__{TASK_C_INDEX_ID}__group",
        ):
            session.execute(sa_text(f"DROP TABLE IF EXISTS {table}"))
        session.commit()
    # drop() removes every vector through the adapter (no backend admin API),
    # so the swap collection is emptied before the run.
    SemanticaVectorStore(collection_name=SWAP_COLLECTION).drop()
    drop_graph(SWAP_COLLECTION)
    drop_graph(f"kh_index_{TASK_C_INDEX_ID}")
    print(f"[1] fresh slate done (tables, Qdrant {SWAP_COLLECTION!r}, graphs)")

    # -- 2. local embedding into the ktem pool (offline bge-small-zh) ------
    from theflow import Param

    class LocalBGEEmbedding(BaseEmbeddings):
        """Offline BAAI/bge-small-zh-v1.5 (same local model as the PoC leg)."""

        snapshot: str = Param("", help="local snapshot dir of bge-small-zh-v1.5")

        @Param.auto(depends_on="snapshot")
        def model_(self):
            from sentence_transformers import SentenceTransformer

            return SentenceTransformer(self.snapshot, device="cpu")

        def invoke(self, text, *args, **kwargs) -> list[DocumentWithEmbedding]:
            input_ = self.prepare_input(text)
            vectors = self.model_.encode(
                [d.text or "" for d in input_],
                batch_size=32,
                normalize_embeddings=True,
                show_progress_bar=False,
            )
            return [
                DocumentWithEmbedding(content=doc, embedding=list(vec))
                for doc, vec in zip(input_, vectors)
            ]

        async def ainvoke(self, text, *args, **kwargs):
            return self.invoke(text, *args, **kwargs)

    embedding_models_manager._models["local_bge_zh"] = LocalBGEEmbedding(
        snapshot=bge_snapshot()
    )
    print("[2] embedding pool: injected local_bge_zh (offline bge-small-zh-v1.5)")

    # -- 3. corpus ----------------------------------------------------------
    files = find_chinese_md_docs(args.corpus, args.num_files)
    assert len(files) >= 3, f"need >=3 Chinese md docs, found {len(files)}"
    print(f"[3] corpus: {len(files)} Chinese md files")
    for path in files:
        print(f"    - {path}")

    # -- 4. index through the official FileIndex + IndexDocumentPipeline ----
    index = FileIndex(
        app=None,
        id=SMOKE_INDEX_ID,
        name="Swap Smoke",
        config={
            "supported_file_types": ".md, .txt",
            "private": True,
            "chunk_size": 0,
            "chunk_overlap": 0,
            "embedding": "local_bge_zh",
        },
    )
    index.on_create()
    index.on_start()
    assert isinstance(
        index._vs, SemanticaVectorStore
    ), f"expected swapped store, got {type(index._vs).__name__}"
    vs: SemanticaVectorStore = index._vs
    assert vs._collection_name == SWAP_COLLECTION
    print(
        f"[4] FileIndex built with swapped VS: "
        f"{type(vs).__name__} collection={SWAP_COLLECTION!r} url={qdrant_url}"
    )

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
    n_success = sum(1 for fid in file_ids if fid)
    n_errors = sum(1 for err in errors if err)
    print(
        f"[4] indexing done in {index_seconds:.1f}s: "
        f"success={n_success} errors={n_errors}"
    )
    assert n_success == len(files), f"indexing errors: {errors}"
    file_ids = [fid for fid in file_ids if fid]

    # -- 5. storage counts: Qdrant == vector rows == graph nodes ------------
    rows_by_file = vector_rows_by_file(index)
    n_vector_rows = sum(len(v) for v in rows_by_file.values())
    n_qdrant = vs.count()
    n_graph = graph_chunk_count(SWAP_COLLECTION)
    print(f"[5] vector rows={n_vector_rows} qdrant={n_qdrant} graph_nodes={n_graph}")
    assert n_qdrant == n_vector_rows, "Qdrant count != Index-table vector rows"
    assert n_graph == n_vector_rows, "graph nodes != Index-table vector rows"
    report["counts"] = {
        "vector_rows": n_vector_rows,
        "qdrant": n_qdrant,
        "graph": n_graph,
    }

    # -- 6. direct VS contract probes ---------------------------------------
    query_vec = embedding_models_manager["local_bge_zh"].invoke(QUERIES[0])[0].embedding

    # The corpus may hold fewer chunks than the probe asks for; the triple must
    # still be aligned and complete up to the number of stored vectors.
    probe_k = min(6, n_vector_rows)
    embs, scores, hit_ids = vs.query(query_vec, top_k=probe_k)
    assert len(embs) == len(scores) == len(hit_ids) == probe_k, "triple not aligned"
    assert all(len(e) == len(query_vec) for e in embs), "embedding dim mismatch"
    assert all(s > 0 for s in scores), "similarity scores should be > 0"
    print(
        f"[6] query triple aligned: {probe_k} hits, scores>0, ids={len(hit_ids)}"
    )

    def file_ids_of(point_ids: list[str]) -> set:
        # The Index table ledger maps chunk ids back to their owning file_id.
        return {
            file_id
            for file_id, chunk_ids in rows_by_file.items()
            if set(chunk_ids) & set(point_ids)
        }

    file_a, file_b = file_ids[0], file_ids[1]
    n_a, n_b = len(rows_by_file[file_a]), len(rows_by_file[file_b])

    _, _, ids_a = vs.query(
        query_vec,
        top_k=50,
        filters=MetadataFilters(
            filters=[
                MetadataFilter(
                    key="file_id", value=[file_a], operator=FilterOperator.IN
                )
            ]
        ),
    )
    assert len(ids_a) == n_a, f"filters(file_id IN [a]) -> {len(ids_a)} != {n_a}"
    assert file_ids_of(ids_a) == {file_a}, "filters(file_id IN [a]) leaked other files"
    print(f"[6] filters file_id IN [a] precise: {len(ids_a)}/{n_a} chunks, single file")

    _, _, ids_ab = vs.query(
        query_vec,
        top_k=50,
        filters=MetadataFilters(
            filters=[
                MetadataFilter(
                    key="file_id", value=[file_a, file_b], operator=FilterOperator.IN
                )
            ]
        ),
    )
    assert len(ids_ab) == n_a + n_b, "filters(file_id IN [a,b]) count wrong"
    assert file_ids_of(ids_ab) == {file_a, file_b}
    _, _, ids_none = vs.query(
        query_vec,
        top_k=50,
        filters=MetadataFilters(
            filters=[
                MetadataFilter(
                    key="file_id", value=["no-such-file"], operator=FilterOperator.IN
                )
            ]
        ),
    )
    assert ids_none == [], "bogus file_id filter should return nothing"
    print(f"[6] filters file_id IN [a,b] -> {len(ids_ab)}; bogus -> 0")

    _, _, ids_point = vs.query(query_vec, top_k=50, ids=ids_ab[:2])
    assert sorted(ids_point) == sorted(ids_ab[:2]), "ids param not exact"
    chunk_id = rows_by_file[file_a][0]
    _, _, ids_doc = vs.query(query_vec, top_k=50, doc_ids=[chunk_id])
    assert ids_doc == [chunk_id], "doc_ids param not exact"
    print("[6] ids/doc_ids point-id filtering exact")

    for bad_kwargs in ({"mode": VectorStoreQueryMode.MMR}, {"where": {"$and": []}}):
        try:
            vs.query(query_vec, top_k=3, **bad_kwargs)
            raise AssertionError(f"expected NotImplementedError for {bad_kwargs}")
        except NotImplementedError:
            pass
    print("[6] mode=MMR and raw where raise NotImplementedError")

    # -- 7. official retrieval pipeline (default hybrid mode) ---------------
    retriever = DocumentRetrievalPipeline.get_pipeline(
        RETRIEVER_SETTINGS, index.config, file_ids
    )
    retriever.Source = index._resources["Source"]
    retriever.Index = index._resources["Index"]
    retriever.VS = index._vs
    retriever.DS = index._resources["DocStore"]
    retriever.FSPath = index._resources["FileStoragePath"]
    retriever.user_id = "admin"

    for query in QUERIES:
        docs = retriever.run(query, doc_ids=file_ids)
        assert docs, f"query {query!r}: no results"
        for doc in docs:
            assert doc.text, f"query {query!r}: empty text"
            assert doc.metadata.get("file_name"), f"query {query!r}: no file_name"
            assert doc.metadata.get("file_id"), f"query {query!r}: no file_id"
            assert doc.metadata["file_id"] in file_ids, "result outside selection"
        assert any(d.score > 0 for d in docs), f"query {query!r}: vector leg silent"
        top = docs[0]
        print(
            f"[7] Q: {query}\n"
            f"    -> {len(docs)} docs; top1={top.metadata['file_name']!r} "
            f"score={top.score:.3f} text={top.text[:36]!r}..."
        )
    report["queries_ok"] = len(QUERIES)

    # scope precision through the official pipeline (single-file selection)
    docs = retriever.run(QUERIES[0], doc_ids=[file_a])
    assert docs, "scoped query returned nothing"
    assert {d.metadata["file_id"] for d in docs} == {
        file_a
    }, "official scope (doc_ids + filters file_id IN) not precise"
    print(f"[7] single-file scope through official pipeline: {len(docs)} docs, 1 file")

    # -- 8. official file deletion keeps Qdrant + graph in sync -------------
    n_q_before, n_g_before = vs.count(), graph_chunk_count(SWAP_COLLECTION)
    n_file_rows = len(rows_by_file[file_b])
    routed = indexing.route(files[1])
    routed.delete_file(file_b)
    n_q_after, n_g_after = vs.count(), graph_chunk_count(SWAP_COLLECTION)
    rows_after = vector_rows_by_file(index)
    n_rows_after = sum(len(v) for v in rows_after.values())
    print(
        f"[8] delete_file({files[1].name!r}): qdrant {n_q_before}->{n_q_after}, "
        f"graph {n_g_before}->{n_g_after}, vector rows -> {n_rows_after}"
    )
    assert n_q_after == n_q_before - n_file_rows, "Qdrant count did not shrink in sync"
    assert n_g_after == n_g_before - n_file_rows, "graph nodes did not shrink in sync"
    assert n_rows_after == n_q_after == n_g_after
    file_ids = [fid for fid in file_ids if fid != file_b]
    report["delete_file"] = {"qdrant": n_q_after, "graph": n_g_after}

    # -- 9. index deletion (official on_delete -> VS.drop) ------------------
    index.on_delete()
    assert vs.count() == 0, "vectors survived on_delete"
    assert graph_chunk_count(SWAP_COLLECTION) == 0, "graph nodes survived on_delete"
    print(f"[9] on_delete: vectors + FalkorDB graph {SWAP_COLLECTION!r} empty")

    # -- 10. r2a leftover #2: SemanticaFileIndex.on_delete clears the graph --
    from ktem.index.file.semantica import SemanticaFileIndex
    from ktem.index.file.semantica.pipelines import semantica_store_dir

    tc_collection = f"kh_index_{TASK_C_INDEX_ID}"
    tc_index = SemanticaFileIndex(
        app=None,
        id=TASK_C_INDEX_ID,
        name="Semantica on-delete probe",
        config={
            "supported_file_types": ".md, .txt",
            "private": True,
            "chunk_size": 0,
            "chunk_overlap": 0,
        },
    )
    tc_index.on_create()
    tc_index.on_start()
    tc_pipeline = tc_index.get_indexing_pipeline({}, "admin")
    tc_stream = tc_pipeline.stream([str(files[0])], reindex=True)
    while True:
        try:
            next(tc_stream)
        except StopIteration as stop:
            tc_file_ids, tc_errors, _ = stop.value
            break
    assert tc_file_ids and not any(tc_errors), f"Task C indexing failed: {tc_errors}"
    tc_store_dir = semantica_store_dir(tc_collection)
    n_tc_graph = graph_chunk_count(tc_collection, collection=tc_collection)
    assert n_tc_graph > 0, "Task C: no graph nodes after indexing"
    backend = os.environ.get("GROVE_VECTOR_BACKEND", "")
    if backend == "faiss":
        assert Path(tc_store_dir).exists(), "Task C: faiss store dir missing"
    else:
        # Server backends keep their vectors in the backend, never on disk.
        assert not Path(tc_store_dir).exists(), "Task C: unexpected store dir"
    print(f"[10] SemanticaFileIndex indexed 1 file: {n_tc_graph} graph nodes")

    tc_index.on_delete()
    if backend == "faiss":
        assert not Path(tc_store_dir).exists(), "Task C: faiss store dir survived"
    else:
        assert (
            SemanticaVectorStore(collection_name=tc_collection).count() == 0
        ), "Task C: vectors survived on_delete"
    assert (
        graph_chunk_count(tc_collection, collection=tc_collection) == 0
    ), "Task C: GroveChunk nodes survived on_delete"
    print("[10] SemanticaFileIndex.on_delete: vector leg + graph clean")

    print("\nSMOKE OK: core swap end-to-end passed")
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
