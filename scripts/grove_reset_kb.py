"""Reset one Grove knowledge base to a clean, empty state.

Deleting the knowledge base's files through the UI removes vectors and graph
nodes that the index still points at; running re-indexing over a half-finished
earlier run leaves nodes whose biz_id no longer matches any live chunk. This
clears all three legs so a rebuild starts from nothing.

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
    store_dir = pipelines.semantica_store_dir(f"kh_index_{args.kb_id}")

    with sqlalchemy.orm.Session(engine) as session:
        for table in (
            f"index__{args.kb_id}__source",
            f"index__{args.kb_id}__index",
            f"index__{args.kb_id}__group",
        ):
            session.execute(sqlalchemy.text(f"DELETE FROM {table}"))
        session.commit()
    print(f"[reset] cleared index tables for kb {args.kb_id}")

    try:
        shutil.rmtree(store_dir)
        print(f"[reset] removed vector store {store_dir}")
    except FileNotFoundError:
        print(f"[reset] vector store already absent: {store_dir}")

    try:
        removed = pipelines._delete_collection_graph(f"kh_index_{args.kb_id}")
        print(f"[reset] removed {removed} graph nodes")
    except Exception as exc:  # noqa: BLE001 - the graph leg may be unreachable
        print(f"[reset] graph cleanup skipped: {type(exc).__name__}: {exc}")

    # semantica caches stores in-process; a fresh process picks up the clean one.
    print("[reset] done (restart the process if it had the old store cached)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
