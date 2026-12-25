"""Deployment configuration of the Grove knowledge-base API.

Every value is read from the environment (``grove.example.env`` documents the
full set). No credential is ever read from a file in this repository: the bearer
token and the storage passwords are deployment configuration, and
:meth:`GroveApiSettings.validate_for_serve` refuses to start the service without
them rather than serving unauthenticated.

The environment is authoritative and ``.env`` (through ``flowsettings``) is the
fallback, which is the same precedence the rest of the app uses.

``GroveApiSettings`` is frozen: a route cannot change deployment settings at
runtime, and a test can build one object and know exactly what the app runs with.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from typing import Optional

from ..file_store import FILE_STORE_MODES

__all__ = [
    "LOCAL_EMBEDDING_DIM",
    "LOCAL_EMBEDDING_MODEL",
    "MIN_API_KEY_LENGTH",
    "DEFAULT_MAX_UPLOAD_BYTES",
    "DEFAULT_KB_WORKER_POLL_SECONDS",
    "VECTOR_BACKENDS",
    "WIRED_BACKENDS",
    "GroveApiSettings",
    "GroveConfigError",
]


class GroveConfigError(RuntimeError):
    """Deployment configuration is unusable; the service must not start."""


#: Defaults of the local embedding leg. ``pipelines.py`` owns the real values
#: (``SEMANTICA_EMBEDDING_MODEL`` / ``SEMANTICA_EMBEDDING_DIM``); they are
#: repeated here so this module stays importable without the semantica import
#: chain, and ``ktem_tests/test_grove_api.py`` asserts the two never diverge.
LOCAL_EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
LOCAL_EMBEDDING_DIM = 512

#: Shortest accepted bearer token. A shorter one is trivially guessable, and a
#: service that looks authenticated is worse than one that refuses to start.
MIN_API_KEY_LENGTH = 16

#: Largest document upload accepted (``GROVE_MAX_UPLOAD_BYTES``): 50 MiB.
#: Enforced before anything is written to disk, with ``413 payload_too_large``.
DEFAULT_MAX_UPLOAD_BYTES = 50 * 1024 * 1024

#: Default poll interval of the KB lifecycle worker, in seconds. The worker
#: wakes immediately on a new create/delete, so this only bounds recovery and
#: retry latency.
DEFAULT_KB_WORKER_POLL_SECONDS = 2

#: Deployment-wide vector backend whitelist (``GROVE_VECTOR_BACKEND``), sorted.
#: Same list as semantica's ``VectorStore.SUPPORTED_BACKENDS``; repeated here for
#: the same reason as the embedding defaults above -- this module stays
#: importable without the semantica import chain -- and
#: ``ktem_tests/test_grove_api.py`` asserts the two never diverge. The running
#: code resolves the backend through
#: ``ktem.index.file.semantica.vector_backend.vector_backend_name``.
VECTOR_BACKENDS: tuple[str, ...] = (
    "faiss",
    "inmemory",
    "milvus",
    "pgvector",
    "pinecone",
    "qdrant",
    "sqlite",
    "weaviate",
)

#: Backends this version actually constructs. A whitelisted backend outside this
#: set is refused at startup instead of serving a deployment whose vector leg
#: can never be built. Mirrors
#: ``ktem.index.file.semantica.vector_backend.WIRED_BACKENDS``.
WIRED_BACKENDS: tuple[str, ...] = ("faiss", "qdrant")

#: Fallback base URI for ontologies that carry no ``base_uri`` of their own.
DEFAULT_ONTOLOGY_BASE_URI = "https://grove.example.org/ontology/"

#: Values an old deployment may still carry from the placeholder era; they are
#: treated as unset so ``/health`` never reports a made-up version.
_VERSION_PLACEHOLDERS = frozenset({"1.0.0", "unknown", "none"})


def _git_output(args: list[str]) -> str:
    """Run one git query in the current directory; "" when git is unavailable."""
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _detect_commit() -> str:
    """Short commit of the current checkout, or "" outside a git work tree."""
    return _git_output(["rev-parse", "--short", "HEAD"])[:7]


def _detect_version() -> str:
    """Best-effort build version when ``GROVE_VERSION`` is not provided.

    Inside the image this is never reached for a released build: the Dockerfile
    bakes ``GROVE_VERSION`` in. Locally it prefers ``git describe`` (the tag,
    plus distance/commit when dirty or ahead), then the installed package
    metadata, then the honest fallback ``dev``.
    """
    described = _git_output(["describe", "--tags", "--always", "--dirty"])
    if described:
        return described
    try:
        from importlib.metadata import version as package_version

        found = package_version("kotaemon")
    except Exception:  # noqa: BLE001 - metadata may be absent in a bare image
        return "dev"
    return found or "dev"


def _resolve_commit() -> str:
    """``GROVE_COMMIT`` if set, else the checkout's short HEAD, else ""."""
    raw = _env("GROVE_COMMIT", "")
    if raw and raw.lower() not in _VERSION_PLACEHOLDERS:
        return raw[:7]
    return _detect_commit()


