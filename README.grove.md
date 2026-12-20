# Grove

Grove 是**通用本体知识库中间件**：外壳沿用 kotaemon（文件管理、多用户空间隔离、Gradio 控制台、
引文 UI 全部保留），检索核心换成 Semantica 路线，并在此之上提供本体驱动的实体关系抽取与一套
面向应用服务的读写 API（v2：角色化 token、知识库/文档管理与本体写入）。

它解决的是「每接一个客户都要重造一套知识库」的问题：文件存储、分块、检索、引文、空间隔离、
控制台这些周边能力不该反复写，而本体与图谱治理应该成为可复用的底座。

> 定位补充：Grove **不绑定具体应用**。它自带语料、自测和契约校验，可以独立验收；
> 应用侧通过 HTTP 或直连存储两种方式接入，见 [docs/INTEGRATION.md](docs/INTEGRATION.md)。

## 能做什么

| 能力                     | 说明                                                                                                                                                  |
| ------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| 文档索引与检索           | 中文向量召回（本地 bge-small-zh 或 OpenAI 兼容 API）+ 重排 + 引文元数据                                                                               |
| 图谱腿                   | 每个 chunk 一个 `GroveChunk` 节点写 FalkorDB，幂等 MERGE，随文件删除同步清理                                                                          |
| **本体驱动抽取（OBIE）** | 业务场景说明 → 生成 OWL 本体（可人工改）→ 按本体约束抽取实体与关系，不符合 domain/range 的被拒                                                        |
| **知识库即服务 API**     | v2 读写契约（21 个 operation）：token 管理、知识库/文档管理、本体读写、描述对象、检索、问答；应用侧可走 API，也可凭描述对象的坐标直连 Qdrant/FalkorDB |
| 隔离                     | 索引级 + 行级（private）隔离；每索引独立 collection 与图                                                                                              |

## 两种用法

**用法一：给人用（控制台）** —— 起 Gradio，上传文档、提问、看引文与图谱。

**用法二：给应用用（API）** —— 起 `ktem.api`，应用服务按契约接入。这是 Grove 作为中间件的
主要形态，接入方文档见 [docs/INTEGRATION.md](docs/INTEGRATION.md)。

两者可以同时跑（`GROVE_SERVE=all`），也可以分开部署。

## 快速开始

```bash
# 1) 依赖（两个 venv，原因见「部署」章节）
uv sync --frozen
uv venv --python 3.12 .semantica-venv
uv pip install --python .semantica-venv/bin/python "semantica==0.7.0" "falkordb>=1.8" qdrant-client faiss-cpu

# 2) 自测：不需要任何应用或客户数据，自建知识库 → 起服务 → 打全部端点 → 清理
GROVE_API_KEY=$(openssl rand -hex 24) .venv/bin/python scripts/grove_selftest.py

# 3) 起 API 服务
cp grove.example.env grove.env        # grove.env 已 gitignore
set -a; . ./grove.env; set +a
.venv/bin/python -m ktem.api          # 默认 127.0.0.1:8081
```

自测通过（`SELFTEST PASSED: 589/589 checks`）说明这套部署是可用的。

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

两条并行索引路线（**向量后端是部署级单选**，由部署的 `GROVE_VECTOR_BACKEND` 决定，两条路线共用）：

1. **Semantica Collection 索引类型**（主路线，`ktem.index.file.semantica.SemanticaFileIndex`）：
   独立索引类型，向量腿走部署级 `GROVE_VECTOR_BACKEND`（本版本 wired：`faiss` / `qdrant`；
   当前公测部署就是 `qdrant`），图腿直写 FalkorDB `GroveChunk` 节点，
   检索走进程内 `SemanticaRetrievalPipeline`（向量召回 → 本地重排 → 引文）。
2. **标准索引换芯 `SemanticaVectorStore`**（辅路线）：
   标准 File Collection 通过 `KH_VECTORSTORE.__type__` 原地换芯，
   向量腿走同一个部署级后端，同事务镜像 GroveChunk 到 FalkorDB，其余官方管线全默认。

