"""The behaviour behind the API endpoints.

Everything that touches a knowledge base or a managed token lives here, one
method per endpoint, so the FastAPI layer is only about HTTP: parse, call,
serialise. Three rules shape this module:

1. **Scope before existence.** A ``kb_id`` outside the token's scope answers
   ``404``, never ``403``: a ``403`` would tell a caller that the knowledge base
   exists. Scope is checked before role too (:func:`authorize`), so an
   out-of-scope write is a ``404`` even when the role would not allow it.
2. **No silent degradation.** A capability the service cannot honour -- vectors
   in the response, a metadata filter, reranking when the reranker is down, a
   graph leg that is not there -- is refused or omitted from the descriptor.
   Never a quietly different answer.
3. **State is checked before work.** Retrieval on a rebuilding or empty
   knowledge base answers the contract's ``503`` instead of returning partial
   results.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import re
import secrets
import shutil
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

from ..file_store import get_file_store, sha256_file, tmp_dir
from . import ontology as ontology_serializer
from .config import GroveApiSettings
from .descriptor import (
    DEFAULT_TOP_K,
    MAX_QUERY_LENGTH,
    MAX_TOP_K,
    Descriptor,
    build_descriptor,
    file_write_gate,
    ontology_write_gate,
    retrieval_gate,
    summarize,
)
from .errors import GroveError
from .index_store import (
    COLLECTION_INDEX_TYPE,
    CONFIG_CREATED_AT,
    CONFIG_DELETING,
    CONFIG_DESCRIPTION,
    CONFIG_INDEX_TYPE,
    CONFIG_PROVISIONING,
    CONFIG_UPDATED_AT,
    SEMANTICA_INDEX_TYPE,
    FileRecord,
    IndexRow,
    OntologyVersionRecord,
    append_ontology_version,
    create_file_record,
    create_index_row,
    create_token_record,
    current_ontology_version,
    delete_file_record,
    delete_token_record,
    find_token_by_hash,
    get_file_record,
    hash_token,
    index_db_path,
    list_file_records,
    list_index_rows,
    list_token_records,
    load_index_row,
    mark_kb_deleting,
    purge_file_source_rows,
    resolved_ontology_versions,
    stored_ontology,
    update_index_metadata,
)
from .schema import FieldProblem, validate_payload
from .worker import KbWorker, remove_file_bytes

__all__ = [
    "KnowledgeBaseService",
    "Evidence",
    "Identity",
    "UploadedFile",
    "BOOTSTRAP_ID",
    "ROLE_RANK",
    "authorize",
    "require_role",
    "require_unscoped_admin",
    "validate_response",
]

logger = logging.getLogger(__name__)

#: ``token_id`` of the deployment's ``GROVE_API_KEY``; not a managed token.
BOOTSTRAP_ID = "bootstrap"

#: Roles are hierarchical: reader ⊂ writer ⊂ admin.
ROLE_RANK = {"reader": 0, "writer": 1, "admin": 2}

#: Retry hint for the endpoints that depend on a storage leg.
STORAGE_RETRY_AFTER = 30

#: ``Retry-After`` on async accept responses (``POST /kbs``, ``DELETE``).
ASYNC_RETRY_AFTER = 2

#: Contract limits not expressed by the field tables (minLength/maxLength).
MAX_KB_NAME_LENGTH = 120
MAX_KB_DESCRIPTION_LENGTH = 2000

#: ``CreateKbRequest.index_type`` values mapped to the row's dotted class path.
KB_INDEX_TYPES = {
    "semantica": SEMANTICA_INDEX_TYPE,
    "collection": COLLECTION_INDEX_TYPE,
}

#: Marker the answer model is told to emit when the evidence does not cover the
#: question. It is a protocol constant of the prompt, not a string we guess at
#: afterwards, so ``grounded`` is a fact about the model's behaviour.
NO_ANSWER_MARKER = "NO_ANSWER"

#: Citation markers the answer is expected to use: ``[1]``, ``[2]``, ...
_CITATION_MARKER = re.compile(r"\[(\d{1,3})\]")

CHAT_SYSTEM_PROMPT = (
    "You answer strictly from the supplied knowledge-base excerpts. "
    "Cite the excerpts you use with their bracketed number, like [1]. "
    f"If the excerpts do not contain the answer, reply with exactly "
    f"{NO_ANSWER_MARKER} and nothing else. Never use outside knowledge."
)

#: Answer styles from ``AnswerOptions.style``.
_STYLE_INSTRUCTIONS = {
    "concise": "Answer in one or two sentences.",
    "detailed": "Explain the answer, including the conditions that apply.",
}


@dataclass(frozen=True)
class Evidence:
    """One retrieved chunk, as both ``/search`` and ``/chat`` need it."""

    chunk_id: str
    score: float
    file_id: str
    file_name: str
    page_label: str
    text: str
    metadata: dict[str, Any]

    def to_chunk(self, rank: int, include: dict[str, bool]) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "rank": rank,
            "score": self.score,
            "file_id": self.file_id,
            "file_name": self.file_name,
            "page_label": self.page_label,
            "text": self.text if include.get("text", True) else "",
            "metadata": self.metadata if include.get("metadata", True) else None,
            "vector": None,
        }


@dataclass(frozen=True)
class Identity:
    """The caller behind a valid bearer token.

    ``kb_ids is None`` means every knowledge base in the deployment, including
    ones created later; a tuple is the exact set the token may reach.
    """

    token_id: str
    name: str
    role: str
    kb_ids: tuple[str, ...] | None
    bootstrap: bool = False

    def in_scope(self, kb_id: str) -> bool:
        return self.kb_ids is None or kb_id in self.kb_ids

    @property
    def unscoped_admin(self) -> bool:
        return self.role == "admin" and self.kb_ids is None

    def to_whoami(self) -> dict[str, Any]:
        return {
            "token_id": self.token_id,
            "name": self.name,
            "role": self.role,
            "kb_ids": None if self.kb_ids is None else list(self.kb_ids),
            "bootstrap": self.bootstrap,
        }


@dataclass(frozen=True)
class UploadedFile:
    """One parsed multipart ``file`` part handed to the service."""

    file_name: str
    content_type: str | None
    data: bytes


def require_role(identity: Identity, minimum: str) -> None:
    """Raise ``403 forbidden`` when the token's role is below ``minimum``."""
    if ROLE_RANK.get(identity.role, -1) < ROLE_RANK[minimum]:
        raise GroveError(
            "forbidden",
            f"this endpoint requires the {minimum} role; the token's role is "
            f"{identity.role}",
            details={"required_role": minimum, "role": identity.role},
        )


def require_unscoped_admin(identity: Identity) -> None:
    """Raise ``403 forbidden`` unless the token is an unscoped admin."""
    if not identity.unscoped_admin:
        raise GroveError(
            "forbidden",
            "this endpoint requires an unscoped admin token "
            "(role=admin, kb_ids=null)",
            details={"reason": "unscoped_admin_required"},
        )