def _resolve_version() -> str:
    """``GROVE_VERSION`` if set, else a detected version (with commit)."""
    raw = _env("GROVE_VERSION", "")
    if raw and raw.lower() not in _VERSION_PLACEHOLDERS:
        return raw
    detected = _detect_version()
    commit = _resolve_commit()
    if commit and commit not in detected:
        return f"{detected}+{commit}"
    return detected


def _env(name: str, default: str = "") -> str:
    """Environment first, then the app settings (``.env`` via flowsettings)."""
    raw = os.environ.get(name)
    if raw is not None and raw.strip():
        return raw.strip()
    try:
        from theflow.settings import settings as flowsettings
    except Exception:  # noqa: BLE001 - theflow is unavailable outside the app
        return default
    value = getattr(flowsettings, name, None)
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    return str(value).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name, "").lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


def _env_optional_int(name: str) -> Optional[int]:
    raw = _env(name, "")
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _env_int(name: str, default: int) -> int:
    value = _env_optional_int(name)
    return default if value is None else value


@dataclass(frozen=True)
class GroveApiSettings:
    """Everything the service needs to know about its deployment."""

    # --- authentication ---------------------------------------------------
    #: Bearer token this deployment accepts. Never logged, never in a response.
    api_key: str = ""
    #: Knowledge bases this token may see; empty means the whole deployment.
    kb_scope: tuple[str, ...] = ()

    # --- vector backend ---------------------------------------------------
    #: Deployment-wide vector backend (``GROVE_VECTOR_BACKEND``): one value for
    #: every kb and every index type. Required -- see :meth:`problems`.
    vector_backend: str = ""

    # --- storage legs -----------------------------------------------------
    qdrant_url: str = ""
    qdrant_api_key: str = ""
    graph_host: str = ""
    graph_port: int = 6379
    graph_password: str = ""

    # --- document-original storage (GROVE_FILE_STORE) ---------------------
    #: ``local`` (default, backwards compatible) or ``s3``. See
    #: ``ktem.file_store``; the console path validates the same variables.
    file_store: str = "local"
    s3_endpoint: str = ""
    s3_bucket: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_region: str = "us-east-1"
    s3_prefix: str = "grove/"
    s3_path_style: bool = True
    file_tmp_dir: str = ""

    # --- embedding leg ----------------------------------------------------
    embedding_provider: str = "local"
    embedding_model: str = LOCAL_EMBEDDING_MODEL
    #: Output dimension of ``embedding_model``. Only needed when the leg holds no
    #: vectors yet and the model is remote (its dimension is not in its name).
    embedding_dimension: Optional[int] = None
    embedding_api_base: str = ""
    embedding_api_key: str = ""
    embedding_revision: Optional[str] = None

    # --- rerank leg -------------------------------------------------------
    reranker_backend: str = "onnx"
    rerank_api_base: str = ""
    rerank_api_key: str = ""
    rerank_model: str = ""

    # --- answer synthesis (POST /kbs/{kb_id}/chat) ------------------------
    chat_api_base: str = ""
    chat_api_key: str = ""
    chat_model: str = ""

    # --- access / presentation -------------------------------------------
    allow_direct_access: bool = True
    ontology_base_uri: str = DEFAULT_ONTOLOGY_BASE_URI
    #: Checks that may be down without making the deployment unhealthy. Both
    #: defaults are soft dependencies: retrieval still works without them.
    health_optional: frozenset[str] = frozenset({"reranker", "chat"})

    # --- the service itself ----------------------------------------------
    #: Build/version identity reported by ``GET /health`` (``GROVE_VERSION``,
    #: baked into the image at build time). Never a hard-coded placeholder.
    service_version: str = field(default_factory=_resolve_version)
    #: Short commit of the build (``GROVE_COMMIT``), empty when unknown.
    service_commit: str = field(default_factory=_resolve_commit)
    api_host: str = "127.0.0.1"
    api_port: int = 8081
    #: Validate every response against the spec's field tables; mismatches are
    #: logged (never turned into a 5xx), so drift is visible in the log.
    validate_responses: bool = True
    #: Largest document upload accepted, in bytes (``GROVE_MAX_UPLOAD_BYTES``).
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
    #: Run the in-process KB lifecycle worker (``GROVE_KB_WORKER``). Disable for
    #: tests or a deployment that runs the worker elsewhere; DB rows remain the
    #: queue either way.
    kb_worker_enabled: bool = True
    #: Worker poll interval in seconds (``GROVE_KB_WORKER_POLL_SECONDS``).
    kb_worker_poll_seconds: int = DEFAULT_KB_WORKER_POLL_SECONDS

    @classmethod
    def from_env(cls) -> "GroveApiSettings":
        """Build the settings from the process environment."""
        provider = (_env("KH_GROVE_EMBEDDING_PROVIDER", "local") or "local").lower()
        model = _env("KH_GROVE_EMBEDDING_MODEL", "")
        if not model:
            model = LOCAL_EMBEDDING_MODEL if provider == "local" else ""
        dimension = _env_optional_int("GROVE_EMBEDDING_DIMENSION")
        if dimension is None and provider == "local":
            dimension = LOCAL_EMBEDDING_DIM
        scope = tuple(
            item.strip() for item in _env("GROVE_KB_IDS", "").split(",") if item.strip()
        )
        optional = frozenset(
            item.strip().lower()
            for item in _env("GROVE_HEALTH_OPTIONAL", "reranker,chat").split(",")
            if item.strip()
        )
        return cls(
            api_key=_env("GROVE_API_KEY", ""),
            kb_scope=scope,
            vector_backend=_env("GROVE_VECTOR_BACKEND", ""),
            qdrant_url=_env("KH_SEMANTICA_QDRANT_URL", ""),
            qdrant_api_key=_env("KH_SEMANTICA_QDRANT_API_KEY", ""),
            graph_host=_env("KH_SEMANTICA_GRAPH_HOST", ""),
            graph_port=_env_int("KH_SEMANTICA_GRAPH_PORT", 6379),
            graph_password=_env("KH_SEMANTICA_GRAPH_PASSWORD", ""),
            file_store=(_env("GROVE_FILE_STORE", "local") or "local").lower(),
            s3_endpoint=_env("GROVE_S3_ENDPOINT", ""),
            s3_bucket=_env("GROVE_S3_BUCKET", ""),
            s3_access_key_id=_env("GROVE_S3_ACCESS_KEY_ID", ""),
            s3_secret_access_key=_env("GROVE_S3_SECRET_ACCESS_KEY", ""),
            s3_region=_env("GROVE_S3_REGION", "us-east-1") or "us-east-1",
            s3_prefix=_env("GROVE_S3_PREFIX", "grove/") or "grove/",
            s3_path_style=_env_bool("GROVE_S3_PATH_STYLE", True),
            file_tmp_dir=_env("GROVE_FILE_TMP_DIR", ""),
            embedding_provider=provider,
            embedding_model=model,
            embedding_dimension=dimension,
            embedding_api_base=_env("KH_GROVE_EMBEDDING_API_BASE", ""),
            embedding_api_key=_env("KH_GROVE_EMBEDDING_API_KEY", ""),
            embedding_revision=_env("KH_GROVE_EMBEDDING_REVISION", "") or None,
            reranker_backend=(_env("KH_SEMANTICA_RERANKER_BACKEND", "onnx") or "onnx"),
            rerank_api_base=_env("KH_GROVE_RERANK_API_BASE", ""),
            rerank_api_key=_env("KH_GROVE_RERANK_API_KEY", ""),
            rerank_model=_env("KH_GROVE_RERANK_MODEL", ""),
            chat_api_base=_env("GROVE_CHAT_API_BASE", ""),
            chat_api_key=_env("GROVE_CHAT_API_KEY", ""),
            chat_model=_env("GROVE_CHAT_MODEL", ""),
            allow_direct_access=_env_bool("GROVE_ALLOW_DIRECT_ACCESS", True),
            ontology_base_uri=_env(
                "GROVE_ONTOLOGY_BASE_URI", DEFAULT_ONTOLOGY_BASE_URI
            ),
            health_optional=optional,
            service_version=_resolve_version(),
            service_commit=_resolve_commit(),
            api_host=_env("GROVE_API_HOST", "127.0.0.1"),
            api_port=_env_int("GROVE_API_PORT", 8081),
            validate_responses=_env_bool("GROVE_VALIDATE_RESPONSES", True),
            max_upload_bytes=_env_int(
                "GROVE_MAX_UPLOAD_BYTES", DEFAULT_MAX_UPLOAD_BYTES
            ),
            kb_worker_enabled=_env_bool("GROVE_KB_WORKER", True),
            kb_worker_poll_seconds=_env_int(
                "GROVE_KB_WORKER_POLL_SECONDS", DEFAULT_KB_WORKER_POLL_SECONDS
            ),
        )

    # --- derived facts ----------------------------------------------------

    @property
    def span(self) -> str:
        """Token scope as a set of kb ids; empty means "everything"."""
        return ",".join(self.kb_scope)

    @property
    def chat_configured(self) -> bool:
        """Whether answer synthesis has an endpoint, a key and a model."""
        return bool(self.chat_api_base and self.chat_api_key and self.chat_model)

    @property
    def chat_missing_settings(self) -> list[str]:
        """The ``GROVE_CHAT_*`` variables that are still empty."""
        return [
            name
            for name, value in (
                ("GROVE_CHAT_API_BASE", self.chat_api_base),
                ("GROVE_CHAT_API_KEY", self.chat_api_key),
                ("GROVE_CHAT_MODEL", self.chat_model),
            )
            if not value
        ]

    @property
    def rerank_api_configured(self) -> bool:
        return bool(self.rerank_api_base and self.rerank_api_key and self.rerank_model)

    @property
    def storage_credential_kind(self) -> str:
        """``api_key`` when a storage leg is authenticated, else ``none``.

        Only the kind is ever reported: putting the value in a response would
        make the bearer token equivalent to full database access.
        """
        if self.qdrant_api_key or self.graph_password:
            return "api_key"
        return "none"

    def problems(self) -> list[str]:
        """Configuration problems that must stop the service from starting."""
        found: list[str] = []
        if not self.api_key:
            found.append("GROVE_API_KEY is empty: refusing to serve unauthenticated")
        elif len(self.api_key) < MIN_API_KEY_LENGTH:
            found.append(
                f"GROVE_API_KEY is too short ({len(self.api_key)} chars, "
                f"need >= {MIN_API_KEY_LENGTH})"
            )
        if not self.vector_backend:
            found.append(
                "GROVE_VECTOR_BACKEND is empty: set this deployment's vector "
                "backend to one of " + ", ".join(VECTOR_BACKENDS)
            )
        elif self.vector_backend not in VECTOR_BACKENDS:
            found.append(
                f"GROVE_VECTOR_BACKEND={self.vector_backend!r} is not a supported "
                "vector backend; supported backends are: "
                f"{', '.join(VECTOR_BACKENDS)}"
            )
        elif self.vector_backend not in WIRED_BACKENDS:
            found.append(
                f"GROVE_VECTOR_BACKEND={self.vector_backend!r} is whitelisted but "
                "not wired in this version; wired backends are: "
                f"{', '.join(WIRED_BACKENDS)}"
            )
        if not self.qdrant_url:
            found.append("KH_SEMANTICA_QDRANT_URL is empty")
        if not self.graph_host:
            found.append("KH_SEMANTICA_GRAPH_HOST is empty")
        if self.file_store not in FILE_STORE_MODES:
            found.append(
                f"GROVE_FILE_STORE={self.file_store!r} is not supported; "
                "supported values are: " + ", ".join(FILE_STORE_MODES)
            )
        elif self.file_store == "s3":
            for name, value in (
                ("GROVE_S3_ENDPOINT", self.s3_endpoint),
                ("GROVE_S3_BUCKET", self.s3_bucket),
                ("GROVE_S3_ACCESS_KEY_ID", self.s3_access_key_id),
                ("GROVE_S3_SECRET_ACCESS_KEY", self.s3_secret_access_key),
            ):
                if not value:
                    found.append(
                        f"{name} is empty but GROVE_FILE_STORE=s3 "
                        "(set it, or switch back to GROVE_FILE_STORE=local)"
                    )
        if self.embedding_provider not in {"local", "api"}:
            found.append(
                "KH_GROVE_EMBEDDING_PROVIDER must be 'local' or 'api', "
                f"got {self.embedding_provider!r}"
            )
        if self.embedding_provider == "api" and not self.embedding_model:
            found.append("KH_GROVE_EMBEDDING_MODEL is empty but the provider is 'api'")
        if self.max_upload_bytes <= 0:
            found.append(
                "GROVE_MAX_UPLOAD_BYTES must be a positive number of bytes, "
                f"got {self.max_upload_bytes}"
            )
        if self.kb_worker_poll_seconds <= 0:
            found.append(
                "GROVE_KB_WORKER_POLL_SECONDS must be positive, "
                f"got {self.kb_worker_poll_seconds}"
            )
        return found

    def validate_for_serve(self) -> None:
        """Raise :class:`GroveConfigError` when the deployment cannot serve."""
        problems = self.problems()
        if problems:
            raise GroveConfigError("Grove API cannot start: " + "; ".join(problems))