## 部署

### 为什么有两个 Python 环境

kotaemon 钉死 `pydantic<=2.10.6`，Semantica 0.7.0 要求 `pydantic>=2.13.4`，**装不进同一个
venv**。所以主环境跑 kotaemon，sidecar venv 跑 Semantica，由
`libs/ktem/ktem/index/file/semantica/syspath.py` 在运行时把 sidecar 的 site-packages
追加进 `sys.path`（只补主环境缺的包，共享包仍用主环境的版本）。

```bash
# 1) 主 venv（kotaemon 本体 + qdrant-client + fastembed/onnxruntime）
uv sync --frozen

# 2) Semantica sidecar venv（勿 uv add 进主环境）
uv venv --python 3.12 .semantica-venv
uv pip install --python .semantica-venv/bin/python \
    "semantica==0.7.0" "falkordb>=1.8" qdrant-client faiss-cpu
#   semantica 的 falkordb extra 不随主包安装，图腿客户端需显式补装
#   位置固定仓库根 .semantica-venv/，或用 KH_SEMANTICA_SIDECAR 指到别处

# 3) reranker ONNX 工件（gitignored，落 KH_APP_DATA_DIR/semantica_reranker/）
.venv/bin/python scripts/export_semantica_reranker_onnx.py
#   缺失时运行时告警并回落 torch CrossEncoder：功能不劣化，只变慢

# 4) 嵌入/重排模型本地快照（离线环境）
#   BAAI/bge-small-zh-v1.5（512 维）与 BAAI/bge-reranker-base，见 pipelines.py 常量
```

### 向量后端（必填）

`GROVE_VECTOR_BACKEND` 是**部署级单选**：一个部署只有一个向量后端，所有 kb、所有索引类型
（File Collection 与 Semantica Collection）共用。取值白名单 = semantica
`VectorStore.SUPPORTED_BACKENDS`；本版本 wired = `faiss` / `qdrant`。缺失或未知值（含白名单内
未 wired 的值）**启动失败**（`GroveApiSettings.problems()` 明确报缺哪个变量或列出可用值，
不静默回退默认）。当前公测部署取 `qdrant`。详见 [docs/VECTOR_BACKEND.md](docs/VECTOR_BACKEND.md)。

### 外部服务清单

| 服务          | 用途                                   | 必需                               | 默认             |
| ------------- | -------------------------------------- | ---------------------------------- | ---------------- |
| FalkorDB      | 图谱腿（`GroveChunk` 节点）            | 是（缺失时图腿跳过，检索仍可用）   | `127.0.0.1:6379` |
| Qdrant        | `GROVE_VECTOR_BACKEND=qdrant` 的向量腿 | 仅 `qdrant` 后端必需（`faiss` 否） | `127.0.0.1:6333` |
| 嵌入/重排模型 | 向量与重排                             | 本地模型，或 OpenAI 兼容 API       | 本地             |

### Docker

```bash
# 构建（约 15-30 分钟；镜像约 4.5 GB）
docker build -f Dockerfile.grove -t grove:local .

# 起 API 服务（应用接入形态）
docker run -d --name grove-api -p 8081:8081 --env-file grove.env \
    -e GROVE_SERVE=api \
    -e KH_SEMANTICA_GRAPH_HOST=host.docker.internal \
    -e KH_SEMANTICA_QDRANT_URL=http://host.docker.internal:6333 \
    -v grove-data:/app/ktem_app_data \
    grove:local

# 起控制台（给人用）
docker run -d --name grove-ui -p 7860:7860 --env-file grove.env \
    -e GROVE_SERVE=ui -v grove-data:/app/ktem_app_data grove:local
```

`GROVE_SERVE`：`all`（默认，Gradio）/ `ui` / `api`。不设时走 `all`，现有部署不受影响。