def authorize(
    identity: Identity, *, kb_id: str | None = None, minimum_role: str = "reader"
) -> None:
    """The contract's order: scope (404) before role (403).

    A scoped reader writing to a kb outside its scope must see ``404``; a
    ``403`` would confirm that the kb exists.
    """
    if kb_id is not None and not identity.in_scope(kb_id):
        raise GroveError("not_found", "knowledge base not found")
    require_role(identity, minimum_role)


class KnowledgeBaseService:
    """Operations over the deployment's knowledge bases and managed tokens."""

    def __init__(self, settings: GroveApiSettings, worker: KbWorker | None = None):
        self.settings = settings
        #: Lifecycle queue worker; tests swap ``worker.runner`` for a fake and
        #: call ``worker.run_once()`` instead of starting a thread.
        self.worker = worker or KbWorker(settings)

    # --- identity ---------------------------------------------------------

    def bootstrap_identity(self) -> Identity:
        """The identity of ``GROVE_API_KEY``; scoped when ``GROVE_KB_IDS`` is set."""
        scope = tuple(self.settings.kb_scope) or None
        return Identity(
            token_id=BOOTSTRAP_ID,
            name="GROVE_API_KEY",
            role="admin",
            kb_ids=scope,
            bootstrap=True,
        )

    def _identity(self, identity: Identity | None) -> Identity:
        """The given identity, or the bootstrap one for direct service calls."""
        return identity if identity is not None else self.bootstrap_identity()

    def authenticate(self, presented: str) -> Identity:
        """Resolve a bearer token to an identity, or raise ``401 unauthorized``.

        ``GROVE_API_KEY`` is compared with :func:`secrets.compare_digest`;
        managed tokens are looked up by the SHA-256 digest of the plaintext, so
        the plaintext itself is never stored.
        """
        invalid = GroveError(
            "unauthorized",
            "missing or invalid bearer token; send " "Authorization: Bearer <token>",
        )
        if not presented:
            raise invalid
        expected = self.settings.api_key
        if expected and secrets.compare_digest(
            presented.encode("utf-8"), expected.encode("utf-8")
        ):
            return self.bootstrap_identity()
        record = find_token_by_hash(hash_token(presented))
        if record is None:
            raise invalid
        return Identity(
            token_id=record.token_id,
            name=record.name,
            role=record.role,
            kb_ids=record.kb_ids,
            bootstrap=False,
        )

    def whoami(self, identity: Identity) -> dict[str, Any]:
        """``GET /auth/whoami``: the identity behind the presented token."""
        return identity.to_whoami()

    # --- managed tokens ---------------------------------------------------

    def create_token(self, identity: Identity, body: dict[str, Any]) -> dict[str, Any]:
        """``POST /auth/tokens``: issue a token; the plaintext is returned once."""
        require_unscoped_admin(identity)
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            raise GroveError(
                "invalid_request",
                "name must be a non-empty string",
                details={"field": "name"},
            )
        name = name.strip()
        if len(name) > 80:
            raise GroveError(
                "invalid_request",
                f"name is {len(name)} characters, the limit is 80",
                details={"field": "name", "max_length": 80},
            )
        role = body.get("role")
        if role not in ROLE_RANK:
            raise GroveError(
                "invalid_request",
                f"role must be one of {list(ROLE_RANK)}, got {role!r}",
                details={"field": "role"},
            )
        raw_kb_ids = body.get("kb_ids")
        kb_ids: tuple[str, ...] | None
        if raw_kb_ids is None:
            kb_ids = None
        else:
            if not isinstance(raw_kb_ids, list) or not raw_kb_ids:
                raise GroveError(
                    "invalid_request",
                    "kb_ids must be a non-empty array of existing knowledge-base "
                    "ids, or null",
                    details={"field": "kb_ids"},
                )
            missing = [kb_id for kb_id in raw_kb_ids if load_index_row(kb_id) is None]
            if missing:
                raise GroveError(
                    "invalid_request",
                    f"kb_ids contains unknown knowledge bases: {missing}",
                    details={"field": "kb_ids", "missing": missing},
                )
            kb_ids = tuple(raw_kb_ids)
        token_id = f"tok_{secrets.token_hex(8)}"
        plaintext = f"grv_{secrets.token_urlsafe(32)}"
        created_at = _now_iso()
        create_token_record(
            token_id=token_id,
            name=name,
            role=role,
            kb_ids=kb_ids,
            token_hash=hash_token(plaintext),
            created_at=created_at,
        )
        return {
            "token_id": token_id,
            "name": name,
            "role": role,
            "kb_ids": None if kb_ids is None else list(kb_ids),
            "created_at": created_at,
            "token": plaintext,
        }

    def list_tokens(
        self, identity: Identity, limit: int, cursor: str | None
    ) -> dict[str, Any]:
        """``GET /auth/tokens``: managed token metadata, newest first."""
        require_unscoped_admin(identity)
        offset = _decode_cursor(cursor)
        records = list_token_records()
        window = records[offset : offset + limit]
        next_offset = offset + len(window)
        next_cursor = (
            _encode_cursor(next_offset) if next_offset < len(records) else None
        )
        return {
            "items": [
                {
                    "token_id": record.token_id,
                    "name": record.name,
                    "role": record.role,
                    "kb_ids": (None if record.kb_ids is None else list(record.kb_ids)),
                    "created_at": record.created_at,
                }
                for record in window
            ],
            "next_cursor": next_cursor,
        }

    def revoke_token(self, identity: Identity, token_id: str) -> None:
        """``DELETE /auth/tokens/{token_id}``: delete the row; next call is 401."""
        require_unscoped_admin(identity)
        if token_id == BOOTSTRAP_ID:
            raise GroveError(
                "conflict",
                "the bootstrap token (GROVE_API_KEY) cannot be revoked through "
                "the API; rotate it by changing the environment and restarting",
                details={"reason": "bootstrap_token"},
            )
        if not delete_token_record(token_id):
            raise GroveError("not_found", "token not found")

    # --- scope and lookup -------------------------------------------------

    def scoped_ids(self, identity: Identity | None = None) -> list[str]:
        """kb ids this token may see, in index order."""
        ident = self._identity(identity)
        rows = list_index_rows()
        if ident.kb_ids is None:
            return [row.kb_id for row in rows]
        allowed = set(ident.kb_ids)
        return [row.kb_id for row in rows if row.kb_id in allowed]

    def in_scope(self, kb_id: str, identity: Identity | None = None) -> bool:
        return self._identity(identity).in_scope(kb_id)

    def require_row(self, kb_id: str, identity: Identity | None = None) -> IndexRow:
        """The index row for ``kb_id``, or the contract's 404.

        Out-of-scope and non-existent answer with the *same* code and the same
        bytes. The id is deliberately absent from the message: a message that
        echoes it would let a caller distinguish "exists but not yours" from
        "does not exist" by reading the body, which is exactly the probing the
        contract's 404-instead-of-403 rule exists to prevent. Operators diagnose
        from the ``request_id`` (logged with the real kb_id), not from the body.
        """
        if not self.in_scope(kb_id, identity):
            logger.info("kb_id %r is outside this token's scope", kb_id)
            raise GroveError("not_found", "knowledge base not found")
        row = load_index_row(kb_id)
        if row is None:
            raise GroveError("not_found", "knowledge base not found")
        return row

    def descriptor(self, kb_id: str, identity: Identity | None = None) -> Descriptor:
        return build_descriptor(self.settings, self.require_row(kb_id, identity))

    # --- GET /kbs ---------------------------------------------------------

    def list_kbs(
        self,
        limit: int,
        cursor: str | None,
        state: str | None,
        identity: Identity | None = None,
    ) -> dict[str, Any]:
        """A page of summaries, in this token's scope.

        A knowledge base whose legs cannot be measured is reported with the
        degraded state its descriptor would carry rather than omitted: the list
        is a picker, and an entry that disappears when a store blips is worse
        than one that says ``degraded``.
        """
        offset = _decode_cursor(cursor)
        summaries: list[dict[str, Any]] = []
        for kb_id in self.scoped_ids(identity):
            try:
                summary = summarize(self.descriptor(kb_id, identity))
            except GroveError as exc:
                if exc.code == "not_found":
                    continue
                logger.warning(
                    "cannot describe knowledge base %s for the list: %s",
                    kb_id,
                    exc.message,
                )
                continue
            if state and summary["state"] != state:
                continue
            summaries.append(summary)
        window = summaries[offset : offset + limit]
        next_offset = offset + len(window)
        next_cursor = (
            _encode_cursor(next_offset) if next_offset < len(summaries) else None
        )
        return {"items": window, "next_cursor": next_cursor}

    # --- POST /kbs --------------------------------------------------------

    def create_kb(
        self, body: dict[str, Any], identity: Identity | None = None
    ) -> Descriptor:
        """``POST /kbs``: create the row and queue provisioning.

        The row exists immediately (so ``GET /kbs/{kb_id}`` can be polled) and
        starts ``provisioning``; the worker clears the flag after creating the
        index tables and file-storage directory. Names are unique across every
        existing row, including rows still ``deleting``.
        """
        ident = self._identity(identity)
        require_unscoped_admin(ident)
        name = _validated_kb_name(body.get("name"))
        description = _validated_kb_description(body.get("description"))
        index_flavour = body.get("index_type") or "semantica"
        if index_flavour not in KB_INDEX_TYPES:
            raise GroveError(
                "invalid_request",
                f"index_type must be one of {sorted(KB_INDEX_TYPES)}",
                details={"field": "index_type"},
            )
        now = _now_iso()
        config: dict[str, Any] = {
            CONFIG_CREATED_AT: now,
            CONFIG_UPDATED_AT: now,
            CONFIG_PROVISIONING: True,
            CONFIG_INDEX_TYPE: index_flavour,
            CONFIG_DESCRIPTION: description,
        }
        row = create_index_row(
            name=name,
            index_type=KB_INDEX_TYPES[index_flavour],
            config=config,
        )
        self.worker.wake()
        return self.descriptor(row.kb_id, ident)

    # --- PATCH /kbs/{kb_id} -----------------------------------------------

    def update_kb(
        self, kb_id: str, body: dict[str, Any], identity: Identity | None = None
    ) -> Descriptor:
        """``PATCH /kbs/{kb_id}``: rename and/or re-describe a knowledge base."""
        ident = self._identity(identity)
        authorize(ident, kb_id=kb_id, minimum_role="admin")
        row = self.require_row(kb_id, ident)
        if bool(row.config.get(CONFIG_DELETING)):
            raise GroveError("not_found", "knowledge base not found")
        has_name = "name" in body
        has_description = "description" in body
        if not has_name and not has_description:
            raise GroveError(
                "invalid_request",
                "at least one of name or description must be present",
                details={"field": "name"},
            )
        name = _validated_kb_name(body.get("name")) if has_name else None
        description = (
            _validated_kb_description(body.get("description"))
            if has_description
            else None
        )
        current = self.descriptor(kb_id, ident)
        expected_version = body.get("expected_version")
        if expected_version is not None and expected_version != current.version:
            raise GroveError(
                "kb_version_stale",
                f"expected_version {expected_version} does not match the "
                f"current version {current.version}; re-read the descriptor",
                details={
                    "expected_version": expected_version,
                    "current_version": current.version,
                },
            )
        update_index_metadata(
            kb_id,
            name=name,
            description_set=has_description,
            description=description,
            updated_at=_now_iso(),
        )
        return self.descriptor(kb_id, ident)

    # --- DELETE /kbs/{kb_id} ----------------------------------------------

    def delete_kb(self, kb_id: str, identity: Identity | None = None) -> dict[str, Any]:
        """``DELETE /kbs/{kb_id}``: accept teardown and return ``deleting``.

        Idempotent: deleting a kb already flagged ``deleting`` answers the same
        accepted body. The row stays in ``ktem__index`` (and ``GET /kbs/{kb_id}``
        keeps answering 200 with ``state: deleting``) until the worker finishes
        and removes it.
        """
        ident = self._identity(identity)
        authorize(ident, kb_id=kb_id, minimum_role="admin")
        row = self.require_row(kb_id, ident)
        if not bool(row.config.get(CONFIG_DELETING)):
            mark_kb_deleting(row.kb_id, _now_iso())
        self.worker.wake()
        return {"kb_id": row.kb_id, "state": "deleting"}

    # --- files ------------------------------------------------------------

    def _file_write_gate(
        self, kb_id: str, identity: Identity | None = None
    ) -> Descriptor:
        """Scope (404) -> writer role (403) -> kb existence/state gates."""
        ident = self._identity(identity)
        authorize(ident, kb_id=kb_id, minimum_role="writer")
        descriptor = self.descriptor(kb_id, ident)
        file_write_gate(descriptor, self.settings)
        return descriptor

    def upload_file(
        self,
        kb_id: str,
        upload: UploadedFile,
        identity: Identity | None = None,
    ) -> dict[str, Any]:
        """``POST /kbs/{kb_id}/files``: accept one document for async indexing."""
        descriptor = self._file_write_gate(kb_id, identity)
        row = descriptor.index
        file_name = _validated_upload_file_name(upload.file_name)
        content_type = _normalized_content_type(upload.content_type)
        _validate_upload_media(file_name, content_type)
        file_id = str(uuid.uuid4())
        store = get_file_store()
        upload_key = store.upload_key(str(row.kb_id), file_id, file_name)
        work_dir = tmp_dir() / f"upload-{uuid.uuid4().hex}"
        path = work_dir / Path(file_name).name
        sha256 = ""
        size_bytes = 0
        try:
            work_dir.mkdir(parents=True, exist_ok=False)
            path.write_bytes(upload.data)
            sha256 = sha256_file(path)
            size_bytes = path.stat().st_size
            try:
                store.put_file(upload_key, path)
            except Exception as exc:  # noqa: BLE001 - object store failure is 503
                raise GroveError(
                    "upstream_unavailable",
                    f"cannot store uploaded file: {exc}",
                    retry_after_seconds=STORAGE_RETRY_AFTER,
                ) from exc
        except OSError as exc:
            raise GroveError(
                "upstream_unavailable",
                f"cannot store uploaded file: {exc}",
                retry_after_seconds=STORAGE_RETRY_AFTER,
            ) from exc
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
        try:
            record = create_file_record(
                file_id=file_id,
                kb_id=str(row.kb_id),
                file_name=file_name,
                content_type=content_type,
                size_bytes=size_bytes,
                created_at=_now_iso(),
                sha256=sha256,
            )
        except Exception:
            try:
                store.delete(upload_key)
            except Exception:  # noqa: BLE001 - best-effort rollback
                logger.warning("cannot roll back uploaded object %s", upload_key)
            raise
        self.worker.wake()
        return _file_object(record)

    def list_files(
        self,
        kb_id: str,
        limit: int,
        cursor: str | None,
        identity: Identity | None = None,
    ) -> dict[str, Any]:
        """``GET /kbs/{kb_id}/files``: a page of file resources, oldest first."""
        ident = self._identity(identity)
        authorize(ident, kb_id=kb_id, minimum_role="reader")
        row = self.require_row(kb_id, ident)
        if bool(row.config.get(CONFIG_DELETING)):
            raise GroveError("not_found", "knowledge base not found")
        offset = _decode_cursor(cursor)
        records = list_file_records(str(row.kb_id), limit + 1, offset)
        window = records[:limit]
        next_cursor = _encode_cursor(offset + limit) if len(records) > limit else None
        return {
            "kb_id": str(row.kb_id),
            "items": [_file_object(record) for record in window],
            "next_cursor": next_cursor,
        }

    def get_file(
        self, kb_id: str, file_id: str, identity: Identity | None = None
    ) -> dict[str, Any]:
        """``GET /kbs/{kb_id}/files/{file_id}``: one file's indexing status."""
        ident = self._identity(identity)
        authorize(ident, kb_id=kb_id, minimum_role="reader")
        row = self.require_row(kb_id, ident)
        if bool(row.config.get(CONFIG_DELETING)):
            raise GroveError("not_found", "knowledge base not found")
        record = get_file_record(str(row.kb_id), file_id)
        if record is None:
            raise GroveError("not_found", "file not found")
        return _file_object(record)

    def delete_file(
        self, kb_id: str, file_id: str, identity: Identity | None = None
    ) -> None:
        """``DELETE /kbs/{kb_id}/files/{file_id}``: synchronous bounded teardown."""
        descriptor = self._file_write_gate(kb_id, identity)
        row = descriptor.index
        record = get_file_record(str(row.kb_id), file_id)
        if record is None:
            raise GroveError("not_found", "file not found")
        try:
            self.worker.runner.delete_file(row, record)
            purge_file_source_rows(str(row.kb_id), file_id)
            remove_file_bytes(str(row.kb_id), record)
        except GroveError:
            raise
        except Exception as exc:  # noqa: BLE001 - storage failure is a 503
            raise GroveError(
                "upstream_unavailable",
                f"cannot delete file {file_id}: {type(exc).__name__}: {exc}",
                retry_after_seconds=STORAGE_RETRY_AFTER,
            ) from exc
        delete_file_record(str(row.kb_id), file_id)
        self.worker.wake()

    # --- POST /kbs/{kb_id}/search ----------------------------------------

    def search(
        self, kb_id: str, request: dict[str, Any], identity: Identity | None = None
    ) -> dict[str, Any]:
        started = time.perf_counter()
        descriptor = self.descriptor(kb_id, identity)
        if descriptor.state == "deleting":
            raise GroveError("not_found", "knowledge base not found")
        options = self._retrieval_options(descriptor, request)
        retrieval_gate(descriptor, self.settings)
        evidence = self._retrieve(descriptor, options)
        if options["min_score"] is not None:
            evidence = [item for item in evidence if item.score >= options["min_score"]]
        evidence = evidence[: options["top_k"]]
        include = _include_flags(request.get("include"))
        reranked_by = None
        if options["rerank"] and evidence:
            reranked_by = self._reranked_by(descriptor)
        return {
            "kb_id": descriptor.kb_id,
            "kb_version": descriptor.version,
            "query": options["query"],
            "mode": options["mode"],
            "reranked_by": reranked_by,
            "results": [
                item.to_chunk(rank, include)
                for rank, item in enumerate(evidence, start=1)
            ],
            "degraded": self._degraded(descriptor, options, reranked_by),
            "took_ms": _elapsed_ms(started),
        }

    # --- POST /kbs/{kb_id}/chat -------------------------------------------

    def chat(
        self, kb_id: str, request: dict[str, Any], identity: Identity | None = None
    ) -> dict[str, Any]:
        started = time.perf_counter()
        descriptor = self.descriptor(kb_id, identity)
        if descriptor.state == "deleting":
            raise GroveError("not_found", "knowledge base not found")
        options = self._retrieval_options(descriptor, request)
        answer_options = _answer_options(request.get("answer"))
        include_context = bool(request.get("include_context", False))
        retrieval_gate(descriptor, self.settings)
        if not self.settings.chat_configured:
            missing = ", ".join(self.settings.chat_missing_settings)
            raise GroveError(
                "upstream_unavailable",
                "answer synthesis is not configured for this deployment; set "
                f"{missing} to enable POST /kbs/{{kb_id}}/chat",
            )

        evidence = self._retrieve(descriptor, options)[: options["top_k"]]
        if not evidence:
            return {
                "kb_id": descriptor.kb_id,
                "kb_version": descriptor.version,
                "query": options["query"],
                "answer": "知识库里没有检索到与该问题相关的内容。",
                "citations": [],
                "grounded": False,
                "model": self.settings.chat_model or None,
                "degraded": self._degraded(descriptor, options, None),
                "took_ms": _elapsed_ms(started),
            }

        raw_answer = self._generate_answer(options["query"], evidence, answer_options)
        grounded = NO_ANSWER_MARKER not in raw_answer
        answer_text = raw_answer.replace(NO_ANSWER_MARKER, "").strip()
        citations = (
            _citations(raw_answer, evidence, include_context) if grounded else []
        )
        if grounded and not citations:
            # The model answered without a marker: the whole evidence set is
            # what it was given, so cite it in rank order rather than inventing
            # a provenance narrower than the truth.
            citations = _citations("", evidence, include_context)
        reranked_by = self._reranked_by(descriptor) if options["rerank"] else None
        return {
            "kb_id": descriptor.kb_id,
            "kb_version": descriptor.version,
            "query": options["query"],
            "answer": answer_text,
            "citations": citations,
            "grounded": grounded,
            "model": self.settings.chat_model or None,
            "degraded": self._degraded(descriptor, options, reranked_by),
            "took_ms": _elapsed_ms(started),
        }

    # --- ontology ---------------------------------------------------------

    def put_ontology(
        self,
        kb_id: str,
        document: dict[str, Any],
        if_match: str | None = None,
        identity: Identity | None = None,
    ) -> tuple[dict[str, Any], str]:
        """``PUT /kbs/{kb_id}/ontology``: append an imported version.

        The definition changes; already-indexed chunks are untouched (re-
        extraction is an operator-driven rebuild). ``If-Match`` compares
        against ``GET /kbs/{kb_id}``'s ``ETag`` and a mismatch answers ``409
        kb_version_stale`` before anything is written. Returns the new
        version summary and the descriptor ETag after the write.
        """
        ident = self._identity(identity)
        authorize(ident, kb_id=kb_id, minimum_role="admin")
        _validate_ontology_document(document)
        descriptor = self.descriptor(kb_id, ident)
        ontology_write_gate(descriptor, self.settings)
        if_match_value = if_match.strip() if isinstance(if_match, str) else None
        if if_match_value and not _if_match_matches(if_match_value, descriptor.etag):
            raise GroveError(
                "kb_version_stale",
                f"If-Match {if_match_value!r} does not match the current ETag "
                f"{descriptor.etag!r}; re-read the descriptor",
                details={"expected": if_match_value, "actual": descriptor.etag},
            )
        version_label = document.get("version")
        if not isinstance(version_label, str):
            version_label = None
        record = append_ontology_version(
            kb_id,
            document,
            version_label=version_label,
            created_at=_now_iso(),
            source="imported",
            expected_version=descriptor.version if if_match_value else None,
        )
        new_descriptor = self.descriptor(kb_id, ident)
        summary = _ontology_version_summary(
            record,
            is_current=True,
            fallback_created_at=new_descriptor.body["updated_at"],
        )
        return summary, new_descriptor.etag

    def ontology_versions(
        self,
        kb_id: str,
        limit: int,
        cursor: str | None,
        identity: Identity | None = None,
    ) -> dict:
        """``GET /kbs/{kb_id}/ontology/versions``: history, newest first.

        Reads ``grove_ontology_versions``. A kb that predates version history
        has only ``obie_ontology``; that document is reported as its single
        version (content-addressed id, ``source: generated``), never a 500.
        A kb with no ontology at all answers an empty page.
        """
        ident = self._identity(identity)
        authorize(ident, kb_id=kb_id, minimum_role="reader")
        descriptor = self.descriptor(kb_id, ident)
        if descriptor.state == "deleting":
            raise GroveError("not_found", "knowledge base not found")
        fallback_created_at = descriptor.body["updated_at"]
        records = resolved_ontology_versions(
            descriptor.index.config, fallback_created_at
        )
        current = current_ontology_version(descriptor.index.config, fallback_created_at)
        current_id = current.version_id if current is not None else None
        items = [
            _ontology_version_summary(
                record,
                is_current=record.version_id == current_id,
                fallback_created_at=fallback_created_at,
            )
            for record in reversed(records)
        ]
        offset = _decode_cursor(cursor)
        window = items[offset : offset + limit]
        next_offset = offset + len(window)
        next_cursor = _encode_cursor(next_offset) if next_offset < len(items) else None
        return {
            "kb_id": kb_id,
            "items": window,
            "next_cursor": next_cursor,
        }

    def ontology_version(
        self,
        kb_id: str,
        version_id: str,
        format_name: str,
        identity: Identity | None = None,
    ) -> tuple:
        """One ontology version in ``format_name``; returns ``(media_type, body)``.

        ``version_id`` may be ``current`` or any id from the history (including
        the legacy content-addressed id). An unknown id is a 404, not a
        fallback to the current version.
        """
        ident = self._identity(identity)
        authorize(ident, kb_id=kb_id, minimum_role="reader")
        descriptor = self.descriptor(kb_id, ident)
        if descriptor.state == "deleting":
            raise GroveError("not_found", "knowledge base not found")
        fallback_created_at = descriptor.body["updated_at"]
        records = resolved_ontology_versions(
            descriptor.index.config, fallback_created_at
        )
        if not records:
            raise GroveError("not_found", f"knowledge base {kb_id!r} has no ontology")
        current = current_ontology_version(descriptor.index.config, fallback_created_at)
        if version_id == "current":
            record = current
        else:
            record = next(
                (item for item in records if item.version_id == version_id), None
            )
        if record is None:
            current_id = current.version_id if current is not None else None
            raise GroveError(
                "not_found",
                f"ontology version {version_id!r} does not exist; "
                f"the current version is {current_id!r}",
            )
        document = record.document
        if format_name == "json":
            return (
                "application/json",
                json.dumps(document, ensure_ascii=False).encode("utf-8"),
            )
        available = ontology_serializer.available_formats()
        if format_name not in available:
            # The spec documents 406 for an unavailable format, but the error
            # code enum has no 406-specific member, so the code stays
            # `invalid_request` and the status is overridden.
            raise GroveError(
                "invalid_request",
                f"format {format_name!r} is not available for this ontology; "
                f"available formats are {available}",
                details={"format": format_name, "available": available},
                http_status=406,
            )
        normalized = ontology_serializer.normalize_ontology(document)
        media_type, rendered = ontology_serializer.serialize(normalized, format_name)
        return media_type, rendered.encode("utf-8")

    def ontology_etag(
        self,
        kb_id: str,
        identity: Identity | None = None,
        version_id: str | None = None,
    ) -> str:
        """ETag for one ontology version (the current one when unspecified).

        Derived from the version id: each version is immutable, so its id is
        the natural strong identity of that representation, and an old
        version's ETag does not change when a new version is appended.
        """
        ident = self._identity(identity)
        authorize(ident, kb_id=kb_id, minimum_role="reader")
        descriptor = self.descriptor(kb_id, ident)
        if descriptor.state == "deleting":
            raise GroveError("not_found", "knowledge base not found")
        fallback_created_at = descriptor.body["updated_at"]
        records = resolved_ontology_versions(
            descriptor.index.config, fallback_created_at
        )
        if not records:
            raise GroveError("not_found", f"knowledge base {kb_id!r} has no ontology")
        if version_id in (None, "current"):
            record = current_ontology_version(
                descriptor.index.config, fallback_created_at
            )
        else:
            record = next(
                (item for item in records if item.version_id == version_id), None
            )
        if record is None:
            raise GroveError("not_found", "ontology version not found")
        return f'W/"{record.version_id}"'

    # --- GET /health ------------------------------------------------------

    def health(self) -> tuple[dict[str, Any], int]:
        """Liveness plus per-dependency readiness, and the matching HTTP status."""
        checks: dict[str, str] = {}
        required_down: list[str] = []
        optional_down: list[str] = []

        def record(name: str, state: str) -> None:
            checks[name] = state
            if state in {"ok", "disabled"}:
                return
            if name in self.settings.health_optional:
                optional_down.append(name)
            else:
                required_down.append(name)

        # Qdrant: the HTTP health endpoint, not a collection probe -- health is
        # about the deployment, not about one knowledge base. Only a qdrant
        # deployment uses this leg: another backend reports it disabled even
        # when a leftover KH_SEMANTICA_QDRANT_URL is still configured, never a
        # misleading `ok` (docs/VECTOR_BACKEND.md §1/§2).
        if self.settings.vector_backend != "qdrant" or not self.settings.qdrant_url:
            record("qdrant", "disabled")
        else:
            record("qdrant", _probe_qdrant(self.settings))

        # FalkorDB: one PING over the RESP port.
        if not self.settings.graph_host:
            record("falkordb", "disabled")
        else:
            record("falkordb", _probe_falkordb(self.settings))

        # The index database and the ontology documents inside it.
        try:
            rows = list_index_rows()
        except GroveError as exc:
            logger.warning("health: index database unusable: %s", exc.message)
            record("index_db", "error")
            record("ontology", "error")
        else:
            ontology_documents = [
                document
                for document in (stored_ontology(row.config) for row in rows)
                if document is not None
            ]
            all_valid = all(
                _ontology_is_valid(document) for document in ontology_documents
            )
            record("ontology", "ok" if all_valid else "degraded")

        # The embedding leg: configured is all we can say without loading a
        # model, and loading one in a health probe would cost seconds.
        record(
            "embedding",
            "ok" if self.settings.embedding_model else "disabled",
        )

        # The reranker is soft: its absence lowers ranking quality only.
        record("reranker", _probe_reranker(self.settings))

        # Answer synthesis is required by exactly one endpoint, so a deployment
        # without it is degraded, not broken.
        record("chat", "ok" if self.settings.chat_configured else "disabled")

        status = "ok"
        if required_down:
            status = "error"
        elif optional_down or any(state == "degraded" for state in checks.values()):
            status = "degraded"
        body = {
            "status": status,
            "version": self.settings.service_version,
            "commit": self.settings.service_commit,
            "checks": checks,
        }
        http_status = 503 if status == "error" else 200
        return body, http_status

    # --- retrieval internals ---------------------------------------------

    def _retrieval_options(
        self, descriptor: Descriptor, request: dict[str, Any]
    ) -> dict[str, Any]:
        """Validate a search/chat request against this knowledge base.

        Everything rejected here would otherwise be a silently different answer:
        an out-of-range ``top_k``, a mode this deployment cannot run, a filter
        that is not implemented, or a stale ``expected_version``.
        """
        capabilities = descriptor.body["retrieval"]
        query = request.get("query")
        if not isinstance(query, str) or not query.strip():
            raise GroveError(
                "invalid_request",
                "query must be a non-empty string",
                details={"field": "query"},
            )
        if len(query) > MAX_QUERY_LENGTH:
            raise GroveError(
                "invalid_request",
                f"query is {len(query)} characters, the limit is {MAX_QUERY_LENGTH}",
                details={"field": "query", "max_length": MAX_QUERY_LENGTH},
            )

        top_k = request.get("top_k")
        if top_k is None:
            top_k = capabilities["default_top_k"] or DEFAULT_TOP_K
        if not isinstance(top_k, int) or isinstance(top_k, bool):
            raise GroveError(
                "invalid_request",
                "top_k must be an integer",
                details={"field": "top_k"},
            )
        if top_k < 1 or top_k > MAX_TOP_K:
            raise GroveError(
                "invalid_request",
                f"top_k must be between 1 and {MAX_TOP_K}, got {top_k}",
                details={"field": "top_k", "max": MAX_TOP_K},
            )

        mode = request.get("mode") or capabilities["default_mode"]
        available_modes = capabilities["modes"]
        if mode not in available_modes:
            raise GroveError(
                "invalid_request",
                f"mode {mode!r} is not available for this knowledge base; "
                f"available modes are {available_modes}",
                details={"field": "mode", "available": available_modes},
            )

        filters = request.get("filters") or {}
        unsupported = [
            name for name in filters if name not in capabilities["supported_filters"]
        ]
        if unsupported:
            raise GroveError(
                "invalid_request",
                f"filter(s) {unsupported} are not supported by this knowledge "
                f"base; supported filters are {capabilities['supported_filters']}",
                details={
                    "field": "filters",
                    "unsupported": unsupported,
                    "supported": capabilities["supported_filters"],
                },
            )

        include = request.get("include") or {}
        if include.get("vectors"):
            raise GroveError(
                "invalid_request",
                "include.vectors is not available: this service returns "
                "chunk metadata, not stored embeddings",
                details={"field": "include.vectors"},
            )

        expected_version = request.get("expected_version")
        if expected_version is not None and expected_version != descriptor.version:
            raise GroveError(
                "kb_version_stale",
                f"expected_version {expected_version} does not match the "
                f"current version {descriptor.version}; re-read the descriptor",
                details={
                    "expected_version": expected_version,
                    "current_version": descriptor.version,
                },
            )

        min_score = request.get("min_score")
        if min_score is not None:
            if not isinstance(min_score, (int, float)) or isinstance(min_score, bool):
                raise GroveError(
                    "invalid_request",
                    "min_score must be a number",
                    details={"field": "min_score"},
                )
            if min_score < 0 or min_score > 1:
                raise GroveError(
                    "invalid_request",
                    f"min_score must be between 0 and 1, got {min_score}",
                    details={"field": "min_score", "min": 0, "max": 1},
                )

        return {
            "query": query,
            "top_k": top_k,
            "mode": mode,
            "rerank": mode == "vector_rerank",
            "file_ids": list(filters.get("file_ids") or []),
            "min_score": None if min_score is None else float(min_score),
        }

    def _retrieve(
        self, descriptor: Descriptor, options: dict[str, Any]
    ) -> list[Evidence]:
        """Run the Semantica retrieval pipeline for this knowledge base."""
        doc_ids = options["file_ids"] or self._all_file_ids(descriptor.kb_id)
        if not doc_ids:
            return []
        try:
            from ktem.index.file.semantica.pipelines import SemanticaRetrievalPipeline
        except Exception as exc:  # noqa: BLE001 - report, never a bare 500
            raise GroveError(
                "internal",
                "the retrieval pipeline is not importable: "
                f"{type(exc).__name__}: {exc}",
            ) from exc

        retriever = SemanticaRetrievalPipeline(
            top_k=options["top_k"],
            use_reranking=options["rerank"],
        )
        from ..graph_retrieval import resolve_graph_retrieval_enabled

        retriever.graph_retrieval_enabled = resolve_graph_retrieval_enabled(
            descriptor.index.config
        )
        vectors = descriptor.vectors
        if vectors is None:
            raise GroveError(
                "kb_not_ready",
                "knowledge base holds no vectors yet",
                retry_after_seconds=STORAGE_RETRY_AFTER,
            )
        retriever.collection_name = vectors.collection
        try:
            documents = retriever.run(options["query"], doc_ids=doc_ids) or []
        except GroveError:
            raise
        except Exception as exc:  # noqa: BLE001 - a leg/model failure is a 503
            raise GroveError(
                "upstream_unavailable",
                f"retrieval failed: {type(exc).__name__}: {exc}",
                retry_after_seconds=STORAGE_RETRY_AFTER,
            ) from exc

        evidence: list[Evidence] = []
        for document in documents:
            metadata = dict(getattr(document, "metadata", {}) or {})
            evidence.append(
                Evidence(
                    chunk_id=str(metadata.get("chunk_id") or ""),
                    score=float(getattr(document, "score", 0.0) or 0.0),
                    file_id=str(metadata.get("file_id") or ""),
                    file_name=str(metadata.get("file_name") or ""),
                    page_label=str(metadata.get("page_label") or ""),
                    text=str(getattr(document, "text", "") or ""),
                    metadata=metadata,
                )
            )
        return evidence

    def _all_file_ids(self, kb_id: str) -> list[str]:
        """Every document id in the index, for an unfiltered query.

        The retrieval pipeline needs an explicit scope; without a filter the
        scope is "everything this knowledge base holds", read from its own
        source table rather than inferred.
        """
        import sqlite3

        if not kb_id.isalnum():
            raise GroveError("internal", f"unexpected kb_id {kb_id!r}")
        path = index_db_path()
        if not path.is_file():
            return []
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            try:
                rows = connection.execute(
                    f"SELECT id FROM index__{kb_id}__source ORDER BY id"  # noqa: S608
                ).fetchall()
            except sqlite3.Error:
                return []
        finally:
            connection.close()
        return [str(row[0]) for row in rows if row[0]]

    def _reranked_by(self, descriptor: Descriptor) -> str | None:
        rerank = descriptor.body["retrieval"]["rerank"]
        if not rerank.get("enabled"):
            return None
        return rerank.get("model")

    def _degraded(
        self,
        descriptor: Descriptor,
        options: dict[str, Any],
        reranked_by: str | None,
    ) -> bool:
        """Whether a non-essential component was skipped for this response."""
        if options["rerank"] and reranked_by is None:
            return True
        return descriptor.state == "degraded"

    def _generate_answer(
        self,
        query: str,
        evidence: list[Evidence],
        answer_options: dict[str, str],
    ) -> str:
        """Ask the configured OpenAI-compatible endpoint for a grounded answer."""
        import requests

        language = answer_options.get("language") or "the question's language"
        style = answer_options.get("style") or "concise"
        excerpts = "\n\n".join(
            f"[{position}] ({item.file_name or 'unknown'})\n{item.text}"
            for position, item in enumerate(evidence, start=1)
        )
        user_prompt = (
            f"Excerpts:\n\n{excerpts}\n\n"
            f"Question: {query}\n\n"
            f"{_STYLE_INSTRUCTIONS.get(style, _STYLE_INSTRUCTIONS['concise'])} "
            f"Answer in {language}."
        )
        payload = {
            "model": self.settings.chat_model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": CHAT_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        url = f"{self.settings.chat_api_base.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.chat_api_key}",
            "Content-Type": "application/json",
        }
        try:
            response = requests.post(url, json=payload, headers=headers, timeout=120)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise GroveError(
                "upstream_unavailable",
                f"answer model call failed: {type(exc).__name__}: {exc}",
                retry_after_seconds=STORAGE_RETRY_AFTER,
            ) from exc
        try:
            message = response.json()["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise GroveError(
                "upstream_unavailable",
                f"answer model returned an unusable response: {exc}",
                retry_after_seconds=STORAGE_RETRY_AFTER,
            ) from exc
        if not isinstance(message, str):
            raise GroveError(
                "upstream_unavailable",
                "answer model returned a non-text message",
                retry_after_seconds=STORAGE_RETRY_AFTER,
            )
        return message.strip()


