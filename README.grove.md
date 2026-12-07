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

| 配置项                                                | 默认                      | 用途                                                                                                                                                |
| ----------------------------------------------------- | ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| `KH_SEMANTICA_GRAPH_HOST` / `KH_SEMANTICA_GRAPH_PORT` | `127.0.0.1` / `6379`      | FalkorDB（RESP 6379 协议），GroveChunk 图腿                                                                                                         |
| `KH_SEMANTICA_QDRANT_URL`                             | `http://127.0.0.1:6333`   | Qdrant，换芯路线向量腿                                                                                                                              |
| `KH_SEMANTICA_URL`                                    | `http://127.0.0.1:8000`   | Semantica server REST **治理面**（/health、图统计、手工 bulk import），**不进检索/索引热路径**                                                      |
| `KH_SEMANTICA_SIDECAR`                                | 仓库根 `.semantica-venv/` | sidecar venv 路径覆盖（可选）                                                                                                                       |
| `KH_VECTORSTORE`                                      | 默认 Chroma               | 换芯时 `__type__` 指向 `ktem.index.file.semantica.vectorstore.SemanticaVectorStore` + `url=KH_SEMANTICA_QDRANT_URL`（flowsettings.py 内有注释示例） |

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

## Docker / Grove 镜像用法

Grove 自带 `Dockerfile.grove`（与上游 `Dockerfile` 分开，保持 fork 可 rebase），
一个镜像里同时装好**主环境**（kotaemon，pydantic 2.10.x）与 **sidecar 环境**
（semantica 0.7.0，pydantic 2.13+），运行时靠 `syspath.py` 把 sidecar 的
site-packages 追加进 `sys.path`。

```bash
# 构建（约 15-30 分钟，视网络；镜像约 3.5-4 GB）
docker build -f Dockerfile.grove -t grove:local .

# 启动：FalkorDB / Qdrant 不在容器内，用 -e 指到宿主机
docker run -d --name grove -p 7860:7860 \
    -e KH_SEMANTICA_GRAPH_HOST=host.docker.internal \
    -e KH_SEMANTICA_QDRANT_URL=http://host.docker.internal:6333 \
    -v grove-data:/app/ktem_app_data \
    -v grove-hf:/app/.cache/huggingface \
    grove:local
```

镜像内 Python 是 **3.12**（三个 `pyproject.toml` 的 `requires-python` 均为 `>=3.12`，
`uv.lock` 同步重解），主环境由 `uv.lock` 冻结安装（不含 dev 组），torch 走
**CPU 索引且剔除 CUDA 运行时包**——Grove 的嵌入/重排都在 CPU 上跑，CUDA 那套
（约 5.5 GB）纯属浪费；默认配置下 `import torch, sentence_transformers` 与
`import semantica, falkordb` 都可用。上游 lite 阶段额外装的 `pdfservices-sdk`
与 `graphrag` **不在** Grove 镜像里（不在索引/检索路径上）。

环境变量默认值（`docker run -e` 均可覆盖）：

