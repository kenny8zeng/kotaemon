"""Preload and verify the local embedding model in the image's model cache.

Embedding is a hard dependency: the adapter refuses semantica's hash-vector
fallback (``verify_embedder`` in
``libs/ktem/ktem/index/file/semantica/pipelines.py``), so an image without the
model would fail indexing rather than build a garbage index. This script is what
makes a fresh Grove container work out of the box and offline.

``Dockerfile.grove`` runs it twice:

    ... python scripts/prefetch_grove_embedding_model.py            # download
    ENV HF_HUB_OFFLINE=1
    ... python scripts/prefetch_grove_embedding_model.py --verify   # offline load

The cache directory is the hub cache (``HF_HUB_CACHE``, else ``$HF_HOME/hub``;
``flowsettings.py`` points both into the app data dir, which the image symlinks
to ``/app/.cache/huggingface``). Mounting your own models over that path, or
passing ``-e HF_HOME=...``, overrides the baked cache.

Usage:
    HF_ENDPOINT=https://hf-mirror.com .venv/bin/python \\
        scripts/prefetch_grove_embedding_model.py
    HF_HUB_OFFLINE=1 .venv/bin/python \\
        scripts/prefetch_grove_embedding_model.py --verify
"""

import argparse
import os
import sys

from huggingface_hub import snapshot_download

#: Kept in sync with SEMANTICA_EMBEDDING_MODEL (pipelines.py). Not imported from
#: there on purpose: that module imports theflow settings and a ~100s import
#: chain, which a build step that only downloads files should not pay.
EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
#: bge-small-zh-v1.5 embedding width; the faiss store is built for this.
EMBEDDING_DIM = 512

#: Files sentence-transformers loads. ``pytorch_model.bin`` duplicates the
#: safetensors weights (~120MB) and is skipped.
ALLOW_PATTERNS = ["*.json", "*.txt", "*.safetensors", "*.model", "1_Pooling/*"]


def _cache_dir() -> str:
    """Hub cache directory to fill: ``HF_HUB_CACHE``, else ``$HF_HOME/hub``.

    This is exactly how huggingface_hub and transformers resolve their cache, so
    the files land where ``SentenceTransformer`` looks for them at run time
    (flowsettings sets ``HF_HUB_CACHE`` to the app data dir, which the image
    symlinks to ``/app/.cache/huggingface``). Downloading into ``HF_HOME`` itself
    would produce a sibling layout that the runtime never reads.
    """
    cache_dir = os.environ.get("HF_HUB_CACHE")
    if not cache_dir:
        hf_home = os.environ.get("HF_HOME")
        if not hf_home:
            raise SystemExit("HF_HOME is not set; refusing to guess a model cache")
        cache_dir = os.path.join(hf_home, "hub")
    return cache_dir


def prefetch() -> int:
    """Download the model into ``HF_HOME`` (network required).

    The endpoint is tried in order: whatever ``HF_ENDPOINT`` asks for first, then
    the public Hugging Face hub. The mirror is fast from mainland China and the
    public hub is fast from CI runners elsewhere, so a single fixed endpoint
    makes the build fail in one of the two places. ``HF_HUB_OFFLINE`` is cleared
    for the duration of the download because the Dockerfile sets it for the
    later verify step.
    """
    endpoint = os.environ.get("HF_ENDPOINT", "").rstrip("/")
    candidates = [e for e in (endpoint, "https://huggingface.co") if e]
    seen: list[str] = []
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.append(candidate)
        os.environ["HF_ENDPOINT"] = candidate
        os.environ.pop("HF_HUB_OFFLINE", None)
        try:
            path = snapshot_download(
                repo_id=EMBEDDING_MODEL,
                cache_dir=_cache_dir(),
                allow_patterns=ALLOW_PATTERNS,
            )
        except Exception as exc:  # noqa: BLE001 - report and try the next endpoint
            print(f"{candidate} failed: {type(exc).__name__}: {exc}")
            continue
        print(f"preloaded {EMBEDDING_MODEL} from {candidate} -> {path}")
        return 0
    raise SystemExit(
        "could not download the embedding model from any endpoint: " + ", ".join(seen)
    )


def verify() -> int:
    """Load the cached model and check its dimension, without any network.

    Run after ``HF_HUB_OFFLINE=1`` is set: that is the state a deployed
    container is in, and it is the one that must work.
    """
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(EMBEDDING_MODEL)
    dimension = model.get_sentence_embedding_dimension()
    if dimension != EMBEDDING_DIM:
        raise SystemExit(
            f"{EMBEDDING_MODEL} is {dimension}-dim, expected {EMBEDDING_DIM}"
        )
    print(f"cached {EMBEDDING_MODEL} loads offline: {dimension}-dim")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verify",
        action="store_true",
        help="skip the download and only check that the cache loads offline",
    )
    args = parser.parse_args(argv)
    _cache_dir()
    return verify() if args.verify else prefetch()


if __name__ == "__main__":
    sys.exit(main())