# --- helpers --------------------------------------------------------------


#: Used only when the loader module cannot be imported (e.g. a stripped test
#: environment); the live whitelist is read from ktem's loader registry.
_FALLBACK_UPLOAD_EXTENSIONS = (
    ".doc",
    ".docx",
    ".html",
    ".jpeg",
    ".jpg",
    ".md",
    ".mhtml",
    ".pdf",
    ".png",
    ".pptx",
    ".tif",
    ".tiff",
    ".txt",
    ".xls",
    ".xlsx",
)

#: Non-guessable media types accepted for a few common loader suffixes.
_EXTRA_MEDIA_TYPES = {
    ".html": {"application/xhtml+xml", "text/plain"},
    ".md": {"text/x-markdown", "text/plain"},
    ".mhtml": {"multipart/related", "application/x-mimearchive", "text/html"},
    ".txt": {"text/plain"},
}


@cache
def _supported_upload_extensions() -> frozenset[str]:
    """Tokenizer/loader suffix whitelist derived from ktem's file extractors."""
    import importlib

    try:
        module = importlib.import_module("kotaemon.indices.ingests.files")
        extractors = module.KH_DEFAULT_FILE_EXTRACTORS
        return frozenset(str(ext).lower() for ext in extractors)
    except Exception:  # noqa: BLE001 - keep the service importable/testable
        return frozenset(_FALLBACK_UPLOAD_EXTENSIONS)


