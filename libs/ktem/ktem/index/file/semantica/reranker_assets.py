"""Local reranker assets: which weights exist, and which tier is active.

The reranker is a *soft* dependency: without it Grove still indexes and
retrieves, it just ranks the candidate pool by vector score instead of
cross-encoder relevance (see ``rerank_documents`` in ``pipelines.py``). Two
callers need that distinction, and both need it cheaply:

    - ``pipelines.py`` before it tries to load the model (a load costs ~10s and,
      when the weights are missing, a HF head request that times out);
    - ``scripts/grove_healthcheck.py``, which imports this module *by file path*
      because importing the ``ktem`` package costs ~100s while the image
      HEALTHCHECK runs every 30s.

That is why this module has no third-party imports and no relative imports.
Nothing here reads settings beyond ``HF_HUB_CACHE``: the backend name and the
API configuration are passed in by the caller, which reads them through
``flowsettings`` (and so honours ``.env`` as well as the environment).
"""

import os
from pathlib import Path
from typing import Optional

#: Local cross-encoder reranker and its exported ONNX artifact, produced by
#: ``scripts/export_semantica_reranker_onnx.py``.
SEMANTICA_RERANKER_MODEL = "BAAI/bge-reranker-base"
SEMANTICA_RERANKER_ONNX_FILENAME = "bge-reranker-base-fp32.onnx"

#: Backend assumed when KH_SEMANTICA_RERANKER_BACKEND is empty.
DEFAULT_RERANKER_BACKEND = "onnx"


def repo_root() -> Path:
    """Repository root (``/app`` in the image): this file is 6 levels below it."""
    return Path(__file__).resolve().parents[6]


def app_data_dir() -> Path:
    """The app data dir, i.e. ``flowsettings.KH_APP_DATA_DIR``.

    ``flowsettings`` fixes it to ``<repo root>/ktem_app_data`` with no override,
    so deriving it from this file's location matches the app exactly.
    """
    return repo_root() / "ktem_app_data"


def hf_cache_dirs() -> list[Path]:
    """Directories searched for the HF snapshot, cache root and its ``hub``.

    ``flowsettings`` sets ``HF_HOME``/``HF_HUB_CACHE`` to the app data dir; the
    image symlinks that to ``/app/.cache/huggingface``, so either mount point
    works. Same two spellings as the snapshot lookup in ``pipelines.py``.
    """
    override = os.environ.get("HF_HUB_CACHE")
    cache_dir = Path(override) if override else app_data_dir() / "huggingface"
    return [cache_dir, cache_dir / "hub"]


def hf_snapshot_dir(model_name: str) -> Optional[str]:
    """Local HF snapshot of ``model_name`` (the dir holding ``config.json``)."""
    model_dir_name = f"models--{model_name.replace('/', '--')}"
    for base in hf_cache_dirs():
        snapshots = base / model_dir_name / "snapshots"
        if not snapshots.is_dir():
            continue
        for snapshot in sorted(snapshots.iterdir()):
            if (snapshot / "config.json").exists():
                return str(snapshot)
    return None


def onnx_artifact_path() -> Path:
    """Exported ONNX reranker (never in git); may not exist."""
    return app_data_dir() / "semantica_reranker" / SEMANTICA_RERANKER_ONNX_FILENAME


def reranker_state(backend: str, api_configured: bool) -> tuple[str, str]:
    """Effective reranker tier and a one-line explanation, without loading it.

    Args:
        backend: configured backend, ``api`` / ``onnx`` / ``torch``
        api_configured: whether KH_GROVE_RERANK_API_BASE/_API_KEY/_MODEL are set

    Returns:
        ``(state, detail)`` with state ``api`` (remote /rerank), ``onnx``
        (exported artifact + tokenizer), ``torch`` (HF snapshot, slower) or
        ``degraded`` (no local weights and no API: retrieval ranks by vector
        score). Mirrors the paths ``_get_reranker`` actually takes.
    """
    backend = (backend or DEFAULT_RERANKER_BACKEND).lower()
    prefix = ""
    if backend == "api":
        if api_configured:
            return "api", "remote /rerank endpoint"
        # _get_api_reranker degrades to the local onnx path in this case.
        prefix = "KH_SEMANTICA_RERANKER_BACKEND=api but KH_GROVE_RERANK_* is unset; "
        backend = DEFAULT_RERANKER_BACKEND

    onnx_path = onnx_artifact_path()
    snapshot = hf_snapshot_dir(SEMANTICA_RERANKER_MODEL)
    if backend == "onnx" and onnx_path.is_file() and snapshot:
        return "onnx", f"{prefix}ONNX {onnx_path}, tokenizer {snapshot}"
    if snapshot:
        return "torch", f"{prefix}HF snapshot {snapshot} (torch CrossEncoder)"

    searched = ", ".join(str(path) for path in hf_cache_dirs())
    return "degraded", (
        f"{prefix}no {SEMANTICA_RERANKER_ONNX_FILENAME} in {onnx_path.parent} and "
        f"no {SEMANTICA_RERANKER_MODEL} snapshot in {searched}; retrieval ranks "
        "by vector score — mount a model cache or configure "
        "KH_GROVE_RERANK_API_BASE/_API_KEY/_MODEL to restore reranking"
    )