知识库的创建/删除是异步的：接受请求后由 API 进程内置的 worker 线程完成建表/存储就绪与
拆除（数据库里的 `grove_provisioning` / `grove_deleting` 标记就是队列，重启自动恢复，幂等可重入）。
文档上传同样异步：`POST /kbs/{kb_id}/files` 落原文并写一条 `grove__files`（`pending`）后
返回 `202`，worker 按库串行领取（`pending → indexing → ready | failed`）并调用既有索引流水线。
进程重启时，残留的 `indexing` 行回退为 `pending` 重试（不是标 `failed`）；索引失败才置
`failed` + `status_reason`，需删除后重传。worker 只依赖数据库与存储路径，不依赖 Gradio/UI
进程内存，`GROVE_SERVE=api` 与 `all` 均可用。
`GROVE_KB_WORKER=false` 可关闭该线程；`GROVE_KB_WORKER_POLL_SECONDS` 调轮询间隔（默认 2 秒）。
上传大小上限由 `GROVE_MAX_UPLOAD_BYTES` 控制（默认 50 MiB）；超限 413 `payload_too_large`。
空库（`degraded` 且尚无向量腿）允许上传第一篇文档，索引完成后转为 `ready`。

镜像自带 `HEALTHCHECK`（`scripts/grove_healthcheck.py`），分别报告 sidecar、模型、reranker
档位与各依赖；FalkorDB/Qdrant 不通即 unhealthy。

### 镜像内置的 embedding 模型与三级检索质量

镜像把 `BAAI/bge-small-zh-v1.5` 烘进模型缓存，开箱可用、运行时不再联网。检索质量分三档：

| 档位                | 条件                                           | 效果                       |
| ------------------- | ---------------------------------------------- | -------------------------- |
| ① 默认              | 只有内置 embedding 模型                        | 仅向量序，无重排           |
| ② 挂载本地 reranker | `-v <模型目录>:/app/ktem_app_data/huggingface` | 本地重排（质量提升明显）   |
| ③ 配 API reranker   | `KH_GROVE_RERANK_*` 三件套                     | 最佳，与向量同源时效果最好 |

健康自检会明确告诉你当前处于哪一档。

### 发布与 CI

`.github/workflows/grove-image.yaml`：PR 时构建验证不推送；打 `v*` / `grove-v*` tag 时
推 `ghcr.io/<owner>/kotaemon:grove-<tag>` 并拉回验证（起容器 → HTTP 200 → 容器内健康检查 →
`import semantica`）。

```bash
git tag grove-v0.3.1 && git push origin grove-v0.3.1
```

## 知识库即服务 API

实现在 `libs/ktem/ktem/api/`（随 ktem 包分发），是**独立 ASGI 应用**，不挂在 Gradio 上——
API 是机器对机器的面，鉴权（Bearer token + 角色/作用域）、错误信封、版本语义都和聊天 UI 的会话不是
一回事，混在一起会把两者的故障模式绑在一起。