@cache
def _allowed_media_types(suffix: str) -> frozenset[str]:
    allowed: set[str] = set()
    guessed, _ = mimetypes.guess_type(f"upload{suffix}")
    if guessed:
        allowed.add(guessed.lower())
    allowed.update(_EXTRA_MEDIA_TYPES.get(suffix, set()))
    return frozenset(allowed)


def _validated_upload_file_name(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise GroveError(
            "invalid_request",
            "the file part must carry a non-empty filename",
            details={"field": "file"},
        )
    name = raw.replace("\\", "/").split("/")[-1]
    if not name or name in (".", "..") or "\x00" in name:
        raise GroveError(
            "invalid_request",
            "the upload filename is not usable",
            details={"field": "file"},
        )
    return name


def _normalized_content_type(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    base = raw.split(";", 1)[0].strip().lower()
    return base or None


def _validate_upload_media(file_name: str, content_type: str | None) -> None:
    suffix = Path(file_name).suffix.lower()
    supported = _supported_upload_extensions()
    if suffix not in supported:
        guessed, _ = mimetypes.guess_type(file_name)
        raise GroveError(
            "unsupported_media_type",
            f"file type {suffix or '(no extension)'} is not supported; "
            f"supported suffixes are {sorted(supported)}",
            details={
                "content_type": content_type or guessed or "application/octet-stream",
                "file_name": file_name,
            },
        )
    if content_type and content_type != "application/octet-stream":
        allowed = _allowed_media_types(suffix)
        if allowed and content_type not in allowed:
            raise GroveError(
                "unsupported_media_type",
                f"content type {content_type!r} is not supported for {suffix}",
                details={"content_type": content_type, "file_name": file_name},
            )


def _file_object(record: FileRecord) -> dict[str, Any]:
    """The contract's ``FileObject`` projection of one ``grove__files`` row."""
    return {
        "file_id": record.file_id,
        "file_name": record.file_name,
        "content_type": record.content_type,
        "size_bytes": record.size_bytes,
        "status": record.status,
        "status_reason": record.status_reason,
        "chunk_count": record.chunk_count,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "indexed_at": record.indexed_at,
    }


def _validated_kb_name(raw: Any) -> str:
    """``name``: non-empty, at most 120 characters (contract lengths)."""
    if not isinstance(raw, str) or not raw.strip():
        raise GroveError(
            "invalid_request",
            "name must be a non-empty string",
            details={"field": "name"},
        )
    if len(raw) > MAX_KB_NAME_LENGTH:
        raise GroveError(
            "invalid_request",
            f"name must be at most {MAX_KB_NAME_LENGTH} characters",
            details={"field": "name"},
        )
    return raw


def _validated_kb_description(raw: Any) -> str | None:
    """``description``: null or a string of at most 2000 characters."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise GroveError(
            "invalid_request",
            "description must be a string or null",
            details={"field": "description"},
        )
    if len(raw) > MAX_KB_DESCRIPTION_LENGTH:
        raise GroveError(
            "invalid_request",
            f"description must be at most {MAX_KB_DESCRIPTION_LENGTH} characters",
            details={"field": "description"},
        )
    return raw


def _validate_ontology_document(document: dict[str, Any]) -> None:
    """Validate a PUT ontology body against ``OntologyDocument``.

    The HTTP layer already validates request bodies; this keeps direct service
    calls on the same contract and reports the offending field the same way.
    """
    problems = validate_payload("OntologyDocument", document)
    if not problems:
        return
    prefix = "OntologyDocument."
    relative = [
        FieldProblem(
            problem.path[len(prefix) :]
            if problem.path.startswith(prefix)
            else problem.path,
            problem.message,
        )
        for problem in problems
    ]
    raise GroveError(
        "invalid_request",
        f"invalid ontology document: {relative[0]}",
        details={
            "problems": [str(problem) for problem in relative],
            "field": relative[0].path,
        },
    )


def _ontology_version_summary(
    record: OntologyVersionRecord,
    *,
    is_current: bool,
    fallback_created_at: str = "",
) -> dict[str, Any]:
    """The ``OntologyVersionSummary`` projection of one stored version."""
    normalized = ontology_serializer.normalize_ontology(record.document)
    return {
        "version_id": record.version_id,
        "version_label": record.version_label,
        "created_at": record.created_at or fallback_created_at,
        "is_current": is_current,
        "class_count": normalized.class_count,
        "property_count": normalized.property_count,
        "source": record.source,
    }


def _if_match_matches(if_match: str, etag: str) -> bool:
    """Whether an ``If-Match`` header accepts ``etag``.

    Handles a list of validators, ``*`` and an optional weak prefix; the value
    after ``W/`` identifies the representation, matching ``If-None-Match``.
    """
    for candidate in (item.strip() for item in if_match.split(",")):
        if not candidate:
            continue
        if candidate == "*":
            return True
        if candidate == etag or _unweak_etag(candidate) == _unweak_etag(etag):
            return True
    return False


def _unweak_etag(validator: str) -> str:
    return validator[2:] if validator.startswith("W/") else validator


def _now_iso() -> str:
    """Current time as an ISO-8601 timestamp with offset (``date-time``).

    Microsecond precision keeps ``GET /auth/tokens`` (newest first) ordered even
    when two tokens are issued within the same second.
    """
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def _elapsed_ms(started: float) -> int:
    return max(0, int(round((time.perf_counter() - started) * 1000)))


def _include_flags(raw: Any) -> dict[str, bool]:
    raw = raw or {}
    return {
        "text": bool(raw.get("text", True)),
        "metadata": bool(raw.get("metadata", True)),
        # `vectors` is refused in _retrieval_options; it stays false here so the
        # key is always present and never accidentally populated.
        "vectors": False,
    }


def _answer_options(raw: Any) -> dict[str, str]:
    raw = raw or {}
    options: dict[str, str] = {}
    if isinstance(raw.get("language"), str) and raw["language"].strip():
        options["language"] = raw["language"].strip()
    if isinstance(raw.get("style"), str) and raw["style"].strip():
        options["style"] = raw["style"].strip()
    return options


def _citations(
    answer: str, evidence: list[Evidence], include_context: bool
) -> list[dict[str, Any]]:
    """Citations for the markers the answer used, in reference order.

    A marker that points past the evidence (a hallucinated ``[7]``) is dropped:
    citing a chunk that was never supplied would be worse than citing fewer.
    """
    referenced = [int(match) for match in _CITATION_MARKER.findall(answer or "")]
    ordered: list[int] = []
    for position in referenced:
        if 1 <= position <= len(evidence) and position not in ordered:
            ordered.append(position)
    if not ordered:
        ordered = list(range(1, len(evidence) + 1))
    citations: list[dict[str, Any]] = []
    for index, position in enumerate(ordered, start=1):
        item = evidence[position - 1]
        citations.append(
            {
                "index": index,
                "chunk_id": item.chunk_id,
                "file_id": item.file_id,
                "file_name": item.file_name,
                "page_label": item.page_label,
                "score": item.score,
                # The model is not asked for span offsets, so a citation is
                # chunk-level; `quote` is null rather than a guessed substring.
                "quote": None,
                "text": item.text if include_context else None,
            }
        )
    return citations


def _encode_cursor(offset: int) -> str:
    import base64

    return base64.urlsafe_b64encode(
        json.dumps({"offset": offset}).encode("utf-8")
    ).decode("ascii")


def _decode_cursor(cursor: str | None) -> int:
    """Offset from an opaque cursor; a malformed cursor is an invalid request."""
    if not cursor:
        return 0
    import base64

    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        offset = int(payload["offset"])
    except (ValueError, KeyError, TypeError) as exc:
        raise GroveError(
            "invalid_request",
            "cursor is not a value this service issued",
            details={"field": "cursor"},
        ) from exc
    if offset < 0:
        raise GroveError(
            "invalid_request",
            "cursor is not a value this service issued",
            details={"field": "cursor"},
        )
    return offset


def _probe_qdrant(settings: GroveApiSettings) -> str:
    import requests

    url = f"{settings.qdrant_url.rstrip('/')}/healthz"
    headers = {"api-key": settings.qdrant_api_key} if settings.qdrant_api_key else {}
    try:
        response = requests.get(url, timeout=5, headers=headers)
    except requests.RequestException:
        return "error"
    return "ok" if 200 <= response.status_code < 300 else "error"


def _probe_falkordb(settings: GroveApiSettings) -> str:
    """One ``PING`` over the RESP port; any driver failure is an error."""
    try:
        from ktem.index.file.semantica.syspath import ensure_semantica_importable
    except Exception:  # noqa: BLE001 - the hook is optional outside the app
        ensure_semantica_importable = None
    if ensure_semantica_importable is not None:
        ensure_semantica_importable()
    try:
        import importlib

        falkordb_module = importlib.import_module("falkordb")
    except ImportError:
        return "error"
    try:
        client = falkordb_module.FalkorDB(
            host=settings.graph_host,
            port=settings.graph_port,
            password=settings.graph_password or None,
            socket_timeout=5,
            socket_connect_timeout=5,
        )
        try:
            client.connection.ping()
        finally:
            client.connection.close()
    except Exception:  # noqa: BLE001 - any failure here is an error state
        return "error"
    return "ok"


def _probe_reranker(settings: GroveApiSettings) -> str:
    try:
        from ktem.index.file.semantica.pipelines import reranker_status

        state, _detail = reranker_status()
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        logger.warning("health: reranker status unreadable: %s", exc)
        return "error"
    return "degraded" if state == "degraded" else "ok"


def _ontology_is_valid(document: dict[str, Any]) -> bool:
    try:
        normalized = ontology_serializer.normalize_ontology(document)
    except ontology_serializer.OntologySerializationError:
        return False
    return normalized.class_count > 0


def validate_response(schema_name: str, payload: dict[str, Any], label: str) -> list:
    """Validate a response against the contract's field table and log problems.

    A problem is logged, not raised: the contract is the authority, but a
    validation bug in a running service must not turn a working answer into a
    500. The verbatim problems are returned so a caller (a test, or the
    ``X-Grove-Contract`` header path) can act on them.
    """
    problems = validate_payload(schema_name, payload)
    for problem in problems:
        logger.error(
            "grove api response violates %s (%s): %s", schema_name, label, problem
        )
    return problems
