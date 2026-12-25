"""The contract's field tables, and a validator that enforces them.

``grove-openapi.yaml`` is the authority, but it lives in the design repository,
not next to the code, so the service cannot read it at runtime. This module is
therefore a transcription of the spec's ``components.schemas`` onto a small
declarative form, used for three things:

    - validating a response before it leaves the service
      (:func:`validate_payload`), so a handler that drops a required field or
      invents one fails a test instead of a client;
    - validating a request body (:func:`validate_payload` on the request schemas),
      so a bad request answers the contract's ``400 invalid_request`` with the
      offending field in ``details`` instead of FastAPI's ``422``;
    - giving ``scripts/check_grove_api_schema.py`` something to compare the YAML
      against, which is how the transcription is kept honest
      (:func:`schema_field_map`).

``additionalProperties: false`` is reproduced everywhere the spec has it: an
unknown key is a validation failure, because a field the spec does not define is
not part of the contract even when it looks harmless.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

__all__ = [
    "FieldSpec",
    "ObjectSpec",
    "SCHEMAS",
    "FieldProblem",
    "validate_payload",
    "schema_field_map",
    "describe_schema",
]

_STRING = "string"
_INTEGER = "integer"
_NUMBER = "number"
_BOOLEAN = "boolean"
_ARRAY = "array"
_OBJECT = "object"


@dataclass(frozen=True)
class FieldSpec:
    """One property of an object schema."""

    kind: str
    nullable: bool = False
    enum: tuple[Any, ...] = ()
    #: Nested schema for an object, or for the items of an array of objects.
    schema: Optional[str] = None
    items: Optional["FieldSpec"] = None
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    #: ``additionalProperties: <schema>`` on a map-shaped object.
    map_of: Optional[str] = None
    format: Optional[str] = None


@dataclass(frozen=True)
class ObjectSpec:
    """One named schema.

    ``scalar`` is set for the spec's non-object schemas (``KbState`` is a string
    with an enum). Modelling those as a one-field object would misreport the type
    of every field that references them, so they carry their own kind.
    """

    fields: dict[str, FieldSpec]
    required: tuple[str, ...] = ()
    #: ``additionalProperties``: false in the spec everywhere except the maps
    #: declared with :attr:`FieldSpec.map_of`.
    additional: bool = False
    scalar: Optional[FieldSpec] = None


class _S:
    """Shorthands for the field kinds used throughout ``components.schemas``."""

    @staticmethod
    def string(
        nullable: bool = False,
        enum: tuple[Any, ...] = (),
        format: Optional[str] = None,
        schema: Optional[str] = None,
    ) -> FieldSpec:
        """A string field.

        ``schema`` names the spec schema this field mirrors when the code keeps
        the value inline instead of behind a ``$ref`` (``state`` -> ``KbState``).
        It is metadata for the contract comparison only; validation is unchanged.
        """
        return FieldSpec(
            _STRING, nullable=nullable, enum=enum, format=format, schema=schema
        )

    @staticmethod
    def integer(
        nullable: bool = False,
        minimum: Optional[float] = None,
        maximum: Optional[float] = None,
    ) -> FieldSpec:
        return FieldSpec(_INTEGER, nullable=nullable, minimum=minimum, maximum=maximum)

    @staticmethod
    def number(
        nullable: bool = False,
        minimum: Optional[float] = None,
        maximum: Optional[float] = None,
    ) -> FieldSpec:
        return FieldSpec(_NUMBER, nullable=nullable, minimum=minimum, maximum=maximum)

    @staticmethod
    def boolean(nullable: bool = False) -> FieldSpec:
        return FieldSpec(_BOOLEAN, nullable=nullable)

    @staticmethod
    def ref(schema: str, nullable: bool = False) -> FieldSpec:
        return FieldSpec(_OBJECT, nullable=nullable, schema=schema)

    @staticmethod
    def array_of(
        schema: str, nullable: bool = False, enum: tuple[Any, ...] = ()
    ) -> FieldSpec:
        return FieldSpec(
            _ARRAY,
            nullable=nullable,
            enum=enum,
            items=FieldSpec(_OBJECT, schema=schema),
        )

    @staticmethod
    def array_scalar(
        kind: str, nullable: bool = False, enum: tuple[Any, ...] = ()
    ) -> FieldSpec:
        return FieldSpec(_ARRAY, nullable=nullable, items=FieldSpec(kind, enum=enum))

    @staticmethod
    def map_of(kind: str, nullable: bool = False) -> FieldSpec:
        return FieldSpec(_OBJECT, nullable=nullable, map_of=kind)


_S = _S

_ERROR_CODES = (
    "invalid_request",
    "unauthorized",
    "forbidden",
    "not_found",
    "conflict",
    "kb_version_stale",
    "payload_too_large",
    "unsupported_media_type",
    "rate_limited",
    "kb_rebuilding",
    "kb_not_ready",
    "upstream_unavailable",
    "internal",
)

_KB_STATES = (
    "provisioning",
    "ready",
    "rebuilding",
    "migration_pending",
    "degraded",
    "deleting",
)

_TOKEN_ROLES = ("reader", "writer", "admin")

_FILE_STATUSES = ("pending", "indexing", "ready", "failed")

_INDEX_TYPES = ("semantica", "collection")

_RETRIEVAL_MODES = ("vector", "vector_rerank")

_ONTOLOGY_FORMATS = ("json", "turtle", "rdfxml", "json-ld")


SCHEMAS: dict[str, ObjectSpec] = {
    # --- scalar schemas ---------------------------------------------------
    # The spec names this one and gives it a type and an enum but no fields, so
    # it is modelled as a scalar. Call sites use the equivalent inline
    # `string` + enum: a value-typed field needs no indirection, and describing
    # it as an object here would make every `state` field validate as an object.
    "KbState": ObjectSpec(
        fields={},
        scalar=FieldSpec(_STRING, enum=_KB_STATES),
    ),
    # `FileStatus` and `TokenRole` are scalars for the same reason as `KbState`:
    # the spec names a string enum with no fields, and fields that reference them
    # mirror the enum inline (see `_S.string(..., schema=...)`).
    "FileStatus": ObjectSpec(
        fields={},
        scalar=FieldSpec(_STRING, enum=_FILE_STATUSES),
    ),
    "TokenRole": ObjectSpec(
        fields={},
        scalar=FieldSpec(_STRING, enum=_TOKEN_ROLES),
    ),
    "ErrorEnvelope": ObjectSpec(
        fields={
            "error": _S.ref("ErrorObject"),
        },
        required=("error",),
    ),
    "ErrorObject": ObjectSpec(
        fields={
            "code": _S.string(enum=_ERROR_CODES),
            "message": _S.string(),
            "request_id": _S.string(),
            "retry_after_seconds": _S.integer(nullable=True),
            "details": _S.map_of("any", nullable=True),
        },
        required=("code", "message", "request_id"),
    ),
    "HealthStatus": ObjectSpec(
        fields={
            "status": _S.string(enum=("ok", "degraded", "error")),
            "version": _S.string(),
            "commit": _S.string(),
            "checks": _S.map_of("enum:ok,degraded,error,disabled"),
        },
        required=("status", "version", "checks"),
    ),
    # --- auth -------------------------------------------------------------
    "WhoAmI": ObjectSpec(
        fields={
            "token_id": _S.string(),
            "name": _S.string(),
            "role": _S.string(enum=_TOKEN_ROLES, schema="TokenRole"),
            "kb_ids": _S.array_scalar(_STRING, nullable=True),
            "bootstrap": _S.boolean(),
        },
        required=("token_id", "name", "role", "kb_ids", "bootstrap"),
    ),
    "CreateTokenRequest": ObjectSpec(
        fields={
            "name": _S.string(),
            "role": _S.string(enum=_TOKEN_ROLES, schema="TokenRole"),
            "kb_ids": _S.array_scalar(_STRING, nullable=True),
        },
        required=("name", "role"),
    ),
    "TokenIssued": ObjectSpec(
        fields={
            "token_id": _S.string(),
            "name": _S.string(),
            "role": _S.string(enum=_TOKEN_ROLES, schema="TokenRole"),
            "kb_ids": _S.array_scalar(_STRING, nullable=True),
            "created_at": _S.string(format="date-time"),
            "token": _S.string(),
        },
        required=("token_id", "name", "role", "kb_ids", "created_at", "token"),
    ),
    "TokenSummary": ObjectSpec(
        fields={
            "token_id": _S.string(),
            "name": _S.string(),
            "role": _S.string(enum=_TOKEN_ROLES, schema="TokenRole"),
            "kb_ids": _S.array_scalar(_STRING, nullable=True),
            "created_at": _S.string(format="date-time"),
        },
        required=("token_id", "name", "role", "kb_ids", "created_at"),
    ),
    "TokenList": ObjectSpec(
        fields={
            "items": _S.array_of("TokenSummary"),
            "next_cursor": _S.string(nullable=True),
        },
        required=("items",),
    ),
    # --- knowledge bases --------------------------------------------------
    "KbSummary": ObjectSpec(
        fields={
            "kb_id": _S.string(),
            "name": _S.string(),
            "description": _S.string(nullable=True),
            "state": _S.string(enum=_KB_STATES, schema="KbState"),
            "created_at": _S.string(format="date-time"),
            "updated_at": _S.string(format="date-time"),
            "version": _S.integer(minimum=1),
        },
        required=(
            "kb_id",
            "name",
            "state",
            "created_at",
            "updated_at",
            "version",
        ),
    ),
    "KbList": ObjectSpec(
        fields={
            "items": _S.array_of("KbSummary"),
            "next_cursor": _S.string(nullable=True),
        },
        required=("items",),
    ),
    "CreateKbRequest": ObjectSpec(
        fields={
            "name": _S.string(),
            "description": _S.string(nullable=True),
            "index_type": _S.string(enum=_INDEX_TYPES),
        },
        required=("name",),
    ),
    "UpdateKbRequest": ObjectSpec(
        fields={
            "name": _S.string(),
            "description": _S.string(nullable=True),
            "expected_version": _S.integer(nullable=True, minimum=1),
        },
    ),
    "KbDeletion": ObjectSpec(
        fields={
            "kb_id": _S.string(),
            "state": _S.string(enum=_KB_STATES, schema="KbState"),
        },
        required=("kb_id", "state"),
    ),
    "EmbeddingInfo": ObjectSpec(
        fields={
            "provider": _S.string(enum=("local", "api")),
            "model": _S.string(),
            "revision": _S.string(nullable=True),
        },
        required=("provider", "model"),
    ),
    "VectorLeg": ObjectSpec(
        fields={
            "backend": _S.string(enum=("qdrant", "faiss")),
            "endpoint": _S.string(nullable=True, format="uri"),
            "collection": _S.string(),
            "dimension": _S.integer(minimum=1),
            "distance": _S.string(enum=("cosine", "dot", "euclid", "manhattan")),
            "point_count": _S.integer(minimum=0),
        },
        required=("backend", "collection", "dimension", "distance", "point_count"),
    ),
    "GraphEndpoint": ObjectSpec(
        fields={
            "host": _S.string(),
            "port": _S.integer(minimum=1, maximum=65535),
            "tls": _S.boolean(),
            "username": _S.string(nullable=True),
        },
        required=("host", "port", "tls"),
    ),
    "GraphLeg": ObjectSpec(
        fields={
            "enabled": _S.boolean(),
            "backend": _S.string(nullable=True, enum=("falkordb",)),
            # The spec spells this `oneOf: [GraphEndpoint, null]`, i.e. a field
            # that is itself nullable -- not omitted when the graph is off.
            "endpoint": _S.ref("GraphEndpoint", nullable=True),
            "graph_name": _S.string(nullable=True),
            "node_label": _S.string(nullable=True),
            "schema_version": _S.string(nullable=True),
            "node_count": _S.integer(minimum=0),
        },
        required=("enabled", "backend", "node_count"),
    ),
    "OntologyRef": ObjectSpec(
        fields={
            "enabled": _S.boolean(),
            "current_version_id": _S.string(nullable=True),
            "version_label": _S.string(nullable=True),
            "definition_url": _S.string(nullable=True),
            "formats": _S.array_scalar(_STRING, enum=_ONTOLOGY_FORMATS),
            "class_count": _S.integer(minimum=0),
            "property_count": _S.integer(minimum=0),
            "updated_at": _S.string(nullable=True, format="date-time"),
        },
        required=(
            "enabled",
            "current_version_id",
            "definition_url",
            "formats",
            "class_count",
            "property_count",
        ),
    ),
    "RerankCapability": ObjectSpec(
        fields={
            "enabled": _S.boolean(),
            "backend": _S.string(nullable=True, enum=("onnx", "torch", "api")),
            "model": _S.string(nullable=True),
        },
        required=("enabled",),
    ),
    "RetrievalCapabilities": ObjectSpec(
        fields={
            "modes": _S.array_scalar(_STRING, enum=_RETRIEVAL_MODES),
            "default_mode": _S.string(enum=_RETRIEVAL_MODES),
            "default_top_k": _S.integer(minimum=1),
            "max_top_k": _S.integer(minimum=1),
            "max_query_length": _S.integer(minimum=1),
            "rerank": _S.ref("RerankCapability"),
            # Only what descriptor.SUPPORTED_FILTERS actually reports. The
            # request schema defines `metadata` too, but no implementation
            # honours it, so advertising it here would tell callers to send a
            # filter that is then refused.
            "supported_filters": _S.array_scalar(_STRING, enum=("file_ids",)),
        },
        required=(
            "modes",
            "default_mode",
            "default_top_k",
            "max_top_k",
            "max_query_length",
            "rerank",
            "supported_filters",
        ),
    ),
    "AccessInfo": ObjectSpec(
        fields={
            "direct_access_allowed": _S.boolean(),
            "credential": _S.string(nullable=True, enum=("api_key", "mtls", "none")),
            "granted_legs": _S.array_scalar(
                _STRING, enum=("vector", "graph", "ontology")
            ),
            "notes": _S.string(nullable=True),
        },
        required=("direct_access_allowed", "granted_legs"),
    ),
    "KbDescriptor": ObjectSpec(
        fields={
            "schema_version": _S.string(),
            "kb_id": _S.string(),
            "name": _S.string(),
            "description": _S.string(nullable=True),
            "created_at": _S.string(format="date-time"),
            "updated_at": _S.string(format="date-time"),
            "version": _S.integer(minimum=1),
            "etag": _S.string(),
            "state": _S.string(enum=_KB_STATES, schema="KbState"),
            "state_reason": _S.string(nullable=True),
            "index_type": _S.string(enum=_INDEX_TYPES),
            "doc_count": _S.integer(minimum=0),
            "embedding": _S.ref("EmbeddingInfo"),
            # ``oneOf: [VectorLeg, null]``: the field is always present, and is
            # null when the configured backend holds no leg to measure.
            "vectors": _S.ref("VectorLeg", nullable=True),
            "graph": _S.ref("GraphLeg"),
            "ontology": _S.ref("OntologyRef"),
            "retrieval": _S.ref("RetrievalCapabilities"),
            "access": _S.ref("AccessInfo"),
        },
        required=(
            "schema_version",
            "kb_id",
            "name",
            "created_at",
            "updated_at",
            "version",
            "etag",
            "state",
            "index_type",
            "doc_count",
            "embedding",
            "vectors",
            "graph",
            "ontology",
            "retrieval",
            "access",
        ),
    ),
    # --- files ------------------------------------------------------------
    "FileObject": ObjectSpec(
        fields={
            "file_id": _S.string(),
            "file_name": _S.string(),
            "content_type": _S.string(nullable=True),
            "size_bytes": _S.integer(minimum=0),
            "status": _S.string(enum=_FILE_STATUSES, schema="FileStatus"),
            "status_reason": _S.string(nullable=True),
            "chunk_count": _S.integer(minimum=0),
            "created_at": _S.string(format="date-time"),
            "updated_at": _S.string(format="date-time"),
            "indexed_at": _S.string(nullable=True, format="date-time"),
        },
        required=(
            "file_id",
            "file_name",
            "size_bytes",
            "status",
            "chunk_count",
            "created_at",
            "updated_at",
        ),
    ),
    "FileList": ObjectSpec(
        fields={
            "kb_id": _S.string(),
            "items": _S.array_of("FileObject"),
            "next_cursor": _S.string(nullable=True),
        },
        required=("kb_id", "items"),
    ),
    "FileUpload": ObjectSpec(
        fields={
            "file": _S.string(format="binary"),
        },
        required=("file",),
    ),
    # --- retrieval requests ----------------------------------------------
    "SearchFilters": ObjectSpec(
        fields={
            "file_ids": _S.array_scalar(_STRING),
            "metadata": _S.map_of("string"),
        },
    ),
    "SearchInclude": ObjectSpec(
        fields={
            "text": _S.boolean(),
            "metadata": _S.boolean(),
            "vectors": _S.boolean(),
        },
    ),
    "SearchRequest": ObjectSpec(
        fields={
            "query": _S.string(),
            "top_k": _S.integer(minimum=1, maximum=200),
            "mode": _S.string(enum=_RETRIEVAL_MODES),
            "filters": _S.ref("SearchFilters"),
            "include": _S.ref("SearchInclude"),
            "min_score": _S.number(nullable=True, minimum=0, maximum=1),
            "expected_version": _S.integer(nullable=True),
        },
        required=("query",),
    ),
    "AnswerOptions": ObjectSpec(
        fields={
            "language": _S.string(),
            "style": _S.string(enum=("concise", "detailed")),
        },
    ),
    "ChatRequest": ObjectSpec(
        fields={
            "query": _S.string(),
            "top_k": _S.integer(minimum=1, maximum=200),
            "mode": _S.string(enum=_RETRIEVAL_MODES),
            "filters": _S.ref("SearchFilters"),
            "answer": _S.ref("AnswerOptions"),
            "include_context": _S.boolean(),
            "expected_version": _S.integer(nullable=True),
        },
        required=("query",),
    ),
    # --- retrieval responses ---------------------------------------------
    "RetrievedChunk": ObjectSpec(
        fields={
            "chunk_id": _S.string(),
            "rank": _S.integer(minimum=1),
            "score": _S.number(),
            "file_id": _S.string(),
            "file_name": _S.string(),
            "page_label": _S.string(),
            "text": _S.string(),
            "metadata": _S.map_of("any", nullable=True),
            "vector": _S.array_scalar(_NUMBER, nullable=True),
        },
        required=(
            "chunk_id",
            "rank",
            "score",
            "file_id",
            "file_name",
            "text",
        ),
    ),
    "SearchResponse": ObjectSpec(
        fields={
            "kb_id": _S.string(),
            "kb_version": _S.integer(minimum=1),
            "query": _S.string(),
            "mode": _S.string(enum=_RETRIEVAL_MODES),
            "reranked_by": _S.string(nullable=True),
            "results": _S.array_of("RetrievedChunk"),
            "degraded": _S.boolean(),
            "took_ms": _S.integer(minimum=0),
        },
        required=("kb_id", "kb_version", "query", "mode", "results", "took_ms"),
    ),
    "Citation": ObjectSpec(
        fields={
            "index": _S.integer(minimum=1),
            "chunk_id": _S.string(),
            "file_id": _S.string(),
            "file_name": _S.string(),
            "page_label": _S.string(),
            "score": _S.number(nullable=True),
            "quote": _S.string(nullable=True),
            "text": _S.string(nullable=True),
        },
        required=("index", "chunk_id", "file_id", "file_name"),
    ),
    "ChatResponse": ObjectSpec(
        fields={
            "kb_id": _S.string(),
            "kb_version": _S.integer(minimum=1),
            "query": _S.string(),
            "answer": _S.string(),
            "citations": _S.array_of("Citation"),
            "grounded": _S.boolean(),
            "model": _S.string(nullable=True),
            "degraded": _S.boolean(),
            "took_ms": _S.integer(minimum=0),
        },
        required=(
            "kb_id",
            "kb_version",
            "query",
            "answer",
            "citations",
            "grounded",
            "took_ms",
        ),
    ),
    # --- ontology ---------------------------------------------------------
    "OntologyVersionSummary": ObjectSpec(
        fields={
            "version_id": _S.string(),
            "version_label": _S.string(nullable=True),
            "created_at": _S.string(format="date-time"),
            "is_current": _S.boolean(),
            "class_count": _S.integer(minimum=0),
            "property_count": _S.integer(minimum=0),
            "source": _S.string(enum=("generated", "edited", "imported")),
        },
        required=(
            "version_id",
            "created_at",
            "is_current",
            "class_count",
            "property_count",
            "source",
        ),
    ),
    "OntologyVersionList": ObjectSpec(
        fields={
            "kb_id": _S.string(),
            "items": _S.array_of("OntologyVersionSummary"),
            "next_cursor": _S.string(nullable=True),
        },
        required=("kb_id", "items"),
    ),
    "OntologyClassDefinition": ObjectSpec(
        fields={
            "name": _S.string(),
            "label": _S.string(),
            "comment": _S.string(),
        },
        required=("name",),
        additional=True,
    ),
    "OntologyPropertyDefinition": ObjectSpec(
        fields={
            "name": _S.string(),
            "label": _S.string(),
            "domain": _S.array_scalar(_STRING),
            "range": _S.array_scalar(_STRING),
            "comment": _S.string(),
        },
        required=("name",),
        additional=True,
    ),
    "OntologyDocument": ObjectSpec(
        fields={
            "name": _S.string(),
            "base_uri": _S.string(nullable=True),
            "version": _S.string(nullable=True),
            "classes": _S.array_of("OntologyClassDefinition"),
            "properties": _S.array_of("OntologyPropertyDefinition"),
            "competency_questions": _S.array_scalar(_STRING),
        },
        required=("name", "base_uri", "classes", "properties"),
        additional=True,
    ),
}


@dataclass(frozen=True)
class FieldProblem:
    """One validation failure, addressed by JSON path."""

    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.message}"


def _type_matches(kind: str, value: Any) -> bool:
    if kind == _STRING:
        return isinstance(value, str)
    if kind == _INTEGER:
        # bool is an int in Python; the contract's integer is not a boolean.
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == _NUMBER:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == _BOOLEAN:
        return isinstance(value, bool)
    if kind == _ARRAY:
        return isinstance(value, list)
    if kind == _OBJECT:
        return isinstance(value, dict)
    return True


def _check_datetime(value: str) -> bool:
    from datetime import datetime

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _validate_field(spec: FieldSpec, value: Any, path: str) -> list[FieldProblem]:
    if value is None:
        if spec.nullable:
            return []
        return [FieldProblem(path, "must not be null")]

    if not _type_matches(spec.kind, value):
        return [FieldProblem(path, f"must be {spec.kind}, got {type(value).__name__}")]

    problems: list[FieldProblem] = []
    if spec.enum and value not in spec.enum:
        problems.append(
            FieldProblem(path, f"must be one of {list(spec.enum)}, got {value!r}")
        )
    if spec.minimum is not None and value < spec.minimum:
        problems.append(FieldProblem(path, f"must be >= {spec.minimum}, got {value}"))
    if spec.maximum is not None and value > spec.maximum:
        problems.append(FieldProblem(path, f"must be <= {spec.maximum}, got {value}"))
    if spec.kind == _STRING and spec.format == "date-time" and value:
        if not _check_datetime(value):
            problems.append(
                FieldProblem(path, f"must be a date-time with offset, got {value!r}")
            )

    if spec.kind == _OBJECT and spec.schema:
        problems.extend(validate_payload(spec.schema, value, path))
    elif spec.kind == _OBJECT and spec.map_of:
        map_kind = spec.map_of
        if map_kind.startswith("enum:"):
            allowed = tuple(map_kind[len("enum:") :].split(","))
            for key, item in value.items():
                if item not in allowed:
                    problems.append(
                        FieldProblem(
                            f"{path}.{key}",
                            f"must be one of {list(allowed)}, got {item!r}",
                        )
                    )
        elif map_kind != "any":
            for key, item in value.items():
                if not _type_matches(map_kind, item):
                    problems.append(
                        FieldProblem(
                            f"{path}.{key}",
                            f"must be {map_kind}, got {type(item).__name__}",
                        )
                    )
    elif spec.kind == _ARRAY and spec.items is not None:
        for position, item in enumerate(value):
            problems.extend(_validate_field(spec.items, item, f"{path}[{position}]"))
    return problems


def validate_payload(
    schema_name: str, payload: Any, path: str = ""
) -> list[FieldProblem]:
    """Validate ``payload`` against one named schema; returns all problems."""
    spec = SCHEMAS.get(schema_name)
    if spec is None:
        raise KeyError(f"unknown schema {schema_name!r}")
    root = path or schema_name
    if spec.scalar is not None:
        # A scalar schema (the spec's ``KbState``): validate the value itself.
        return _validate_field(spec.scalar, payload, root)
    if not isinstance(payload, dict):
        return [FieldProblem(root, "must be an object")]

    problems: list[FieldProblem] = []
    for name in spec.required:
        if name not in payload:
            problems.append(FieldProblem(f"{root}.{name}", "is required"))
    if not spec.additional:
        for name in payload:
            if name not in spec.fields:
                problems.append(
                    FieldProblem(f"{root}.{name}", "is not a field of this schema")
                )
    for name, field_spec in spec.fields.items():
        if name in payload:
            problems.extend(
                _validate_field(field_spec, payload[name], f"{root}.{name}")
            )
    return problems


def describe_schema(schema_name: str) -> dict[str, Any]:
    """Flatten one schema for the spec-parity script.

    Returns ``{"required": [...], "fields": {name: {kind, nullable, enum,
    minimum, maximum, ...}}}`` so ``scripts/check_grove_api_schema.py`` can
    compare it with the YAML without knowing this module's dataclasses. Every
    constraint the tables declare is reported: a bound that is silently dropped
    here would make the parity check pass on a field the service does not
    actually enforce.
    """
    spec = SCHEMAS[schema_name]

    def describe(field_spec: FieldSpec) -> dict[str, Any]:
        described: dict[str, Any] = {
            "kind": field_spec.kind,
            "nullable": field_spec.nullable,
        }
        if field_spec.enum:
            described["enum"] = list(field_spec.enum)
        if field_spec.schema:
            described["schema"] = field_spec.schema
        if field_spec.items is not None:
            described["items"] = describe(field_spec.items)
        if field_spec.map_of:
            described["map_of"] = field_spec.map_of
        if field_spec.format:
            described["format"] = field_spec.format
        if field_spec.minimum is not None:
            described["minimum"] = field_spec.minimum
        if field_spec.maximum is not None:
            described["maximum"] = field_spec.maximum
        return described

    if spec.scalar is not None:
        return {"required": [], "additional": False, "scalar": describe(spec.scalar)}

    return {
        "required": list(spec.required),
        "additional": spec.additional,
        "fields": {name: describe(value) for name, value in spec.fields.items()},
    }


def schema_field_map() -> dict[str, dict[str, Any]]:
    """Every schema in the table, described for the parity check."""
    return {name: describe_schema(name) for name in SCHEMAS}
