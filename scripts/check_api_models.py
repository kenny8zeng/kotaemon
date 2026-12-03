"""Connectivity self-check for the Grove OpenAI-compatible embedding/rerank API.

Reads the KH_GROVE_EMBEDDING_* / KH_GROVE_RERANK_* settings from the environment
(flowsettings/.env), performs one /embeddings call (prints the dimension) and one
/rerank call (prints the top-1 score), and exits 0 only when both succeed.

Usage (from the kotaemon repo root, secrets stay in the environment):
    set -a; . "$GROVE_API_ENV_FILE"; set +a
    .venv/bin/python scripts/check_api_models.py
    # or map the deployment variables explicitly:
    KH_GROVE_EMBEDDING_API_BASE="$GROVE_API_BASE" \
    KH_GROVE_EMBEDDING_API_KEY="$GROVE_API_KEY" \
    KH_GROVE_EMBEDDING_MODEL="$GROVE_EMBEDDING_MODEL" \
    KH_GROVE_RERANK_API_BASE="$GROVE_API_BASE" \
    KH_GROVE_RERANK_API_KEY="$GROVE_API_KEY" \
    KH_GROVE_RERANK_MODEL="$GROVE_RERANK_MODEL" \
    .venv/bin/python scripts/check_api_models.py

The API key is never printed (only a masked prefix + length is reported).
"""

import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
os.chdir(REPO_ROOT)  # theflow resolves flowsettings.py from the cwd

EMBEDDING_PROBE_TEXTS = [
    "Grove 连通性自检：请为这句话生成向量。",
    "Grove connectivity probe: embed this sentence as well.",
]
RERANK_PROBE_QUERY = "退款政策的有效期是多久？"
RERANK_PROBE_DOCUMENTS = [
    "退款政策：签收后 30 天内可申请退货，退款 5-10 个工作日到账。",
    "产品参数：Soleil01 单次充电续航 60 公里。",
    "今天天气晴朗，适合骑行。",
]


def mask(secret: str) -> str:
    """Masked API key form for logs: length + first 4 chars only."""
    return f"len={len(secret)} prefix={secret[:4]}..." if secret else "<empty>"


def check_embedding() -> int:
    from ktem.index.file.semantica.api_models import (
        OpenAICompatibleEmbedder,
        embedding_api_config,
    )

    config = embedding_api_config()
    print(
        f"[embedding] base={config.base_url} model={config.model} "
        f"key={mask(config.api_key)}"
    )
    embedder = OpenAICompatibleEmbedder(config.base_url, config.api_key, config.model)
    t0 = time.perf_counter()
    vectors = embedder.generate_embeddings(EMBEDDING_PROBE_TEXTS)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert len(vectors) == len(EMBEDDING_PROBE_TEXTS), "vector count mismatch"
    dimension = int(vectors.shape[1])
    print(
        f"[embedding] OK texts={len(vectors)} dim={dimension} "
        f"latency={elapsed_ms:.0f}ms"
    )
    return dimension


def check_rerank() -> None:
    from ktem.index.file.semantica.api_models import (
        OpenAICompatibleReranker,
        rerank_api_config,
    )

    config = rerank_api_config()
    print(
        f"[rerank] base={config.base_url} model={config.model} "
        f"key={mask(config.api_key)}"
    )
    reranker = OpenAICompatibleReranker(config.base_url, config.api_key, config.model)
    pairs = [(RERANK_PROBE_QUERY, document) for document in RERANK_PROBE_DOCUMENTS]
    t0 = time.perf_counter()
    scores = reranker.predict(pairs)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert len(scores) == len(RERANK_PROBE_DOCUMENTS), "score count mismatch"
    top_index = max(range(len(scores)), key=lambda i: scores[i])
    print(
        f"[rerank] OK docs={len(scores)} top1=#{top_index} "
        f"score={scores[top_index]:.6f} latency={elapsed_ms:.0f}ms"
    )
    print(f"[rerank] all scores: {[round(score, 6) for score in scores]}")


def main() -> int:
    from ktem.index.file.semantica.api_models import GroveApiError

    try:
        check_embedding()
        check_rerank()
    except (GroveApiError, AssertionError) as exc:
        print(f"CHECK FAILED: {exc}")
        return 1
    print("CHECK OK: embedding + rerank endpoints reachable")
    return 0


if __name__ == "__main__":
    sys.exit(main())
