# Grove · kotaemon 壳 + Semantica 核（实验分支）

Grove 是 kotaemon 的 RAG 中间件实验分支：**外壳沿用 kotaemon（索引/检索/引文 UI 不变），
检索核心换成 Semantica 路线**（本地 bge-small-zh 向量 + FalkorDB chunk 图 + 本地
bge-reranker-base 重排）。提供两条并行路线：

1. **Semantica Collection 索引类型**（主路线，`ktem.index.file.semantica.SemanticaFileIndex`）：
   独立索引类型，向量腿写 per-index faiss，图腿直写 FalkorDB `GroveChunk` 节点，
   检索走进程内 `SemanticaRetrievalPipeline`（向量召回 → 本地重排 → 引文）。
2. **标准索引换芯 `SemanticaVectorStore`**（辅路线）：
   标准 File Collection 通过 `KH_VECTORSTORE.__type__` 原地换芯
   （`ktem.index.file.semantica.vectorstore.SemanticaVectorStore`），
   向量落 Qdrant、同事务镜像 GroveChunk 到 FalkorDB，其余官方管线全默认。

## 架构

```
文件 loader → chunk 切分（TokenTextSplitter, 默认 1024 tok / overlap 256）
                 │  text chunks（缩略图/表格等非 text chunk 不入 Grove 腿）
                 ▼
        ┌────────────────────────┐
        │      索引写腿           │
        │  向量腿        图腿      │
        │  faiss/Qdrant  FalkorDB │  biz_id = {collection}:{file_id}:{chunk_id}
        │  (bge-small-zh) GroveChunk MERGE（幂等，禁 CREATE 语义）
        └───────────┬────────────┘
                    ▼
      检索：向量召回 top-N（recall 50）
                    ▼
      reranker：本地 bge-reranker-base（ORT fp32 默认，pool 16）
                    ▼
      引文：top-k chunk 携带 file_name / file_id / page_label 元数据
```

## 部署手册

### 依赖

```bash
# 1) 主 venv（kotaemon 本体 + qdrant-client + fastembed/onnxruntime）
uv sync --frozen

# 2) Semantica sidecar venv（pydantic 依赖墙冲突，必须独立 venv，勿 uv add）
uv venv .semantica-venv                                   # CPython 小版本须与主 venv 一致
uv pip install --python .semantica-venv/bin/python semantica==0.7.0 faiss-cpu
#    semantica 的 falkordb extra 不随主包安装，图腿客户端需补装：
uv pip install --python .semantica-venv/bin/python falkordb==1.8.2
#    - .semantica-venv/site-packages 会在 ktem 加载时经 syspath.py 追加进 sys.path，
#      共享包（numpy/pandas 等）解析到主 venv，只有 semantica/faiss/falkordb 取自 sidecar
#    - 位置固定仓库根 `.semantica-venv/`，或用 `KH_SEMANTICA_SIDECAR` 指到别处

# 3) reranker ONNX 工件（gitignored，落 KH_APP_DATA_DIR/semantica_reranker/；
#    缺失时运行时告警并回落 torch CrossEncoder，功能不劣化只变慢）
.venv/bin/python scripts/export_semantica_reranker_onnx.py

# 4) 嵌入/重排模型本地快照（离线环境）：
#    BAAI/bge-small-zh-v1.5（512 维）与 BAAI/bge-reranker-base，见 pipelines.py 常量
```

### 外部服务清单

| 配置项 | 默认 | 用途 |
|---|---|---|
| `KH_SEMANTICA_GRAPH_HOST` / `KH_SEMANTICA_GRAPH_PORT` | `127.0.0.1` / `6379` | FalkorDB（RESP 6379 协议），GroveChunk 图腿 |
| `KH_SEMANTICA_QDRANT_URL` | `http://127.0.0.1:6333` | Qdrant，换芯路线向量腿 |
| `KH_SEMANTICA_URL` | `http://127.0.0.1:8000` | Semantica server REST **治理面**（/health、图统计、手工 bulk import），**不进检索/索引热路径** |
| `KH_SEMANTICA_SIDECAR` | 仓库根 `.semantica-venv/` | sidecar venv 路径覆盖（可选） |
| `KH_VECTORSTORE` | 默认 Chroma | 换芯时 `__type__` 指向 `ktem.index.file.semantica.vectorstore.SemanticaVectorStore` + `url=KH_SEMANTICA_QDRANT_URL`（flowsettings.py 内有注释示例） |