| 配置项                              | 镜像默认                       | 用途                                                                                                                                             |
| ----------------------------------- | ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `KH_GROVE_OFFLINE_ASSETS`           | `true`                         | 内网/离线：前端库与字体走仓库内 `assets/vendor/`，不连 CDN                                                                                       |
| `KH_SEMANTICA_SIDECAR`              | `/app/.semantica-venv`         | sidecar venv 路径                                                                                                                                |
| `KH_SEMANTICA_GRAPH_HOST` / `_PORT` | `127.0.0.1` / `6379`           | FalkorDB                                                                                                                                         |
| `KH_SEMANTICA_QDRANT_URL`           | `http://127.0.0.1:6333`        | Qdrant（换芯路线向量腿）                                                                                                                         |
| `HF_HOME`                           | `/app/.cache/huggingface`      | 模型缓存；`flowsettings.py` 实际把 `HF_HOME` 指向 `$KH_APP_DATA_DIR/huggingface`，镜像里已把它软链到该目录，挂这一个卷即可                       |
| `HF_HUB_OFFLINE`                    | `1`                            | 运行时不联网。镜像已内置 embedding 模型（见下节），离线即可索引；要允许下载用 `-e HF_HUB_OFFLINE=0`                                              |
| `HF_ENDPOINT`                       | 构建期 `https://hf-mirror.com` | **构建参数**（`--build-arg HF_ENDPOINT=...`），只在拉取内置模型时用；直连 huggingface.co 在本环境被封（P0 证据），换成你的镜像源或 `""` 用库默认 |
| `GRADIO_SERVER_NAME` / `_PORT`      | `0.0.0.0` / `7860`             | 应用监听地址                                                                                                                                     |
| `GROVE_SERVE`                       | `all`                          | `all`/`ui` 跑 Gradio；`api` 只跑知识库 API（见「API 服务」一节）                                                                                 |
| `GROVE_API_HOST` / `GROVE_API_PORT` | `0.0.0.0` / `8081`             | API 监听地址（仅 `GROVE_SERVE=api` 时有意义）                                                                                                    |

挂载点：`/app/ktem_app_data`（app sqlite、索引 store、reranker ONNX 工件）与
`/app/.cache/huggingface`（bge 模型缓存）。启动脚本沿用上游 `launch.sh`；其中的
`ollama serve &` 在镜像里不存在 ollama，会打印一行 not found 后照常启动 `app.py`，
不影响服务。

### 镜像内置的 embedding 模型与三级检索质量

**embedding 是硬依赖，reranker 是软优化**，两者失败策略不同：

- **embedding 模型**（`BAAI/bge-small-zh-v1.5`，512 维，约 92MB）已烘进镜像的模型缓存，
  开箱即可索引，且 `HF_HUB_OFFLINE=1` 下不联网。适配层会先探针一次再放行：模型加载失败时
  semantica 会**静默改用 hash 随机向量**（界面一切正常、检索结果全错），现在这种情况直接抛
  `GroveEmbeddingError` 中断索引/检索，不再建库。
- **reranker**（`BAAI/bge-reranker-base`，本地约 2.1GB snapshot / 1.1GB ONNX）**不在镜像里**：
  体积不值（镜像已 4.5GB），未配置时按下面的「降级档」跑，只影响排序质量、不影响数据正确性。

三级质量档（健康检查会打印当前档位：`[info] reranker: ...`）：

| 档位               | 条件                       | 命令示例                                                                                                                                                  | 说明                                                                                                                                                                                                           |
| ------------------ | -------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| ① 默认（降级档）   | 不挂模型、不配 API         | `docker run -p 7860:7860 grove:local`                                                                                                                     | 只做向量召回，按向量分排序；日志有 `rerank.degraded` 警告，检索照常返回                                                                                                                                        |
| ② 本地重排         | 挂上含 reranker 的模型缓存 | `docker run -v /host/hf-cache:/app/.cache/huggingface grove:local`                                                                                        | 挂载目录需含 `models--BAAI--bge-reranker-base` snapshot，或把 `bge-reranker-base-fp32.onnx` 放进 `/app/ktem_app_data/semantica_reranker/`（ONNX 档最快）；导出脚本 `scripts/export_semantica_reranker_onnx.py` |
| ③ API 重排（最佳） | 配外部 `/rerank`           | `docker run -e KH_SEMANTICA_RERANKER_BACKEND=api -e KH_GROVE_RERANK_API_BASE=... -e KH_GROVE_RERANK_API_KEY=... -e KH_GROVE_RERANK_MODEL=... grove:local` | 走 OpenAI 兼容 `/rerank`；调用失败会 warn 并退回本地档（② 不可用时再退回 ①）                                                                                                                                   |

### 健康自检 `scripts/grove_healthcheck.py`

检查项：sidecar 可 import（`semantica` + `falkordb` + `faiss`）、FalkorDB PING、Qdrant
`/healthz`、app 根路径 HTTP 200；任一项失败打印失败原因并以非零退出。

另有两项默认不参与判定的输出：