| 端点                                              | 作用                         | 关键点                                                                                               |
| ------------------------------------------------- | ---------------------------- | ---------------------------------------------------------------------------------------------------- |
| `GET /health`                                     | 存活 + 各依赖就绪            | 免鉴权；qdrant/falkordb/ontology/embedding/reranker/chat 分别报告（index_db 仅在索引库不可用时出现） |
| `GET /openapi.json` / `GET /docs`                 | 契约原文 / Swagger UI        | 免鉴权；`/docs` 需浏览器能访问 CDN                                                                   |
| `GET /auth/whoami`                                | 当前 token 身份              | 任意有效 token；返回 `token_id`/`name`/`role`/`kb_ids`/`bootstrap`                                   |
| `POST /auth/tokens`                               | 签发管理型 token             | unscoped admin；`201`，明文只在这次响应的 `token` 出现一次                                           |
| `GET /auth/tokens`                                | 列管理型 token               | unscoped admin；新 → 旧；不含明文/哈希，不含 bootstrap                                               |
| `DELETE /auth/tokens/{token_id}`                  | 吊销 token                   | unscoped admin；`204`；`bootstrap` 不可吊销（409）                                                   |
| `GET /kbs`                                        | 按 token 作用域列库          | `reader+`；游标分页、`state` 过滤；含 `provisioning`/`deleting`                                      |
| `POST /kbs`                                       | 创建知识库（异步）           | unscoped admin；`201` + `Location`/`Retry-After`；`provisioning`；重名 409                           |
| `GET /kbs/{kb_id}`                                | 描述对象（`KbDescriptor`）   | `reader+`；`ETag` + `If-None-Match` → 304；`schema_version="2"`；含 `index_type`/`doc_count`         |
| `PATCH /kbs/{kb_id}`                              | 改名 / 改描述                | `admin`；`expected_version` 不符 409；重名 409；`deleting` 回 404                                    |
| `DELETE /kbs/{kb_id}`                             | 删除知识库（异步）           | `admin`；`202` + `Location`/`Retry-After`；`deleting`；轮询直到 `GET` 回 404                         |
| `GET /kbs/{kb_id}/files`                          | 文件列表（`FileList`）       | `reader+`；游标分页；`deleting` 的库回 404                                                           |
| `POST /kbs/{kb_id}/files`                         | 上传文档（`multipart`）      | `writer+`；`202` + `Location`/`Retry-After`；超限 413、类型不支持 415、库未就绪 503/404              |
| `GET /kbs/{kb_id}/files/{file_id}`                | 单文件索引状态               | `reader+`；`status`/`status_reason`/`chunk_count` 轮询对象                                           |
| `DELETE /kbs/{kb_id}/files/{file_id}`             | 同步删除文档                 | `writer+`；`204`（清 source/docstore/向量/图腿）；重复删 404                                         |
| `PUT /kbs/{kb_id}/ontology`                       | 写入本体（追加新版本）       | `admin`；`If-Match` 不符 409；`201` + `Location`/`ETag`；只改定义，不触发重抽                        |
| `GET /kbs/{kb_id}/ontology/versions`              | 本体版本列表                 | `reader+`；新 → 旧；`current`/`is_current` 标记现行版本                                              |
| `GET /kbs/{kb_id}/ontology/versions/{version_id}` | 本体定义（`format=`）        | 默认 `turtle`。`json`/`turtle` **总是**可用；`rdfxml`/`json-ld` 需 rdflib，缺失时不列出且请求回 406  |
| `POST /kbs/{kb_id}/search`                        | 检索 → `RetrievedChunk` 列表 | `reader+`；走 `SemanticaRetrievalPipeline`；响应含 `mode`/`reranked_by`/`degraded`                   |
| `POST /kbs/{kb_id}/chat`                          | 检索 + 生成 + 引文           | `reader+`；需 `GROVE_CHAT_*`；响应含 `grounded`/`degraded`/`model`                                   |

契约权威是 [grove-openapi.yaml](grove-openapi.yaml)。**接入方请读 [docs/INTEGRATION.md](docs/INTEGRATION.md)**
（完整接入指南：两个入口、鉴权与角色、端点表、知识库/文档/本体写、状态与错误码、路径 A/B 选型与
semantica 实例用法），本文只写部署侧。

> **契约版本提示**：`grove-openapi.yaml` 与 `libs/ktem/ktem/api/` 已同步到 **v2**
> （`info.version: 2.0.0`，21 个 operation / 42 个 schema，新增角色化 token、知识库/文档写端点与
> 本体写入；设计见 [docs/API_V2_DESIGN.md](docs/API_V2_DESIGN.md)）。线上发布标签为
> `grove-v0.3.1`；`scripts/check_grove_api_schema.py` 结构校验与 schema parity 均为 PASS。

### 鉴权与凭证（v2）

Bearer token 鉴权（除 `GET /health`、`GET /openapi.json`、`GET /docs` 外都要）。
`GROVE_API_KEY` 是部署的 **bootstrap token**（admin），为空或短于 16 字符**拒绝启动**；
`GROVE_KB_IDS`（逗号分隔的 kb id）把 bootstrap 收窄为 scoped admin——此时它不再能建库或
管理 token（`POST /kbs`、`/auth/tokens*` 回 403 `unscoped_admin_required`）。