图名 = collection 名（`kh_index_{id}`）；Qdrant collection 名沿用 kotaemon 传入名。

### 红线清单

- **中文检索禁走 REST 关键词路径**：P0 探针 hit@1=0.05，Semantica server 的 REST 检索
  对中文不可用；检索只走进程内库路径（faiss/Qdrant 向量召回）。
- **MERGE 纪律**：GroveChunk 图写必须走单发 `UNWIND $rows MERGE … ON CREATE/MATCH SET`
  （biz_id 幂等键），**禁止 CREATE 语义**；删除走 `MATCH … DETACH DELETE`（按 file_id 或
  collection 属性），reindex 前先删旧 file_id 节点。
- **禁 int8 动态量化**：reranker 量化后 hit@1 0.733→0.667 破质量线（0.70），只用 ORT fp32。
- **FalkorDB AOF 建议开**：镜像默认 `appendonly no`、RDB 最密 save 点 60s，崩溃丢窗口
  ≥1 分钟；生产部署须挂 volume + `--appendonly yes`，并注意镜像默认 `RESULTSET_SIZE=10000`、
  `TIMEOUT=1000ms`。

### 验证脚本（scripts/）

所有脚本的语料都是参数，**仓库自带一份自造示例语料**（`scripts/sample_docs/`，
5 篇中文示例文档 + `sample_evalset.jsonl`），开箱即可跑；换成自己的语料只需
`--corpus <dir>`（可重复）与 `--evalset <jsonl>`。外部服务地址全走环境变量，默认本机。

```bash
# 主路线端到端冒烟：索引 5 篇示例中文 md（向量+图双腿）→ 中文查询 → 图/向量/faiss 三腿对账
.venv/bin/python scripts/smoke_semantica_poc.py

# reranker 质量与延迟评测：按 evalset 的锚点查询跑 OFF/DEFAULT 两个基线臂，可加 --matrix 调参臂
.venv/bin/python scripts/eval_semantica_reranker.py

# 换芯路线冒烟：标准 File Collection 换芯 SemanticaVectorStore，官方索引/检索/删除管线全对账
.venv/bin/python scripts/smoke_semantica_vectorstore.py --num-files 4

# 隔离矩阵冒烟：2 索引 × 2 用户，文件列表/检索/图/删除四路隔离断言
.venv/bin/python scripts/smoke_semantica_isolation.py --num-files 3

# 3 臂（API embedding / API rerank / 全本地）+ 端到端问答评测：语料与评测集都是参数
GROVE_API_BASE=... GROVE_API_KEY=... \
    .venv/bin/python scripts/eval_grove_corpus.py --corpus scripts/sample_docs \
    --evalset scripts/sample_docs/sample_evalset.jsonl --out-dir /tmp/grove-eval
```

脚本均复跑幂等（fresh slate），使用 app sqlite 的保留 index id（9901/9902/9905/9906/9911/9912/9921/9923）。
FalkorDB / Qdrant 连不上时冒烟脚本按各自说明降级（图腿 SKIPPED 或显式报错），不静默改结果语义。

## 外部 embedding / rerank API（OpenAI 兼容）

Grove 的向量腿与 rerank 腿可切到 OpenAI 兼容服务（真实语料验收用），
实现见 `libs/ktem/ktem/index/file/semantica/api_models.py`。**默认全本地**：不设任何
`KH_GROVE_*` 时行为与之前完全一致（bge-small-zh 512 维 + 本地 reranker）。

| 配置项 | 默认 | 用途 |
|---|---|---|
| `KH_GROVE_EMBEDDING_PROVIDER` | `local` | `local`＝本地 bge-small-zh（向后兼容）；`api`＝走 `/v1/embeddings` |
| `KH_GROVE_EMBEDDING_API_BASE` | 空 | embedding 服务 base URL，须含 `/v1` |
| `KH_GROVE_EMBEDDING_API_KEY` | 空 | embedding 服务 key（只进 Authorization 头，不落日志/不落盘） |
| `KH_GROVE_EMBEDDING_MODEL` | 空 | embedding 模型名（由部署方从验收环境变量注入） |
| `KH_SEMANTICA_RERANKER_BACKEND` | `onnx` | `onnx`/`torch`＝本地；`api`＝走 `/v1/rerank` |
| `KH_GROVE_RERANK_API_BASE` | 空 | rerank 服务 base URL，须含 `/v1` |
| `KH_GROVE_RERANK_API_KEY` | 空 | rerank 服务 key |
| `KH_GROVE_RERANK_MODEL` | 空 | rerank 模型名（由部署方从验收环境变量注入） |

