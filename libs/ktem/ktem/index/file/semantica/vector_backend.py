"""Deployment-wide vector backend selection (``GROVE_VECTOR_BACKEND``).

One Grove deployment uses exactly one vector backend, for all knowledge bases
and all index types (docs/VECTOR_BACKEND.md §1). The value is deployment
configuration, never an index-level default: ``vector_backend_name`` fails fast
when the variable is empty or unknown rather than let the process fall back to a
built-in backend the operator did not ask for (§2).

The whitelist is semantica's ``VectorStore.SUPPORTED_BACKENDS``, written out
here so importing this module does not pull in the semantica sidecar venv.
``ktem_tests/test_grove_api.py`` asserts the two never diverge.
"""

from __future__ import annotations

import os

__all__ = [
    "VECTOR_BACKENDS",
    "VECTOR_BACKEND_ENV_VAR",
    "collection_name_for",
    "supported_vector_backends",
    "vector_backend_name",
]

#: The deployment variable that selects the backend.
VECTOR_BACKEND_ENV_VAR = "GROVE_VECTOR_BACKEND"

#: Whitelist, sorted: semantica ``VectorStore.SUPPORTED_BACKENDS``.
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


def supported_vector_backends() -> tuple[str, ...]:
    """The backend names ``GROVE_VECTOR_BACKEND`` accepts, sorted."""
    return VECTOR_BACKENDS


def _configured_value() -> str:
    """Environment first, then the app settings (``.env`` via flowsettings)."""
    raw = os.environ.get(VECTOR_BACKEND_ENV_VAR)
    if raw is not None and raw.strip():
        return raw.strip()
    try:
        from theflow.settings import settings as flowsettings
    except Exception:  # noqa: BLE001 - theflow is unavailable outside the app
        return ""
    value = getattr(flowsettings, VECTOR_BACKEND_ENV_VAR, None)
    if value is None:
        return ""
    return str(value).strip()


def vector_backend_name() -> str:
    """The one vector backend this deployment uses.

    Raises :class:`ValueError` when ``GROVE_VECTOR_BACKEND`` is unset/empty (the
    message names the variable) or not in the whitelist (the message lists it).
    """
    value = _configured_value()
    supported = ", ".join(VECTOR_BACKENDS)
    if not value:
        raise ValueError(
            f"{VECTOR_BACKEND_ENV_VAR} is empty: set this deployment's vector "
            f"backend to one of {supported}"
        )
    if value not in VECTOR_BACKENDS:
        raise ValueError(
            f"{VECTOR_BACKEND_ENV_VAR}={value!r} is not a supported vector "
            f"backend; supported backends are: {supported}"
        )
    return value


def collection_name_for(kb_id: str | int) -> str:
    """Vector collection / namespace of one knowledge base."""
    return f"kh_index_{kb_id}"