管理型 token 由 unscoped admin 通过 `POST /auth/tokens` 签发，带 `role`
（`reader` ⊂ `writer` ⊂ `admin`）与可选 `kb_ids` 作用域；Grove 只存哈希，明文只在 201 响应
出现一次，吊销（`DELETE /auth/tokens/{token_id}`）即时生效。bootstrap 不出现在 token 列表，
也不能通过 API 吊销（409），轮换方式 = 改 `GROVE_API_KEY` 并重启。
判定顺序：认证 401 → 作用域 404 → 角色 403 → 资源/状态；作用域外的库**永远返回 404 而非
403**，避免被用来探测存在性。
存储凭证（`KH_SEMANTICA_QDRANT_API_KEY` / `KH_SEMANTICA_GRAPH_PASSWORD`）只用于 Grove
自己的连接；描述对象只报**凭证类型**（`api_key`/`none`），绝不回传值。

### 自测与契约校验

```bash
# 一键自测（v2）：自造知识库 → 起服务 → 打全部 21 个 operation → 清理（不需应用、不需客户数据）
.venv/bin/python scripts/grove_selftest.py
# 通过时输出 SELFTEST PASSED: 589/589 checks

# 契约一致性：逐 schema/字段比对代码与 spec（应输出 structure PASS + schema parity PASS）
.venv/bin/python scripts/check_grove_api_schema.py --spec grove-openapi.yaml

# 控制台 E2E 烟测（建库 → 重启 → 上传索引 → API 验证 → 清理，见 docs/CONSOLE_SMOKE.md）
.venv/bin/python scripts/smoke_console_flow.py --help
```

自测覆盖（589 checks）：鉴权 401 / 角色 403 / 越权 404、`ETag`→304、请求校验 400、
`kb_version_stale` 409 / `conflict` 409、`kb_rebuilding` / `kb_not_ready` 503（真的写
`grove_rebuilding` 与空库触发）、token 签发/列表/吊销与 bootstrap 不可吊销、知识库
创建/改名/删除（`provisioning`/`deleting` 轮询）、文档上传/轮询/删除（含空库首篇）、本体
版本读写与 turtle 导出 3 个类不塌陷 + rdflib 往返、`version` 计数器稳定与推进。

### 文件表与旧文档回填

文档端点的元数据与状态机放在与 `ktem__index` 同库的 `grove__files` 表（列：`file_id`, `kb_id`,
`file_name`, `content_type`, `size_bytes`, `status`, `status_reason`, `chunk_count`,
`created_at`, `updated_at`, `indexed_at`），`doc_count` 改为该表的 `COUNT(*)`（全状态计入）。
既有库里由 UI 或 `scripts/grove_seed_demo.py` 索引的文档没有 `grove__files` 行：API 启动时以及
首次查询某 kb 文件/描述时会从 `index__{kb}__source` 回填缺失行（`file_id`/`file_name`/`size` 取自
source，`status=ready`，`chunk_count` 取 `index__{kb}__index` 的去重 target_id 数），按 `file_id`
去重，重复触发不会重复插入；`grove_seed_demo.py` 无需改动。

### 状态与版本的真实来源

状态都是真判，不是占位（优先级：`deleting` > `provisioning` > `rebuilding` >
`migration_pending` > `degraded` > `ready`）：

- `provisioning` / `deleting`：索引行上的 `grove_provisioning` / `grove_deleting` 覆盖键，
  由后台 KB worker 消费并清除（`GROVE_KB_WORKER`，轮询间隔
  `GROVE_KB_WORKER_POLL_SECONDS`，默认 2 秒；数据库行即队列，重启自动恢复）。
- `rebuilding`：索引行上的 `grove_rebuilding` 覆盖键（仓库没有重建引擎，只有索引工具会写）。
  置位时 `/search`、`/chat` 回 503 + `Retry-After`。