要点：

- **维度变化**：API 输出维度不写死，由首次响应自动探测（维度随所选模型而定）。store 目录带
  provider+模型后缀（`semantica/<collection>--api-<model>`），本地仍是不带后缀的旧路径，
  所以两套索引互不污染；若同名目录里已有维度不同的向量，加载时告警并重建为空 store
  （需重新索引）。
- **适配层而非 semantica 自带 openai provider**：semantica 0.7.0 的 `OpenAIStore` 既不能通过
  `EmbeddingGenerator.set_text_model("openai", …)` 到达（`TextEmbedder` 只认 fastembed /
  sentence-transformers），`OpenAI()` 客户端也不接受 `base_url`，无法指向自建网关；故在适配层
  用 `requests` 实现 embedding/rerank 函数，注入 `VectorStore.embedder`。
- **分数语义**：`/v1/rerank` 的 `relevance_score` 已是 0~1，与本地 cross-encoder 的 sigmoid
  同语义，直接沿用；按返回的 `index` 映射回原候选顺序。
- **降级**：`KH_SEMANTICA_RERANKER_BACKEND=api` 但调用失败/超时或 `KH_GROVE_RERANK_*` 为空时，
  告警一次并回落本地 onnx 重排，检索不中断（不静默换结果语义：`metadata["reranked_by"]` 记录
  实际打分模型）。
- **自检**：`scripts/check_api_models.py` 读环境变量各打一次 embedding（打印维度）与 rerank
  （打印 top1 分数），退出码 0/1。真实 key 只放 `.env`（gitignored）或 shell 环境，勿入仓库。

```bash
# 示例：把部署方提供的变量映射为 Grove 配置
# （base URL / key / 模型名都从环境读，不写进仓库文件）
export KH_GROVE_EMBEDDING_PROVIDER=api \
       KH_GROVE_EMBEDDING_API_BASE="$GROVE_API_BASE" \
       KH_GROVE_EMBEDDING_API_KEY="$GROVE_API_KEY" \
       KH_GROVE_EMBEDDING_MODEL="$GROVE_EMBEDDING_MODEL" \
       KH_SEMANTICA_RERANKER_BACKEND=api \
       KH_GROVE_RERANK_API_BASE="$GROVE_API_BASE" \
       KH_GROVE_RERANK_API_KEY="$GROVE_API_KEY" \
       KH_GROVE_RERANK_MODEL="$GROVE_RERANK_MODEL"
.venv/bin/python scripts/check_api_models.py
```

## 已知降级清单（相对标准 kotaemon File Collection）

| 降级项 | 现状 |
|---|---|
| MMR 多样性检索 | 不暴露；换芯 collection 上显式 `NotImplementedError`（宁响勿错，不静默错结果） |
| 缩略图 / 非 text chunk | Semantica 腿只索引 text chunk，thumbnail 等无向量/图腿 |
| 表格增强（prioritize_table，裸 Chroma `where`） | 不暴露；换芯 collection 上显式报错 |
| FTS text/hybrid 模式 | 全文检索档仍由保留的 LanceDB docstore 承担（en_stem 中文弱，与主线一致，非 Grove 引入） |

## 遗留台账

- **MERGE 并发竞态**：同 biz_id 并发 MERGE 理论可双建（未压测）；当前单写线程场景低风险。
- **跨轮 chunk 抖动**：uuid4 file_id 的 BPE 长度（21–35）影响 TokenTextSplitter 预算，
  reindex 后 chunk 总数可合法漂移 ±1/文件（上游既有行为）；对账断言按"当轮图==当轮 chunk
  精确相等 + 跨轮 <2×"设计。
- **评测样本小**：reranker 质量结论基于 15 条锚点查询（hit@1 0.733 = 11/15 档）；
  扩查询集后需复跑质量结论。
