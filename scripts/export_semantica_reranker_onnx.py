"""Export the local bge-reranker-base to fp32 ONNX for the fast rerank backend.

Produces the artifact consumed by
``ktem.index.file.semantica.pipelines._OnnxReranker`` (SEMANTICA_RERANKER_
BACKEND="onnx"):

    <KH_APP_DATA_DIR>/semantica_reranker/bge-reranker-base-fp32.onnx

Same weights and tokenizer as the sentence-transformers CrossEncoder (fp32,
sigmoid activation); ONNX Runtime ranks identically but ~1.8x faster on CPU
(Grove P2b r4 bench: hit@1 0.733/MRR 0.767 unchanged, scoring p50 1787ms ->
1035ms on the eval pool). int8 dynamic quantization was evaluated and
REJECTED: 3.9x faster (p50 457ms) but hit@1 0.667 < the 0.70 quality floor.

Re-run after changing SEMANTICA_RERANKER_MODEL. Until the artifact exists the
app silently falls back to the (slower) torch CrossEncoder.

Usage (from the kotaemon repo root):
    .venv/bin/python scripts/export_semantica_reranker_onnx.py
"""

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "libs" / "ktem"))
os.chdir(REPO_ROOT)  # theflow resolves flowsettings.py from the cwd
os.environ.setdefault("HF_HUB_OFFLINE", "1")  # model comes from the local snapshot

# Process-local shim: the app venv's onnx 1.19 imports ml_dtypes attrs
# (float4_e2m1fn, float8_e8m0fnu) that the pinned ml_dtypes 0.4.1 lacks.
# Placeholder dtypes keep `import onnx` working for the legacy exporter; they
# are never used by this model. No dependency is changed.
import ml_dtypes  # noqa: E402

if not hasattr(ml_dtypes, "float4_e2m1fn"):
    ml_dtypes.float4_e2m1fn = ml_dtypes.float8_e4m3fn
if not hasattr(ml_dtypes, "float8_e8m0fnu"):
    ml_dtypes.float8_e8m0fnu = ml_dtypes.float8_e4m3fn

import numpy as np  # noqa: E402
import torch  # noqa: E402
from transformers import AutoModelForSequenceClassification, AutoTokenizer  # noqa: E402

from ktem.index.file.semantica.pipelines import (  # noqa: E402
    SEMANTICA_RERANKER_MAX_LENGTH,
    SEMANTICA_RERANKER_MODEL,
    SEMANTICA_RERANKER_ONNX_FILENAME,
    _reranker_model_path,
)
from theflow.settings import settings as flowsettings  # noqa: E402


def main() -> int:
    out_dir = Path(flowsettings.KH_APP_DATA_DIR) / "semantica_reranker"
    out_path = out_dir / SEMANTICA_RERANKER_ONNX_FILENAME
    out_dir.mkdir(parents=True, exist_ok=True)

    snapshot = _reranker_model_path(SEMANTICA_RERANKER_MODEL)
    print(f"snapshot: {snapshot}")
    tokenizer = AutoTokenizer.from_pretrained(snapshot)
    model = AutoModelForSequenceClassification.from_pretrained(snapshot).eval()
    assert model.config.num_labels == 1, "export assumes a 1-logit relevance head"

    query = "数据库迁移用什么工具？"
    doc = "数据库迁移使用 alembic，启动时做 schema 版本校验。" * 8
    inputs = tokenizer(
        [query],
        [doc],
        truncation=True,
        max_length=SEMANTICA_RERANKER_MAX_LENGTH,
        padding=True,
        return_tensors="pt",
    )
    with torch.no_grad():
        torch.onnx.export(
            model,
            (inputs["input_ids"], inputs["attention_mask"]),
            str(out_path),
            input_names=["input_ids", "attention_mask"],
            output_names=["logits"],
            dynamic_axes={
                "input_ids": {0: "batch", 1: "seq"},
                "attention_mask": {0: "batch", 1: "seq"},
                "logits": {0: "batch"},
            },
            opset_version=14,
            do_constant_folding=True,
            dynamo=False,
        )
    print(f"exported: {out_path} ({out_path.stat().st_size / 1e9:.2f} GB)")

    # verify: ONNX logits must track the torch logits on a mixed batch
    import onnxruntime as ort

    session_options = ort.SessionOptions()
    session_options.intra_op_num_threads = os.cpu_count() or 1
    session_options.inter_op_num_threads = 1
    session = ort.InferenceSession(
        str(out_path), session_options, providers=["CPUExecutionProvider"]
    )
    verify_pairs = [
        (query, doc),
        (query, "完全无关的文本，讲的是今天天气不错。"),
    ]
    encoded = tokenizer(
        [q for q, _ in verify_pairs],
        [t for _, t in verify_pairs],
        truncation=True,
        max_length=SEMANTICA_RERANKER_MAX_LENGTH,
        padding=True,
        return_tensors="np",
    )
    onnx_logits = session.run(
        ["logits"],
        {
            "input_ids": encoded["input_ids"].astype(np.int64),
            "attention_mask": encoded["attention_mask"].astype(np.int64),
        },
    )[0][:, 0]
    with torch.no_grad():
        torch_logits = (
            model(
                input_ids=inputs["input_ids"][:1],
                attention_mask=inputs["attention_mask"][:1],
            )
            .logits[0, 0]
            .numpy()
        )
    diff = abs(float(onnx_logits[0]) - float(torch_logits))
    assert diff < 1e-2, f"ONNX/torch logits diverge: {diff}"
    assert onnx_logits[0] > onnx_logits[1], "relevance ordering broken in ONNX"
    print(f"verified: onnx vs torch logit diff {diff:.2e}, ordering OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
