"""Grove P2b (r3) T5 isolation smoke: 2-index x 2-user matrix.

Builds two private SemanticaFileIndex collections (kh_index_9911 / kh_index_9912)
and two real ktem users (sqlmodel-inserted User rows, the light branch of the
task contract), then indexes through the real SemanticaIndexingPipeline:

    index 9911: user-alice -> f1.md, f2.md        user-bob -> f3.md
    index 9912: user-alice -> f1.md (same name)   user-bob -> f3.md (same name)

(the two users share file names across indexes on purpose: per-index Source
tables must hold both copies independently on the (name, user) unique
constraint, and no chunk may leak across the two collections)

Assertions (the T5 matrix legs):
    1. file-list isolation: the ui.list_file query semantics (Source.user
       filter on a private index) shows each user only their own files, in
       both indexes; the unfiltered tables do hold every user's files, so the
       user filter is what isolates
    2. retrieval isolation: scoped retrieval with each user's selected_ids
       returns only chunks whose file_id belongs to that user (both users,
       both indexes); the shared per-index vector store does contain the other
       user's chunks, proving the doc_ids filter does the isolating
    3. graph isolation: in FalkorDB every GroveChunk node of graph
       kh_index_9911 carries collection=kh_index_9911 (and 0 nodes of the
       other collection), per-collection node counts equal the per-index
       vector-row counts, and the two graphs never mix
    4. delete isolation: user-alice deletes one of her index-9911 files through the
       real UI delete path (rows + index._vs.delete + docstore); the three
       legs (faiss / vector rows / graph nodes) shrink exactly by that file's
       chunk count and user-bob's chunks stay intact in all three legs (plus a
       positive-control retrieval for user-bob)

Usage (from the kotaemon repo root, repeatable):
    .venv/bin/python scripts/smoke_semantica_isolation.py
    .venv/bin/python scripts/smoke_semantica_isolation.py \
        --corpus /path/to/md/docs --num-files 3

Notes:
    - ``--corpus`` defaults to the bundled sample corpus (scripts/sample_docs);
      needs at least 3 Chinese markdown docs.
    - Uses index ids 9911/9912 in the app's sqlite (ktem_app_data) and
      reindexes on every run; the corpus is only read.
    - The T6 event log (ktem.semantica logger) is wired to stdout with a plain
      %(message)s handler, so the single-line JSON samples are visible here.
    - The FalkorDB graph leg degrades gracefully like the PoC smoke: if the
      graph instance is unreachable the vector-leg assertions still run and
      the graph leg is reported as SKIPPED.
"""

import argparse
import json
import logging
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
os.chdir(REPO_ROOT)  # theflow resolves flowsettings.py from the cwd

# Offline HF lookups (local bge snapshots; direct HF access is blocked here).
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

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

import nltk  # noqa: E402

nltk.download = lambda *args, **kwargs: True  # type: ignore[method-assign]

# Surface the T6 structured events as plain single-line JSON on stdout.
logging.getLogger("ktem.semantica").addHandler(logging.StreamHandler(sys.stdout))
logging.getLogger("ktem.semantica").setLevel(logging.INFO)

INDEX_1_ID = 9911
INDEX_2_ID = 9912
USER_A_NAME = "iso-user-a"
USER_B_NAME = "iso-user-b"

#: Chinese queries over the bundled sample corpus.
QUERIES = [
    "退货的运费由谁承担？",
    "电池的保修期是多长？",
]


def find_chinese_md_docs(roots: list[Path], limit: int) -> list[Path]:
    """Deterministically pick up to ``limit`` Chinese markdown docs.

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


def count_vector_rows(index, file_ids: list[str] | None = None) -> int:
    """Index-table vector rows (whole index or scoped to file_ids)."""
    from ktem.db.models import engine
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    cond = [index._resources["Index"].relation_type == "vector"]
    if file_ids is not None:
        cond.append(index._resources["Index"].source_id.in_(file_ids))
    with Session(engine) as session:
        return len(
            session.execute(select(index._resources["Index"]).where(*cond)).all()
        )


def file_list_names(index, user_id: str) -> list[str]:
    """Files a user sees: ui.list_file's Source.user filter (private index)."""
    from ktem.db.models import engine
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    Source = index._resources["Source"]
    with Session(engine) as session:
        statement = select(Source).where(Source.user == user_id)
        return sorted(each[0].name for each in session.execute(statement).all())