- `migration_pending`：盘上向量维度 ≠ 当前配置模型输出维度。语义即「存的是旧 embedding 的向量」。
- `degraded`：某腿不可用/为空，或空库尚无第一篇文档（`state_reason` 说明）。有向量时检索照常
  但标 `degraded: true`；无向量时检索回 `503 kb_not_ready`，但**文件上传允许**（空库首篇）。
- `kb_not_ready`：检索/问答在没有任何向量（`provisioning`、`migration_pending`、空 `degraded`）
  时的 503 错误码；本体写要求 `ready`，否则也回 `kb_not_ready`。

`version` 是计数器：索引行存 `grove_kb_version` 与其内容摘要，摘要变了才 +1
（`BEGIN IMMEDIATE` 内读-改-写，不覆盖 app 自己的 config 键）。`etag` 由 `version` + 摘要派生。

### 显式拒绝（不静默降级）

| 情况                                                        | 响应                                                                                     |
| ----------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| `include.vectors=true`                                      | 400 `invalid_request`（服务只回 chunk 元数据，不回向量）                                 |
| `filters.metadata`                                          | 400 `invalid_request`（未实现，不假装过滤了）                                            |
| `mode` 不在 `retrieval.modes` 内                            | 400 `invalid_request`                                                                    |
| 请求 body 有 spec 未定义字段                                | 400 `invalid_request`                                                                    |
| 本体 `format` 不可用（`rdfxml`/`json-ld` 在 rdflib 缺失时） | 406，且 `ontology.formats` 不会宣称它。`json`/`turtle` 永远可用（turtle 是自写序列化器） |
| `/chat` 未配模型                                            | 503 `upstream_unavailable`，message 点名缺哪个变量                                       |
| 角色不足 / 超出作用域                                       | 作用域外固定 404 `not_found`（防探测）；作用域内角色不足 403 `forbidden`                 |
| 上传超过 `GROVE_MAX_UPLOAD_BYTES`（默认 50 MiB）            | 413 `payload_too_large`（`details.max_bytes`），落盘前拒绝                               |
| 上传类型不在 loader 白名单内                                | 415 `unsupported_media_type`（`details.content_type`），落库前拒绝                       |
| 知识库重名 / 吊销 bootstrap token                           | 409 `conflict`（`details.reason = name_taken` / `bootstrap_token`）                      |
| `expected_version` / `If-Match` 与当前不符                  | 409 `kb_version_stale`（重拉描述对象后重试一次）                                         |

`vectors` 也可能为 `null`（该 kb 当前后端实测不到向量腿，没有坐标可报）。
`vectors.backend=faiss` 时 `access.granted_legs` **不含** `vector`——faiss 是 Grove 进程内的
本地文件，外部进程连不上，此时路径 B 的向量腿不成立。

## 本体驱动抽取（OBIE）

在 Semantica Collection 的设置页里：

1. 填「业务场景说明」（用日常语言写业务是什么、客户会问什么）；
2. 点「生成/校验本体」→ 生成 OWL 本体（可自定义 prompt，留空用内置默认）；
3. 人工审阅修改后保存；已有本体时按钮只校验不覆盖（防误冲人工成果）；
4. 开启「启用本体抽取」后，导入的文档按本体约束抽取实体与关系，写进图。

不符合本体的抽取会被拒（domain/range 违规、未知谓词），拒绝原因可读。
实测：13 篇真实文档 → 实体 236 条全过本体、关系 114 条过滤 7%、成本约 ¥0.04。

API v2 可通过 `PUT /kbs/{kb_id}/ontology`（admin，JSON `OntologyDocument`）把整份本体作为
新版本导入（`source: "imported"`）；旧版本保留可读。它只改定义，不触发已索引文档的重新抽取
（重抽仍是操作员重建动作，不在契约内）。

## 外部 embedding / rerank API

