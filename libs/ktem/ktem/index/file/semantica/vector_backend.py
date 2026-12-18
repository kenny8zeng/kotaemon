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

import contextlib
import os
from typing import Any

__all__ = [
    "VECTOR_BACKENDS",
    "VECTOR_BACKEND_ENV_VAR",
    "build_vector_store",
    "collection_name_for",
    "qdrant_store_config",
    "supported_vector_backends",
    "vector_backend_name",
]

#: The deployment variable that selects the backend.
VECTOR_BACKEND_ENV_VAR = "GROVE_VECTOR_BACKEND"

#: Connection settings of the qdrant backend (docs/VECTOR_BACKEND.md §2).
QDRANT_URL_ENV_VAR = "KH_SEMANTICA_QDRANT_URL"
QDRANT_API_KEY_ENV_VAR = "KH_SEMANTICA_QDRANT_API_KEY"

#: Backends whose construction is wired here. The whitelist stays semantica's;
#: the others fail with "whitelisted but not wired" instead of falling back to
#: faiss, which would silently store vectors where the operator did not ask.
WIRED_BACKENDS: tuple[str, ...] = ("faiss", "qdrant")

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


def _setting(name: str) -> str:
    """Environment first, then the app settings (``.env`` via flowsettings)."""
    raw = os.environ.get(name)
    if raw is not None and raw.strip():
        return raw.strip()
    try:
        from theflow.settings import settings as flowsettings
    except Exception:  # noqa: BLE001 - theflow is unavailable outside the app
        return ""
    value = getattr(flowsettings, name, None)
    if value is None:
        return ""
    return str(value).strip()


def _configured_value() -> str:
    """Environment first, then the app settings (``.env`` via flowsettings)."""
    return _setting(VECTOR_BACKEND_ENV_VAR)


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


def qdrant_store_config(collection_name: str, dimension: int) -> dict[str, Any]:
    """semantica qdrant config from the deployment environment, never guessed.

    Raises :class:`ValueError` naming ``KH_SEMANTICA_QDRANT_URL`` when the
    address is unset (§2: the connection comes from deployment configuration).
    """
    url = _setting(QDRANT_URL_ENV_VAR)
    if not url:
        raise ValueError(
            f"{QDRANT_URL_ENV_VAR} is empty: set this deployment's Qdrant URL "
            f"to use {VECTOR_BACKEND_ENV_VAR}=qdrant"
        )
    config: dict[str, Any] = {
        "url": url,
        "collection_name": collection_name,
        "dimension": dimension,
    }
    api_key = _setting(QDRANT_API_KEY_ENV_VAR)
    if api_key:
        config["api_key"] = api_key
    return config


def _attach_existing_collection(vector_store: Any, collection_name: str) -> None:
    """Point semantica's backend store at a collection that already exists.

    semantica's QdrantStore attaches its collection only on the first write or
    search, so ``delete_vectors`` on a store built in a fresh process fails with
    "Collection not initialized" even though the collection is there. Attaching
    through semantica's own ``get_collection`` keeps deletes on the adapter (no
    backend client in Grove). A missing collection is fine: the first write
    creates it.
    """
    backend_store = getattr(vector_store, "_backend_store", None)
    get_collection = getattr(backend_store, "get_collection", None)
    if not callable(get_collection):
        return
    with contextlib.suppress(Exception):
        # missing/unreachable collection: the first write or search reports it
        get_collection(collection_name)


def build_vector_store(
    *, collection_name: str, dimension: int, embedder: Any
) -> Any:
    """Construct the deployment's semantica VectorStore for one collection.

    The one place that turns ``GROVE_VECTOR_BACKEND`` into a store, shared by
    the Semantica index type and the standard-collection adapter, so no call
    site can pin a backend (§1). ``collection_name`` is the per-kb collection
    (``collection_name_for(kb)``), ``dimension`` the embedding model's real
    output dimension, and ``embedder`` the already-built embedding generator.

    ``VectorStore.__init__`` unconditionally builds its own
    ``EmbeddingGenerator()`` (FastEmbed's bge-small-en-v1.5, ~39s of download
    retries offline) and only then overwrites ``self.embedder``; substituting
    the generator for the constructor call is the only seam semantica exposes
    to skip that cost.
    """
    backend = vector_backend_name()
    if backend not in WIRED_BACKENDS:
        raise NotImplementedError(
            f"{VECTOR_BACKEND_ENV_VAR}={backend!r} is whitelisted but not wired "
            f"in this version; wired backends are: {', '.join(WIRED_BACKENDS)}"
        )

    from .syspath import ensure_semantica_importable

    if not ensure_semantica_importable():
        raise ImportError(
            "Semantica sidecar venv not found. Create it with: "
            "uv venv --python <same-python> .semantica-venv && uv pip install "
            "--python .semantica-venv/bin/python 'semantica==0.7.0' faiss-cpu"
        )
    # Lazy: keeps this module importable outside the sidecar venv.
    import importlib

    # The sidecar lives on sys.path only after ensure_semantica_importable(), so
    # the module is loaded dynamically and a static analyser cannot see it.
    vsv: Any = importlib.import_module("semantica.vector_store.vector_store")

    if backend == "faiss":
        config: dict[str, Any] = {"dimension": dimension}
    else:
        config = qdrant_store_config(collection_name, dimension)

    original = vsv.EmbeddingGenerator
    vsv.EmbeddingGenerator = lambda *args, **kwargs: embedder
    try:
        vector_store = vsv.VectorStore(backend=backend, config=config)
    finally:
        vsv.EmbeddingGenerator = original

    if backend == "qdrant":
        _attach_existing_collection(vector_store, collection_name)
    return vector_store
