"""Migrate Grove document originals from local storage to S3.

Moves the two document-original layouts under ``KH_FILESTORAGE_PATH`` to the
deployment's S3-compatible object store (``GROVE_S3_*``):

* ``index_{kb_id}/{sha256}`` -> ``{prefix}{kb_id}/files/{sha256}`` (canonical)
* ``index_{kb_id}/uploads/{file_id}/{file_name}`` ->
  ``{prefix}{kb_id}/uploads/{file_id}/{url_safe_file_name}`` (upload)

Dry-run by default: prints the manifest and exits without writing anything.
``--apply`` uploads every object and verifies each one by size and SHA-256 after
the upload (already-present matching objects are verified and skipped, so an
interrupted run can simply be re-run). ``--delete-local`` removes the source
files only when every object has verified; empty directories left behind are
pruned. Nothing is ever uploaded to or read from anywhere except the configured
endpoint.

Run with the S3 deployment variables set, e.g.:

    GROVE_S3_ENDPOINT=https://s3.example \
    GROVE_S3_BUCKET=grove \
    GROVE_S3_ACCESS_KEY_ID=... \
    GROVE_S3_SECRET_ACCESS_KEY=... \
    .venv/bin/python scripts/migrate_filestore_to_s3.py --apply
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (REPO_ROOT / "libs" / "ktem", Path("/app/libs/ktem")):
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from ktem.file_store import (  # type: ignore  # noqa: E402
    LocalFileStore,
    S3FileStore,
    sha256_file,
)

_SHA256_NAME = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class MigrationItem:
    """One local original and the S3 key it migrates to."""

    kind: str
    source: Path
    target_key: str
    size: int


@dataclass
class MigrationSummary:
    total: int = 0
    canonical: int = 0
    upload: int = 0
    uploaded: int = 0
    already_present: int = 0
    verified: int = 0
    failed: int = 0
    deleted_local: int = 0
    skipped: int = 0


def _parse_local_key(key: str) -> tuple[str, str] | None:
    if not key.startswith("index_"):
        return None
    rest = key[len("index_") :]
    if "/" not in rest:
        return None
    kb_id, tail = rest.split("/", 1)
    if not kb_id or not kb_id.isalnum() or not tail:
        return None
    return kb_id, tail


def plan_migration(
    local_store: LocalFileStore, s3_store: S3FileStore
) -> tuple[list[MigrationItem], list[str]]:
    """Every recognised local original and the S3 key it maps to."""
    items: list[MigrationItem] = []
    skipped: list[str] = []
    base = local_store.base
    for key in local_store.list_keys():
        parsed = _parse_local_key(key)
        if parsed is None:
            skipped.append(key)
            continue
        kb_id, tail = parsed
        source = base / key
        if not source.is_file():
            continue
        if tail.startswith("uploads/"):
            parts = tail.split("/", 2)
            if len(parts) != 3 or not parts[1] or not parts[2]:
                skipped.append(key)
                continue
            file_id, file_name = parts[1], parts[2]
            target = s3_store.upload_key(kb_id, file_id, file_name)
            items.append(
                MigrationItem("upload", source, target, source.stat().st_size)
            )
        elif "/" not in tail and _SHA256_NAME.match(tail):
            target = s3_store.canonical_key(kb_id, tail)
            items.append(
                MigrationItem("canonical", source, target, source.stat().st_size)
            )
        else:
            skipped.append(key)
    return items, skipped


def _verify_remote(
    s3_store: S3FileStore,
    target_key: str,
    expected_size: int,
    expected_sha256: str,
    work_dir: Path,
) -> bool:
    dest = work_dir / "verify.bin"
    try:
        s3_store.get_file(target_key, dest)
        return (
            dest.stat().st_size == expected_size
            and sha256_file(dest) == expected_sha256
        )
    except Exception:  # noqa: BLE001 - missing/unreadable counts as failed check
        return False
    finally:
        dest.unlink(missing_ok=True)


def _prune_empty_parents(path: Path, base: Path) -> None:
    current = path.parent
    while current != base and base in current.parents:
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def run_migration(
    local_store: LocalFileStore,
    s3_store: S3FileStore,
    *,
    apply: bool = False,
    delete_local: bool = False,
    out: Callable[[str], None] = print,
) -> int:
    """Plan (and optionally apply) the migration; returns a process exit code."""
    items, skipped = plan_migration(local_store, s3_store)
    summary = MigrationSummary(
        total=len(items),
        canonical=sum(1 for item in items if item.kind == "canonical"),
        upload=sum(1 for item in items if item.kind == "upload"),
        skipped=len(skipped),
    )
    mode = "apply" if apply else "dry-run"
    out(
        f"[{mode}] {summary.total} object(s) to migrate "
        f"({summary.canonical} canonical, {summary.upload} upload)"
    )
    for item in items:
        display_key = item.target_key
        out(
            f"[{mode}] {item.kind}: {item.source} -> {display_key} "
            f"({item.size} bytes)"
        )
    for key in skipped:
        out(f"[{mode}] skipped (not a document original): {key}")

    if not apply:
        out(
            f"[dry-run] summary: total={summary.total} "
            f"canonical={summary.canonical} upload={summary.upload} "
            f"skipped={summary.skipped}; re-run with --apply to upload"
        )
        return 0

    failures: list[str] = []
    verified_sources: list[MigrationItem] = []
    work_root = Path(tempfile.mkdtemp(prefix="grove-filestore-migrate-"))
    try:
        for item in items:
            expected_size = item.source.stat().st_size
            expected_sha256 = sha256_file(item.source)
            if s3_store.exists(item.target_key) and _verify_remote(
                s3_store,
                item.target_key,
                expected_size,
                expected_sha256,
                work_root,
            ):
                status = "already-present"
                summary.already_present += 1
            else:
                try:
                    s3_store.put_file(item.target_key, item.source)
                except Exception as exc:  # noqa: BLE001 - reported and aborts delete
                    summary.failed += 1
                    failures.append(f"{item.source} -> {item.target_key}: {exc}")
                    out(f"[apply] FAILED upload: {item.source}: {exc}")
                    continue
                status = "uploaded"
                summary.uploaded += 1
            if _verify_remote(
                s3_store,
                item.target_key,
                expected_size,
                expected_sha256,
                work_root,
            ):
                summary.verified += 1
                verified_sources.append(item)
                out(f"[apply] {status} verified: {item.source} -> {item.target_key}")
            else:
                summary.failed += 1
                failures.append(
                    f"{item.source} -> {item.target_key}: verification failed"
                )
                out(f"[apply] FAILED verify: {item.source} -> {item.target_key}")
    finally:
        shutil.rmtree(work_root, ignore_errors=True)

    if failures:
        out(
            f"[apply] summary: total={summary.total} uploaded={summary.uploaded} "
            f"already_present={summary.already_present} "
            f"verified={summary.verified} failed={summary.failed} "
            f"deleted_local=0"
        )
        for failure in failures:
            out(f"[apply] failure: {failure}")
        return 1

    if delete_local:
        base = local_store.base
        for item in verified_sources:
            if item.source.is_file():
                item.source.unlink()
                summary.deleted_local += 1
                _prune_empty_parents(item.source, base)
        out(
            f"[apply] deleted {summary.deleted_local} local file(s) after "
            "verifying every migrated object"
        )
    out(
        f"[apply] summary: total={summary.total} "
        f"canonical={summary.canonical} upload={summary.upload} "
        f"uploaded={summary.uploaded} already_present={summary.already_present} "
        f"verified={summary.verified} failed={summary.failed} "
        f"deleted_local={summary.deleted_local} skipped={summary.skipped}"
    )
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Migrate Grove document originals from KH_FILESTORAGE_PATH to the "
            "deployment's S3-compatible store (dry-run unless --apply)."
        )
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="upload and verify every object (default: print the plan only)",
    )
    parser.add_argument(
        "--delete-local",
        action="store_true",
        help="delete local sources after every object verified (requires --apply)",
    )
    args = parser.parse_args(argv)
    if args.delete_local and not args.apply:
        parser.error("--delete-local requires --apply")

    local_store = LocalFileStore()
    try:
        s3_store = S3FileStore.from_env()
    except ValueError as exc:
        print(f"[migrate] configuration error: {exc}", file=sys.stderr)
        return 2
    return run_migration(
        local_store,
        s3_store,
        apply=args.apply,
        delete_local=args.delete_local,
    )


if __name__ == "__main__":
    raise SystemExit(main())