向量腿与 rerank 腿可切到 OpenAI 兼容服务。**默认全本地**：不设任何 `KH_GROVE_*` 时行为与
之前完全一致（bge-small-zh 512 维 + 本地 reranker）。

```bash
export KH_GROVE_EMBEDDING_PROVIDER=api
export KH_GROVE_EMBEDDING_API_BASE=...   # 含 /v1
export KH_GROVE_EMBEDDING_API_KEY=...
export KH_GROVE_EMBEDDING_MODEL=...
.venv/bin/python scripts/check_api_models.py   # 连通性自检
```

实测结论（真实中文语料 40 条查询）：API 向量显著优于本地小模型（hit@5 0.85 vs 0.625，
文件级命中 1.0）；**重排器必须与向量同源**，本地 reranker 接 API 向量反而退化。

## 验证脚本

```bash
# 主路线端到端冒烟：索引示例中文 md（向量+图双腿）→ 中文查询 → 三腿对账
.venv/bin/python scripts/smoke_semantica_poc.py

# reranker 质量与延迟评测（OFF/DEFAULT 两臂，可加 --matrix 调参）
.venv/bin/python scripts/eval_semantica_reranker.py

# 换芯路线冒烟：标准 File Collection 换芯 SemanticaVectorStore
.venv/bin/python scripts/smoke_semantica_vectorstore.py

# 隔离矩阵：2 索引 × 2 用户，文件列表/检索/图/删除四路隔离
.venv/bin/python scripts/smoke_semantica_isolation.py

# 3 臂对照 + 端到端问答（语料与评测集都是参数）
.venv/bin/python scripts/eval_grove_corpus.py --corpus <dir> --evalset <jsonl>
```

## 已知降级清单（相对标准 kotaemon File Collection）

| 降级项                                          | 现状                                                                |
| ----------------------------------------------- | ------------------------------------------------------------------- |
| MMR 多样性检索                                  | 不暴露；换芯 collection 上显式 `NotImplementedError`（宁响勿错）    |
| 缩略图 / 非 text chunk                          | Semantica 腿只索引 text chunk                                       |
| 表格增强（prioritize_table，裸 Chroma `where`） | 不暴露；换芯 collection 上显式报错                                  |
| FTS text/hybrid 模式                            | 全文检索档仍由保留的 LanceDB docstore 承担（中文弱，非 Grove 引入） |
| 图谱读腿不参与检索                              | 图扩展召回实测为负收益（−0.133），图腿用于治理/溯源，不做检索加速   |

**本体导出**：Semantica 0.7.0 的 `to_owl()` 会在中文本体上把多个类塌缩成同一个 `:Entity`
并丢失 properties，因此 API 使用 Grove 自写的序列化器（`ktem/api/ontology.py`），
`scripts/grove_selftest.py` 里有对应的回归断言。

## 遗留台账

- **MERGE 并发竞态**：同 biz_id 并发 MERGE 理论可双建（未压测）；当前单写线程场景低风险。
- **跨轮 chunk 抖动**：uuid4 file_id 的 BPE 长度影响切分预算，reindex 后 chunk 总数可合法
  漂移 ±1/文件（上游既有行为）；对账断言按「当轮图==当轮 chunk 精确相等 + 跨轮 <2×」设计。
- **评测样本小**：reranker 质量结论基于 15 条锚点查询（hit@1 0.733 = 11/15 档）；
  扩查询集后需复跑。
- **本体抽取未接入索引流水线**：设置页生成的本体已可保存，但「开启抽取」后的执行链路
  尚未接到 `SemanticaIndexingPipeline`。

## 目录导航

| 想看什么           | 去哪                                       |
| ------------------ | ------------------------------------------ |
| 应用怎么接入       | [docs/INTEGRATION.md](docs/INTEGRATION.md) |
| 接口契约（权威）   | [grove-openapi.yaml](grove-openapi.yaml)   |
| 全部环境变量       | [grove.example.env](grove.example.env)     |
| 项目背景与决策记录 | `品牌-HayekAI/基础研发/Grove/`（业务仓库） |