- `[info] reranker`：当前检索质量档位（`api` / `onnx` / `torch` / `degraded`），**degraded
  不算失败**——只提示「现在是 ① 默认档」。
- `[ok] embedding model`：只在加 `--check-embedding` 时跑。它要 import ktem（约 100s），
  比 HEALTHCHECK 的 30s 间隔还长，所以镜像把它放在**构建期**跑（构建时即验证内置模型能在
  `HF_HUB_OFFLINE=1` 下回答 512 维），运行期由索引/检索入口的探针兜住。

```bash
# 容器内（镜像 HEALTHCHECK 用的就是这条：FalkorDB/Qdrant 不通即 unhealthy）
docker exec grove /app/.venv/bin/python scripts/grove_healthcheck.py

# 只验 sidecar、reranker 档位与 app（没接外部服务时）
docker exec grove /app/.venv/bin/python scripts/grove_healthcheck.py --skip-external

# 再验一次 embedding 模型可用（慢，运维手动排查时用）
docker exec grove /app/.venv/bin/python scripts/grove_healthcheck.py \
    --skip-external --check-embedding

# 构建期/CI 只验两套 Python 环境 + 内置模型（不需要外部服务）
/app/.venv/bin/python scripts/grove_healthcheck.py \
    --skip-external --skip-app --check-embedding
```

外部服务未接时 Grove 仍可启动（图腿跳过、换芯路线不可用），但此时容器
`HEALTHCHECK` 会如实报 unhealthy——这正是用来区分「降级」与「真坏」的信号。

### CI / 镜像发布（`.github/workflows/grove-image.yaml`）

上游 `build-push-docker.yaml` 只认上游 `Dockerfile`（lite/full/ollama），Grove 镜像走
独立工作流，两者互不影响。工作流只用一个 `GITHUB_TOKEN` 登录 GHCR，仓库里不存任何密钥。

| 触发                                                                                                  | 行为                        | 镜像 tag                                                              |
| ----------------------------------------------------------------------------------------------------- | --------------------------- | --------------------------------------------------------------------- |
| PR → `main`，且改了 `libs/**` `scripts/**` `Dockerfile.grove` `pyproject.toml` `uv.lock` 或工作流本身 | 构建 + 容器冒烟，**不推送** | `grove-pr-<sha7>`（只在本地产物里，不发布）                           |
| `push` tag `v1.2.3` 或 `grove-v1.2.3`                                                                 | 构建 + 推送 + 容器冒烟      | `grove-v1.2.3`；两者都会推 `grove-latest`（预发如 `v1.2.3-rc1` 不会） |
| `workflow_dispatch`                                                                                   | 构建 + 推送 + 容器冒烟      | `grove-<input tag>`，留空则 `grove-<sha7>`                            |

镜像名固定 `ghcr.io/<repo owner>/kotaemon`；tag 一律带 `grove-` 前缀并与上游 `-lite`/`-full`
互不冲突。`grove-v*` 与 `v*` 指向同一个镜像 tag（`grove-` 前缀会被剥掉，不会出现
`grove-grove-v1.2.3`）。平台默认只 `linux/amd64`
（Grove 只跑 CPU；arm64 多花两小时），手动触发时可选 `linux/amd64,linux/arm64`，两种平台
用各自独立的 GHA 构建缓存 scope。单 job 超时：构建 45 分钟、验证 15 分钟。

验证 job 不是只“构建成功”：`verify` 直接冒烟同一份镜像——tag 触发时 `docker pull` 刚推的那个 tag
（验的是真正发布的字节），PR 触发时用同一套缓存重建（cache hit，不是重新构建）。然后
`docker run -p 17860:7860`，轮询根路径直到连续 3 次 HTTP 200（最多 6 分钟，首启要建库、解
tokenizer），再在容器内跑 `scripts/grove_healthcheck.py --skip-external`（要求 exit 0）并从
sidecar venv 里 `import semantica` 打印版本。失败时会 `docker logs` 打印容器日志。

