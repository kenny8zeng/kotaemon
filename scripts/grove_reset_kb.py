"""Reset one Grove knowledge base to a clean, empty state.

Deleting the knowledge base's files through the UI removes vectors and graph
nodes that the index still points at; running re-indexing over a half-finished
earlier run leaves nodes whose biz_id no longer matches any live chunk. This
clears all three legs so a rebuild starts from nothing.

The vector leg follows the deployment backend (``GROVE_VECTOR_BACKEND``):
faiss keeps a per-collection local directory to remove, while server backends
(qdrant) are cleaned through the unified adapter by deleting the vector ids
recorded in this index's relation ledger (``relation_type='vector'``), the same
way ``SemanticaFileIndex.on_delete`` does.

    /app/.venv/bin/python /tmp/reset_kb.py --kb-id 2
"""

from __future__ import annotations

import argparse
import shutil
import sys
from importlib import import_module

sys.path.insert(0, "/app/libs/ktem")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kb-id", type=int, default=2)
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    if not args.yes:
        raise SystemExit("refusing to delete without --yes")

    # Imported through importlib rather than `import ktem...`: the package lives
    # at /app/libs/ktem (put on sys.path above), which no static analyser sees.
    import_module("ktem.db.models")

    engine = import_module("ktem.db.models").engine
    sqlalchemy = import_module("sqlalchemy")
    pipelines = import_module("ktem.index.file.semantica.pipelines")
    vector_backend = import_module("ktem.index.file.semantica.vector_backend")
    file_store = import_module("ktem.file_store")
    try:
        file_store_mode = file_store.validate_file_store()
    except ValueError as exc:
        print(f"[reset] file store configuration error: {exc}", file=sys.stderr)
        return 2
    backend = vector_backend.vector_backend_name()
    collection_name = vector_backend.collection_name_for(args.kb_id)
    store_dir = pipelines.semantica_store_dir(collection_name)

    with sqlalchemy.orm.Session(engine) as session:
        vector_ids = [
            row[0]
            for row in session.execute(
                sqlalchemy.text(
                    f"SELECT target_id FROM index__{args.kb_id}__index "
                    "WHERE relation_type = 'vector'"
                )
            ).all()
        ]

    if backend != "faiss":
        if vector_ids:
            try:
                with pipelines._semantica_lock:
                    store = pipelines._get_vector_store(collection_name)
                    store.delete_vectors(vector_ids)
                print(
                    f"[reset] deleted {len(vector_ids)} vectors from "
                    f"{collection_name!r} ({backend})"
                )
            except Exception as exc:  # noqa: BLE001 - cleanup must not block reset
                print(
                    f"[reset] vector cleanup skipped for {collection_name!r} "
                    f"({backend}): {type(exc).__name__}: {exc}"
                )
        else:
            print(f"[reset] no ledger vectors for {collection_name!r} ({backend})")

    with sqlalchemy.orm.Session(engine) as session:
        for table in (
            f"index__{args.kb_id}__source",
            f"index__{args.kb_id}__index",
            f"index__{args.kb_id}__group",
        ):
            session.execute(sqlalchemy.text(f"DELETE FROM {table}"))
        session.commit()
    print(f"[reset] cleared index tables for kb {args.kb_id}")

    if file_store_mode == "s3":
        store = file_store.get_file_store()
        prefix = store.kb_prefix(str(args.kb_id))
        removed_objects = store.delete_prefix(prefix)
        print(f"[reset] removed {removed_objects} stored object(s) under {prefix}")
    else:
        print("[reset] file store is local; original files left untouched")

    if backend == "faiss":
        try:
            shutil.rmtree(store_dir)
            print(f"[reset] removed vector store {store_dir}")
        except FileNotFoundError:
            print(f"[reset] vector store already absent: {store_dir}")

    try:
        removed = pipelines._delete_collection_graph(collection_name)
        print(f"[reset] removed {removed} graph nodes")
    except Exception as exc:  # noqa: BLE001 - the graph leg may be unreachable
        print(f"[reset] graph cleanup skipped: {type(exc).__name__}: {exc}")

    # semantica caches stores in-process; a fresh process picks up the clean one.
    print("[reset] done (restart the process if it had the old store cached)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
