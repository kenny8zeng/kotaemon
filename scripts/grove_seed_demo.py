"""Seed a Grove knowledge base with the bundled sample corpus.

For a shared test instance an empty knowledge base is not something anyone can
try, so this indexes ``scripts/sample_docs`` through the *real* indexing
pipeline (the same one the UI uses) into an existing knowledge base.

Run inside the container:

    /app/.venv/bin/python /tmp/seed_demo.py --kb-id 2

The corpus is the self-authored sample documents that ship with the repo, never
customer data.
"""

from __future__ import annotations

import argparse
import json
import sys
from importlib import import_module
from pathlib import Path

sys.path.insert(0, "/app/libs/ktem")


def resolve_user_id(connection, requested: str) -> str:
    """Resolve a ``--user`` value to the id stored in ``Source.user``.

    The file index identifies a private file's owner by ``User.id`` (a UUID),
    not by the username. Seeding with the username leaves every source owned by
    an id no signed-in user resolves to, so the private-index filter returns no
    files and chat retrieves nothing. An explicit id (or any value that is not
    a username) is passed through unchanged for script callers.
    """
    from sqlalchemy import column, or_, select, table

    users = table("user", column("id"), column("username_lower"))
    row = connection.execute(
        select(users.c.id)
        .where(
            or_(users.c.username_lower == requested.lower(), users.c.id == requested)
        )
        .limit(1)
    ).fetchone()
    if row is None:
        return requested
    return row[0]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kb-id", type=int, default=2)
    parser.add_argument("--corpus", default="/app/scripts/sample_docs")
    parser.add_argument("--user", default="admin")
    args = parser.parse_args()

    engine = import_module("ktem.db.models").engine
    sqlalchemy = import_module("sqlalchemy")

    with engine.connect() as connection:
        row = connection.execute(
            sqlalchemy.text(
                "SELECT id, name, index_type, config FROM ktem__index WHERE id = :i"
            ),
            {"i": args.kb_id},
        ).fetchone()
        user_id = resolve_user_id(connection, args.user)
    if row is None:
        raise SystemExit(f"knowledge base {args.kb_id} does not exist")

    config = row.config
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except ValueError as exc:
            raise SystemExit(
                f"knowledge base {args.kb_id} has an unreadable config: {exc}"
            ) from exc
    print(f"[seed] kb {row.id} {row.name!r} type={row.index_type}")
    if user_id == args.user:
        print(
            f"[seed] --user {args.user!r} is not a username in the user table; "
            f"using it as the user id"
        )
    else:
        print(f"[seed] --user {args.user!r} -> user_id {user_id!r}")

    index_cls = import_module("ktem.index.file.semantica").SemanticaFileIndex
    index = index_cls(app=None, id=row.id, name=row.name, config=dict(config or {}))
    index.on_start()

    files = sorted(str(path) for path in Path(args.corpus).glob("*.md"))
    if not files:
        raise SystemExit(f"corpus is empty: {args.corpus}")
    print(f"[seed] indexing {len(files)} documents from {args.corpus}")

    pipeline = index.get_indexing_pipeline({}, user_id)
    stream = pipeline.stream(files, reindex=True)
    while True:
        try:
            next(stream)
        except StopIteration as stop:
            file_ids, errors, _documents = stop.value
            break

    indexed = [value for value in file_ids if value]
    failures = [(name, err) for name, err in zip(files, errors) if err]
    print(
        f"[seed] indexed {len(indexed)}/{len(files)} documents, {len(failures)} failed"
    )
    for name, error in failures[:5]:
        print(f"  ! {Path(name).name}: {error}")
    return 0 if indexed and not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