def all_source_names(index) -> list[str]:
    """The unfiltered Source table (what the user filter must be hiding)."""
    from ktem.db.models import engine
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    Source = index._resources["Source"]
    with Session(engine) as session:
        return sorted(each[0].name for each in session.execute(select(Source)).all())


def graph_count(store, cypher: str, params: dict) -> int:
    result = store.execute_query(cypher, params)
    return int(result["records"][0][0])


def retrieve_for(index, user_id: str, selected_ids: list[str], query: str):
    """Run the real SemanticaRetrievalPipeline scoped to ``selected_ids``."""
    from ktem.index.file.semantica.pipelines import SemanticaRetrievalPipeline

    retriever = SemanticaRetrievalPipeline.get_pipeline(
        {"num_retrieval": 5}, {}, selected_ids
    )
    retriever.Source = index._resources["Source"]
    retriever.Index = index._resources["Index"]
    retriever.VS = None
    retriever.DS = index._resources["DocStore"]
    retriever.FSPath = index._resources["FileStoragePath"]
    retriever.user_id = user_id
    retriever.collection_name = f"kh_index_{index.id}"
    return retriever.run(query, doc_ids=selected_ids)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--corpus",
        action="append",
        type=Path,
        help="corpus root(s) of Chinese markdown docs "
        "(default: the bundled scripts/sample_docs)",
    )
    parser.add_argument("--num-files", type=int, default=3)
    parser.add_argument("--top-k", type=int, default=5)
    args = parser.parse_args()
    # argparse appends to a non-empty default, so a default list would scan the
    # bundled corpus a second time whenever the user also passes it.
    if not args.corpus:
        args.corpus = [REPO_ROOT / "scripts" / "sample_docs"]

    import shutil

    from ktem.db.models import User, engine
    from ktem.index.file.semantica import SemanticaFileIndex
    from ktem.index.file.semantica.pipelines import (
        SEMANTICA_GRAPH_LABEL,
        _get_graph_store,
        _get_vector_store,
        get_semantica_graph_endpoint,
        semantica_store_dir,
    )
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select
    from sqlalchemy import text as sa_text
    from sqlalchemy.orm import Session

    report: dict = {}

    # -- 0. fresh slate: drop smoke tables + semantica stores ----------------
    for index_id in (INDEX_1_ID, INDEX_2_ID):
        store_dir = semantica_store_dir(f"kh_index_{index_id}")
        with Session(engine) as session:
            for table in (
                f"index__{index_id}__source",
                f"index__{index_id}__index",
                f"index__{index_id}__group",
            ):
                session.execute(sa_text(f"DROP TABLE IF EXISTS {table}"))
            session.commit()
        shutil.rmtree(store_dir, ignore_errors=True)
    print(f"[0] fresh slate: tables + stores of kh_index_{INDEX_1_ID}/9912 wiped")

    # -- 1. FalkorDB graph leg availability (+ fresh slate for both graphs) --
    graph_stores: dict[str, object] = {}
    for index_id in (INDEX_1_ID, INDEX_2_ID):
        collection_name = f"kh_index_{index_id}"
        try:
            store = _get_graph_store(collection_name)
            cleared = graph_count(
                store,
                f"MATCH (n:{SEMANTICA_GRAPH_LABEL}) DETACH DELETE n RETURN count(n)",
                {},
            )
            graph_stores[collection_name] = store
            print(
                f"[1] FalkorDB reachable at {get_semantica_graph_endpoint()}: graph "
                f"{collection_name!r} cleared ({cleared} nodes)"
            )
        except Exception as exc:
            print(
                f"[1] FalkorDB NOT reachable ({exc}); graph assertions skipped "
                f"for {collection_name!r}"
            )

    # -- 2. two real users via sqlmodel (get or create, ids are stable) ------
    user_ids: dict[str, str] = {}
    with Session(engine) as session:
        for name in (USER_A_NAME, USER_B_NAME):
            row = session.execute(select(User).where(User.username == name)).first()
            if row is None:
                session.add(
                    User(username=name, username_lower=name, password="smoke-only")
                )
                session.commit()
            row = session.execute(select(User).where(User.username == name)).first()
            user_ids[name] = row[0].id
    user_a, user_b = user_ids[USER_A_NAME], user_ids[USER_B_NAME]
    print(
        f"[2] users: A={USER_A_NAME}({user_a[:8]}...) "
        f"B={USER_B_NAME}({user_b[:8]}...)"
    )

    # -- 3. two private indexes + corpus -------------------------------------
    indexes: dict[int, SemanticaFileIndex] = {}
    for index_id in (INDEX_1_ID, INDEX_2_ID):
        index = SemanticaFileIndex(
            app=None,
            id=index_id,
            name=f"Semantica Isolation {index_id}",
            config={
                "supported_file_types": ".md, .txt",
                "private": True,
                "chunk_size": 0,
                "chunk_overlap": 0,
            },
        )
        index.on_create()
        index.on_start()
        indexes[index_id] = index
    files = find_chinese_md_docs(args.corpus, args.num_files)
    assert len(files) >= 3, f"need >=3 Chinese md docs, found {len(files)}"
    f1, f2, f3 = files[0], files[1], files[2]
    print(
        f"[3] two private indexes built ({INDEX_1_ID}/{INDEX_2_ID}); corpus: "
        f"{f1.name}, {f2.name}, {f3.name}"
    )

    # -- 4. index the 2x2 matrix through the real pipelines ------------------
    # (index, user, files): index1 A->2 files B->1 file; index2 the same names
    plans = [
        (INDEX_1_ID, "A", user_a, [f1, f2]),
        (INDEX_1_ID, "B", user_b, [f3]),
        (INDEX_2_ID, "A", user_a, [f1]),
        (INDEX_2_ID, "B", user_b, [f3]),
    ]
    file_ids: dict[tuple[int, str], dict[str, str]] = {}
    for index_id, label, user_id, paths in plans:
        indexing = indexes[index_id].get_indexing_pipeline({}, user_id)
        output_stream = indexing.stream([str(p) for p in paths], reindex=True)
        while True:
            try:
                message = next(output_stream)
            except StopIteration as stop:
                ids, errors, _docs = stop.value
                break
            if message is not None and message.channel == "debug":
                print("   ", message.text)
        assert not any(errors), f"unexpected indexing errors: {errors}"
        file_ids[(index_id, label)] = {
            path.name: fid for path, fid in zip(paths, ids) if fid
        }
    report["file_ids"] = {
        f"index{index_id}.{label}": sorted(names)
        for (index_id, label), names in file_ids.items()
    }
    print("[4] matrix indexed:", json.dumps(report["file_ids"], ensure_ascii=False))

    # -- 5. file-list isolation (Source.user filter, ui.list_file semantics) --
    for index_id in (INDEX_1_ID, INDEX_2_ID):
        index = indexes[index_id]
        seen_a = file_list_names(index, user_a)
        seen_b = file_list_names(index, user_b)
        everything = all_source_names(index)
        print(
            f"[5] index {index_id}: A sees {seen_a}, B sees {seen_b}, "
            f"unfiltered table holds {everything}"
        )
        own_a = [f1.name, f2.name] if index_id == INDEX_1_ID else [f1.name]
        assert seen_a == sorted(
            own_a
        ), f"user A's file list wrong: {seen_a} != {sorted(own_a)}"
        assert seen_b == [f3.name], f"user B must see exactly their own file: {seen_b}"
        assert everything == sorted(
            own_a + [f3.name]
        ), f"unfiltered Source table should hold both users' files: {everything}"
    report["file_list_isolation"] = "ok"

    # -- 6. retrieval isolation (selected_ids -> own chunks only) -------------
    for index_id in (INDEX_1_ID, INDEX_2_ID):
        index = indexes[index_id]
        collection_name = f"kh_index_{index_id}"
        ids_a = list(file_ids[(index_id, "A")].values())
        ids_b = list(file_ids[(index_id, "B")].values())

        # premise: the shared per-index store holds both users' chunks
        store = _get_vector_store(semantica_store_dir(collection_name))
        raw = store.search(QUERIES[0], limit=200)
        raw_file_ids = {(r.get("metadata") or {}).get("file_id") for r in raw}
        print(
            f"[6] index {index_id} shared store: {store.count()} vectors, "
            f"unscoped candidates span {len(raw_file_ids)} file_ids"
        )
        assert (
            ids_a[0] in raw_file_ids and ids_b[0] in raw_file_ids
        ), "premise broken: shared store does not hold both users' chunks"

        for label, own_ids, other_ids in (("A", ids_a, ids_b), ("B", ids_b, ids_a)):
            uid = user_a if label == "A" else user_b
            n_own_results = 0
            for query in QUERIES:
                docs = retrieve_for(index, uid, own_ids, query)
                for doc in docs:
                    fid = doc.metadata.get("file_id")
                    assert fid in own_ids, (
                        f"isolation breach: index {index_id} user {label} got "
                        f"file_id {fid} outside own selected_ids"
                    )
                    assert fid not in other_ids, (
                        f"isolation breach: index {index_id} user {label} saw "
                        f"the other user's chunk {fid}"
                    )
                n_own_results += len(docs)
            assert (
                n_own_results > 0
            ), f"vacuous: index {index_id} user {label} retrieval returned nothing"
            print(
                f"[6] index {index_id} user {label}: {n_own_results} own chunks "
                f"over {len(QUERIES)} queries, 0 foreign"
            )
    report["retrieval_isolation"] = "ok"

    # -- 7. graph isolation (collection property never mixes) -----------------
    if graph_stores:
        for index_id in (INDEX_1_ID, INDEX_2_ID):
            collection_name = f"kh_index_{index_id}"
            other_id = INDEX_2_ID if index_id == INDEX_1_ID else INDEX_1_ID
            other_collection = f"kh_index_{other_id}"
            store = graph_stores[collection_name]
            n_own = graph_count(
                store,
                f"MATCH (n:{SEMANTICA_GRAPH_LABEL}) WHERE n.collection=$c "
                "RETURN count(n)",
                {"c": collection_name},
            )
            n_foreign = graph_count(
                store,
                f"MATCH (n:{SEMANTICA_GRAPH_LABEL}) WHERE n.collection=$c "
                "RETURN count(n)",
                {"c": other_collection},
            )
            n_total = graph_count(
                store, f"MATCH (n:{SEMANTICA_GRAPH_LABEL}) RETURN count(n)", {}
            )
            n_rows = count_vector_rows(indexes[index_id])
            print(
                f"[7] graph {collection_name!r}: own={n_own} foreign={n_foreign} "
                f"total={n_total} (vector rows={n_rows})"
            )
            assert n_foreign == 0, (
                f"graph contamination: {n_foreign} foreign-collection nodes in "
                f"{collection_name!r}"
            )
            assert n_total == n_own, (
                f"graph {collection_name!r} holds {n_total} nodes but only "
                f"{n_own} carry its own collection property"
            )
            assert n_own == n_rows, (
                f"graph nodes {n_own} != vector rows {n_rows} for "
                f"{collection_name!r}"
            )
        report["graph_isolation"] = "ok"
    else:
        report["graph_isolation"] = "SKIPPED (FalkorDB unreachable)"

    # -- 8. delete isolation (A deletes her index-1 file; B unaffected) ------
    index = indexes[INDEX_1_ID]
    collection_name = f"kh_index_{INDEX_1_ID}"
    victim_name = f1.name
    victim_id = file_ids[(INDEX_1_ID, "A")][victim_name]
    survivor_a_id = file_ids[(INDEX_1_ID, "A")][f2.name]
    survivor_b_id = file_ids[(INDEX_1_ID, "B")][f3.name]

    store = _get_vector_store(semantica_store_dir(collection_name))
    faiss_before = store.count()
    rows_before = count_vector_rows(index)
    survivor_a_rows_before = count_vector_rows(index, [survivor_a_id])
    survivor_b_rows_before = count_vector_rows(index, [survivor_b_id])
    graph_before = None
    survivor_b_graph_before = None
    if collection_name in graph_stores:
        gstore = graph_stores[collection_name]
        graph_before = graph_count(
            gstore, f"MATCH (n:{SEMANTICA_GRAPH_LABEL}) RETURN count(n)", {}
        )
        survivor_b_graph_before = graph_count(
            gstore,
            f"MATCH (n:{SEMANTICA_GRAPH_LABEL}) WHERE n.file_id=$fid RETURN count(n)",
            {"fid": survivor_b_id},
        )

    # UI-style deletion (FileIndexPage.delete_event): rows first, then the
    # exact UI calls on the index-level stores (facade cleans both legs)
    vs_ids, ds_ids = [], []
    with Session(engine) as session:
        session.execute(
            sa_delete(index._resources["Source"]).where(
                index._resources["Source"].id == victim_id
            )
        )
        index_rows = session.execute(
            select(index._resources["Index"]).where(
                index._resources["Index"].source_id == victim_id
            )
        ).all()
        for each in index_rows:
            if each[0].relation_type == "vector":
                vs_ids.append(each[0].target_id)
            elif each[0].relation_type == "document":
                ds_ids.append(each[0].target_id)
            session.delete(each[0])
        session.commit()
    index._vs.delete(vs_ids)
    index._docstore.delete(ds_ids)

    faiss_after = _get_vector_store(semantica_store_dir(collection_name)).count()
    rows_after = count_vector_rows(index)
    graph_after = None
    survivor_b_graph_after = None
    if collection_name in graph_stores:
        gstore = graph_stores[collection_name]
        graph_after = graph_count(
            gstore, f"MATCH (n:{SEMANTICA_GRAPH_LABEL}) RETURN count(n)", {}
        )
        survivor_b_graph_after = graph_count(
            gstore,
            f"MATCH (n:{SEMANTICA_GRAPH_LABEL}) WHERE n.file_id=$fid RETURN count(n)",
            {"fid": survivor_b_id},
        )
    print(
        f"[8] A deleted {victim_name!r} in index {INDEX_1_ID} "
        f"({len(vs_ids)} chunks): faiss {faiss_before}->{faiss_after}, "
        f"vector rows {rows_before}->{rows_after}, graph {graph_before}->{graph_after}"
    )
    assert faiss_after == faiss_before - len(vs_ids), "facade missed vector-leg chunks"
    assert rows_after == rows_before - len(vs_ids), "vector rows did not shrink in sync"
    assert (
        count_vector_rows(index, [survivor_a_id]) == survivor_a_rows_before
    ), "A's other file lost its rows"
    assert (
        count_vector_rows(index, [survivor_b_id]) == survivor_b_rows_before
    ), "B's vector rows changed by A's delete"
    if graph_stores:
        assert graph_after == graph_before - len(
            vs_ids
        ), f"graph did not shrink in sync: {graph_before} -> {graph_after}"
        assert (
            survivor_b_graph_after == survivor_b_graph_before
        ), "B's graph nodes changed by A's delete"
    # positive control: B can still retrieve her own file after A's delete
    docs_b = retrieve_for(index, user_b, [survivor_b_id], QUERIES[0])
    assert docs_b and all(
        d.metadata.get("file_id") == survivor_b_id for d in docs_b
    ), "B's retrieval broken after A's delete"
    report["delete_isolation"] = {
        "victim": victim_name,
        "chunks": len(vs_ids),
        "faiss": [faiss_before, faiss_after],
        "vector_rows": [rows_before, rows_after],
        "graph": [graph_before, graph_after],
    }

    print("\nISOLATION SMOKE OK: 2-index x 2-user matrix passed")
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