**CI 里跑不起来的已知前提**：`pull_request` 触发要求该工作流文件已存在于仓库**默认分支**，
所以在只有本分支的时候，PR 上不会看到 Grove 构建；工作流合进 `main` 之后 PR 校验才生效。
期间的替代做法是 `workflow_dispatch` 手跑一次（会推送镜像，慎用），或本地照抄验证步骤：

```bash
docker build -f Dockerfile.grove -t grove:ci .
docker run -d --name grove --no-healthcheck -p 17860:7860 grove:ci
docker exec grove /app/.venv/bin/python scripts/grove_healthcheck.py --skip-external
```

PR 里的构建产物不在 GHCR，而是那次 run 的构建缓存（Actions 页面 → 该次 run → caches），
需要镜像时用上面三条命令在本地重建；PR 的日志里能看到完整的构建耗时与冒烟输出。

## API 服务（知识库即服务，`ktem.api`）

Grove 作为**通用本体知识库中间件**对外的稳定边界：`grove-openapi.yaml` 定义的 7 个只读端点。
实现在 `libs/ktem/ktem/api/`（随 ktem 包分发），是一个**独立 ASGI 应用**，不挂在 Gradio 上——
API 是机器对机器的面，鉴权（静态 Bearer token）、错误信封、版本语义都和聊天 UI 的会话不是一回事，
混在一起会把两者的故障模式绑在一起。

| 端点                                      | 作用                         | 关键点                                                                     |
| ----------------------------------------- | ---------------------------- | -------------------------------------------------------------------------- |
| `GET /health`                             | 存活 + 各依赖就绪            | 免鉴权；qdrant/falkordb/index_db/ontology/embedding/reranker/chat 分别报告 |
| `GET /kbs`                                | 按 token 作用域列库          | 游标分页、`state` 过滤                                                     |
| `GET /kbs/{kb_id}`                        | 描述对象（`KbDescriptor`）   | `ETag` + `If-None-Match` → 304；`version` 是计数器                         |
| `POST /kbs/{kb_id}/search`                | 检索 → `RetrievedChunk` 列表 | 走 `SemanticaRetrievalPipeline`（向量召回 → 可选重排）                     |
| `POST /kbs/{kb_id}/chat`                  | 检索 + 生成 + 引文           | 需要 `GROVE_CHAT_*`；未配置时 503 并点名缺哪些变量                         |
| `GET /kbs/{kb_id}/ontology/versions`      | 本体版本列表                 | 当前存储的本体就是唯一版本（按内容寻址）                                   |
| `GET /kbs/{kb_id}/ontology/versions/{id}` | 本体定义（`format=`）        | 默认 `turtle`；`json`/`turtle`/`rdfxml`/`json-ld`                          |

### 启动

```bash
# 本地：先准备环境变量（所有变量及说明见 grove.example.env）
cp grove.example.env grove.env          # grove.env 已 gitignore
# 必须自己填 GROVE_API_KEY（>=16 字符），否则服务拒绝启动：
#   openssl rand -hex 24
set -a; . ./grove.env; set +a
.venv/bin/python -m ktem.api            # 监听 GROVE_API_HOST:GROVE_API_PORT（默认 127.0.0.1:8081）

# 容器：同一个镜像，由 GROVE_SERVE 选择进程
docker run -d --name grove-api -p 8081:8081 --env-file grove.env \
    -e GROVE_SERVE=api \
    -e KH_SEMANTICA_GRAPH_HOST=host.docker.internal \
    -e KH_SEMANTICA_QDRANT_URL=http://host.docker.internal:6333 \
    -v grove-data:/app/ktem_app_data \
    grove:local
```

`GROVE_SERVE`：`all`（默认，行为与之前完全一致，跑 Gradio）/ `ui` / `api`。既没这个变量时
走 `all`，所以现有部署不受影响。

### 环境变量

完整清单与逐项说明在仓库根的 **`grove.example.env`**（可直接抄用）。分组：

| 组   | 变量                                                                                                                   |
| ---- | ---------------------------------------------------------------------------------------------------------------------- |
| 服务 | `GROVE_API_KEY`（必需）、`GROVE_KB_IDS`、`GROVE_API_HOST/PORT`、`GROVE_VERSION`                                        |
| 存储 | `KH_SEMANTICA_QDRANT_URL`（必需）、`_API_KEY`、`KH_SEMANTICA_GRAPH_HOST`（必需）/`_PORT`/`_PASSWORD`、`GROVE_INDEX_DB` |
| 嵌入 | `KH_GROVE_EMBEDDING_PROVIDER`、`_MODEL`、`GROVE_EMBEDDING_DIMENSION`、`_API_BASE/_API_KEY/_REVISION`                   |
| 重排 | `KH_SEMANTICA_RERANKER_BACKEND`、`KH_GROVE_RERANK_*`                                                                   |
| 问答 | `GROVE_CHAT_API_BASE` / `_API_KEY` / `_MODEL`（三个都配才启用 `/chat`）                                                |
| 对外 | `GROVE_ALLOW_DIRECT_ACCESS`、`GROVE_ONTOLOGY_BASE_URI`、`GROVE_HEALTH_OPTIONAL`                                        |

**凭证纪律**：所有凭证只从环境变量读；`GROVE_API_KEY` 为空或短于 16 字符**拒绝启动**
（不允许无鉴权服务）；Qdrant/FalkorDB 的 key 只用于 Grove 自己的连接，描述对象里只报
**凭证类型**（`api_key`/`none`），绝不回传凭证值。

### 自测（不依赖任何应用或客户数据）

```bash
# 一键：自造知识库（内置 scripts/sample_docs 语料 + 自带本体）→ 起服务 → 跑完 7 个端点 → 清理
.venv/bin/python scripts/grove_selftest.py

# 结果落 tmp/grove-svc/selftest-status.json；--keep 保留临时库，--docs 控制索引篇数
```

脚本自己生成临时 bearer token（不落盘、不写日志），覆盖：鉴权 401、越权 404、`ETag`→304、
请求校验 400、`kb_version_stale` 409、`kb_rebuilding` / `kb_not_ready` 503（**真的**写
`grove_rebuilding` 与空库来触发，不是空断言）、本体 turtle 导出 3 个类不塌陷 + rdflib 往返、
`version` 计数器稳定与推进。需要 embedding 模型；FalkorDB 可达时额外校验图腿。

### 契约一致性校验

```bash
.venv/bin/python scripts/check_grove_api_schema.py \
    --spec /path/to/grove-openapi.yaml
```

逐 schema、逐字段比对 `ktem/api/schema.py`（代码里的字段表）与 spec 的类型/必填/枚举/边界/
`additionalProperties`，并核对 spec 里的路径与实际服务的是同一组。不一致打印 `DIFF ...` 并非零退出。

### 状态与版本的真实来源

这三个状态**都是真判**，不是占位：

- `rebuilding`：索引行上的 `grove_rebuilding` 覆盖键（仓库没有重建引擎，只有索引工具会写这个键）。
  置位时描述对象报 `rebuilding`，`/search`、`/chat` 回 503 `kb_rebuilding` + `Retry-After`
  （`grove_rebuilding_retry_after`，默认 60）。
- `migration_pending`：盘上向量的维度 ≠ 当前配置模型输出维度（本地档 = 512）。语义即 spec 的
  「存的是旧 embedding 模型的向量」；`api` 档维度未知时**不判定**（`GROVE_EMBEDDING_DIMENSION` 可显式给）。
- `kb_not_ready`：该库没有任何向量。

`version` 是**计数器**：索引行里存 `grove_kb_version` 与它签发时的内容摘要 `grove_kb_version_digest`；
内容摘要变了才 +1（一次读-改-写，`BEGIN IMMEDIATE` 内合并，不覆盖 app 自己的 config 键）。
所以「缓存了 version 的调用方」只在副本真的过期时才看到数字变化；`etag` 由 `version` + 摘要派生。

### 显式拒绝（不静默降级）

| 情况                                                   | 响应                                                          |
| ------------------------------------------------------ | ------------------------------------------------------------- |
| `include.vectors=true`                                 | 400 `invalid_request`（服务只回 chunk 元数据，不回向量）      |
| `filters.metadata`                                     | 400 `invalid_request`（未实现，不假装过滤了）                 |
| `mode` 不在描述对象 `retrieval.modes` 内               | 400 `invalid_request`                                         |
| 请求的 body 有 spec 未定义字段                         | 400 `invalid_request`                                         |
| 本体 `format` 不可用（rdflib 缺失时的 rdfxml/json-ld） | 406，描述对象的 `ontology.formats` 也不会宣称它               |
| `/chat` 未配模型                                       | 503 `upstream_unavailable`，message 点名缺哪个 `GROVE_CHAT_*` |

另：`vectors.backend=faiss` 时 `access.granted_legs` **不含** `vector`——faiss 是 Grove 进程内的
本地文件，外部进程根本连不上，此时路径 B 的向量腿不成立。

## 外部 embedding / rerank API（OpenAI 兼容）

Grove 的向量腿与 rerank 腿可切到 OpenAI 兼容服务（真实语料验收用），
实现见 `libs/ktem/ktem/index/file/semantica/api_models.py`。**默认全本地**：不设任何
`KH_GROVE_*` 时行为与之前完全一致（bge-small-zh 512 维 + 本地 reranker）。

| 配置项                          | 默认    | 用途                                                               |
| ------------------------------- | ------- | ------------------------------------------------------------------ |
| `KH_GROVE_EMBEDDING_PROVIDER`   | `local` | `local`＝本地 bge-small-zh（向后兼容）；`api`＝走 `/v1/embeddings` |
| `KH_GROVE_EMBEDDING_API_BASE`   | 空      | embedding 服务 base URL，须含 `/v1`                                |
| `KH_GROVE_EMBEDDING_API_KEY`    | 空      | embedding 服务 key（只进 Authorization 头，不落日志/不落盘）       |
| `KH_GROVE_EMBEDDING_MODEL`      | 空      | embedding 模型名（由部署方从验收环境变量注入）                     |
| `KH_SEMANTICA_RERANKER_BACKEND` | `onnx`  | `onnx`/`torch`＝本地；`api`＝走 `/v1/rerank`                       |
| `KH_GROVE_RERANK_API_BASE`      | 空      | rerank 服务 base URL，须含 `/v1`                                   |
| `KH_GROVE_RERANK_API_KEY`       | 空      | rerank 服务 key                                                    |
| `KH_GROVE_RERANK_MODEL`         | 空      | rerank 模型名（由部署方从验收环境变量注入）                        |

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

| 降级项                                          | 现状                                                                                    |
| ----------------------------------------------- | --------------------------------------------------------------------------------------- |
| MMR 多样性检索                                  | 不暴露；换芯 collection 上显式 `NotImplementedError`（宁响勿错，不静默错结果）          |
| 缩略图 / 非 text chunk                          | Semantica 腿只索引 text chunk，thumbnail 等无向量/图腿                                  |
| 表格增强（prioritize_table，裸 Chroma `where`） | 不暴露；换芯 collection 上显式报错                                                      |
| FTS text/hybrid 模式                            | 全文检索档仍由保留的 LanceDB docstore 承担（en_stem 中文弱，与主线一致，非 Grove 引入） |

## 遗留台账

- **MERGE 并发竞态**：同 biz_id 并发 MERGE 理论可双建（未压测）；当前单写线程场景低风险。
- **跨轮 chunk 抖动**：uuid4 file_id 的 BPE 长度（21–35）影响 TokenTextSplitter 预算，
  reindex 后 chunk 总数可合法漂移 ±1/文件（上游既有行为）；对账断言按"当轮图==当轮 chunk
  精确相等 + 跨轮 <2×"设计。
- **评测样本小**：reranker 质量结论基于 15 条锚点查询（hit@1 0.733 = 11/15 档）；
  扩查询集后需复跑质量结论。
