# Grove

Grove 是**通用本体知识库中间件**：外壳沿用 kotaemon（文件管理、多用户空间隔离、Gradio 控制台、
引文 UI 全部保留），检索核心换成 Semantica 路线，并在此之上提供本体驱动的实体关系抽取与一套
面向应用服务的读写 API（v2：角色化 token、知识库/文档管理与本体写入）。

它解决的是「每接一个客户都要重造一套知识库」的问题：文件存储、分块、检索、引文、空间隔离、
控制台这些周边能力不该反复写，而本体与图谱治理应该成为可复用的底座。

> 定位补充：Grove **不绑定具体应用**。它自带语料、自测和契约校验，可以独立验收；
> 应用侧通过 HTTP 或直连存储两种方式接入，见 [docs/INTEGRATION.md](docs/INTEGRATION.md)。

## 能做什么

| 能力                     | 说明                                                                                                                                                                   |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 文档索引与检索           | 中文向量召回（本地 bge-small-zh 或 OpenAI 兼容 API）+ 重排 + 引文元数据                                                                                                |
| 图谱腿                   | 每个 chunk 一个 `GroveChunk` 节点写 FalkorDB，幂等 MERGE，随文件删除同步清理；启用图检索（`graph_retrieval_enabled`）后同图追加 `GroveEntity` / `MENTION` / 谓词关系边 |
| **本体驱动抽取（OBIE）** | 业务场景说明 → 生成 OWL 本体（可人工改）→ 按本体约束抽取实体与关系写入图（不符合 domain/range 的被拒，后台执行不阻塞索引）                                             |
| **知识库即服务 API**     | v2 读写契约（21 个 operation）：token 管理、知识库/文档管理、本体读写、描述对象、检索、问答；应用侧可走 API，也可凭描述对象的坐标直连 Qdrant/FalkorDB                  |
| 隔离                     | 索引级 + 行级（private）隔离；每索引独立 collection 与图                                                                                                               |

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
#    （跑在 run 级临时 DB + selftest/<run-id>/ S3 前缀，见「自测与契约校验」）
GROVE_API_KEY=$(openssl rand -hex 24) .venv/bin/python scripts/grove_selftest.py

# 3) 起 API 服务
cp grove.example.env grove.env        # grove.env 已 gitignore
set -a; . ./grove.env; set +a
.venv/bin/python -m ktem.api          # 默认 127.0.0.1:8081
```

自测通过（`SELFTEST PASSED: 595/595 checks`）说明这套部署是可用的。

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

### 文档原件存储（`GROVE_FILE_STORE`）

上传的**文档原件字节**（API `POST /kbs/{id}/files` 与控制台上传的 canonical 副本）可放 S3：

| `GROVE_FILE_STORE`        | 位置与布局                                                                                                                                                                                                                    |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `local`（默认，向后兼容） | `KH_FILESTORAGE_PATH`：canonical = `index_{kb}/{sha256}`，upload = `index_{kb}/uploads/{file_id}/{file_name}`                                                                                                                 |
| `s3`                      | `GROVE_S3_ENDPOINT` + `GROVE_S3_BUCKET`：canonical = `{prefix}{kb}/files/{sha256}`，upload = `{prefix}{kb}/uploads/{file_id}/{file_name}`（`prefix` 默认 `grove/`；`file_name` 保留中文、特殊字符按 URL 安全 percent-encode） |

`s3` 时必填 `GROVE_S3_ENDPOINT`、`GROVE_S3_BUCKET`、`GROVE_S3_ACCESS_KEY_ID`、
`GROVE_S3_SECRET_ACCESS_KEY`；可选 `GROVE_S3_REGION`（默认 `us-east-1`）、
`GROVE_S3_PREFIX`（默认 `grove/`）、`GROVE_S3_PATH_STYLE`（默认 `true`）、
`GROVE_FILE_TMP_DIR`。缺项或未知值**启动失败**（API 侧 `GroveApiSettings.problems()`；
控制台/共用路径由 `ktem.file_store.validate_file_store()` 同样校验）。

- **两种 S3 兼容端的配置**：RustFS → `GROVE_S3_ENDPOINT=https://s3.example`、
  `GROVE_S3_PATH_STYLE=true`、`GROVE_S3_REGION=us-east-1`；Cloudflare R2 →
  `GROVE_S3_ENDPOINT=https://<account-id>.r2.cloudflarestorage.com`、`GROVE_S3_REGION=auto`。
  客户端固定用 s3v4、path-style、`request/response_checksum_calculation=when_required`
  （新版 boto3 默认的 aws-chunked checksum 会被 RustFS 拒为 `IncompleteBody`）。
- **生命周期**：上传先写临时文件算 sha256/size，`put_file` 到 `uploads/`，临时文件立即删；
  索引时取 `uploads/` 到临时文件（保留原文件名/后缀供 loader），成功后写 canonical 并删
  `uploads/` 对象（失败保留 `uploads/` 供排查），临时文件 `finally` 删。删除文件删 uploads，
  canonical 按 `index__{kb}__source` 引用计数删（无其他 source 行指向同一 sha 才删）；删 kb 在 s3 下
  清 `{prefix}{kb}/`。local 模式行为不变（不改动已有 canonical 文件）。
- **边界（不要混）**：只有文档原件走 S3。LanceDB docstore、`grove__files` / `index__*` SQLite
  台账、chunk/markdown 缓存、模型缓存**仍本地**；向量 Qdrant / 图 FalkorDB 本来就远程。
- **迁移**：
  `.venv/bin/python scripts/migrate_filestore_to_s3.py`（默认 dry-run 打印清单；`--apply` 上传并逐条
  校验 size+sha256、可续跑；`--delete-local` 仅在所有对象校验通过后删本地）。
  `grove__files.sha256` 列由 API 启动时的幂等迁移补齐/回填（旧行取 `index__{kb}__source.path`）。
  **切回 `local` 需反向迁移**（当前只提供 local→S3；没有反向脚本，需按同一布局从 S3 拷回）。

### 外部服务清单

| 服务          | 用途                                   | 必需                               | 默认             |
| ------------- | -------------------------------------- | ---------------------------------- | ---------------- |
| FalkorDB      | 图谱腿（`GroveChunk` 节点）            | 是（缺失时图腿跳过，检索仍可用）   | `127.0.0.1:6379` |
| Qdrant        | `GROVE_VECTOR_BACKEND=qdrant` 的向量腿 | 仅 `qdrant` 后端必需（`faiss` 否） | `127.0.0.1:6333` |
| 嵌入/重排模型 | 向量与重排                             | 本地模型，或 OpenAI 兼容 API       | 本地             |

### Docker

```bash
# 构建（约 15-30 分钟；镜像约 4.5 GB）
# GROVE_VERSION / GROVE_COMMIT 会写入镜像并出现在 GET /health 的 version/commit，
docker build -f Dockerfile.grove -t grove:local \
    --build-arg GROVE_VERSION=grove-v0.3.10 \
    --build-arg GROVE_COMMIT=$(git rev-parse --short HEAD) .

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
**向量由 Semantica Collection 的文档导入内置产生**：建库后、首次上传前 `vectors:null`/`degraded` 是正常；上传并索引完成会自动创建该 kb 的 Qdrant 集合与 FalkorDB 图（集合名 `kh_index_{id}`），**不需要**另建/另导 File Collection，也不需要手动建 Qdrant 集合。

镜像自带 `HEALTHCHECK`（`scripts/grove_healthcheck.py`），分别报告 sidecar、模型、reranker
档位与各依赖；FalkorDB/Qdrant 不通即 unhealthy。
`GET /health` 的 `version` 是镜像内置的构建版本（上面 `--build-arg GROVE_VERSION` 烘入，未传时为检测/兜底值），
`commit` 是 `--build-arg GROVE_COMMIT` 记录的短 commit（未传时依次回退到仓库 HEAD / 空串）。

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
推 `ghcr.io/personal-hude/kotaemon:grove-<tag>` 并拉回验证（起容器 → HTTP 200 → 容器内健康检查 →
`import semantica`）。workflow 会把本次 tag 作为 `GROVE_VERSION`、`GITHUB_SHA` 作为 `GROVE_COMMIT`
传进构建，因此 `/health.version` 能直接看出镜像版本。

构建跑在组织自托管 runner 上；为保护 self-hosted runner，仅本仓库分支的 PR（组织成员可触发）
与 push/tag/manual 事件走自托管，**fork/外部 PR 走 GitHub-hosted `ubuntu-latest`**。

```bash
git tag grove-v0.3.2 && git push origin grove-v0.3.2
```

## 知识库即服务 API

实现在 `libs/ktem/ktem/api/`（随 ktem 包分发），是**独立 ASGI 应用**，不挂在 Gradio 上——
API 是机器对机器的面，鉴权（Bearer token + 角色/作用域）、错误信封、版本语义都和聊天 UI 的会话不是
一回事，混在一起会把两者的故障模式绑在一起。

契约权威是仓库内 [grove-openapi.yaml](grove-openapi.yaml)（v2：21 个 operation / 42 个 schema）；
在线入口都在 **API 入口**、免 token：`<API 入口>/openapi.json`（契约原文）、`<API 入口>/docs`
（Swagger UI，需浏览器能访问 CDN）。端点、字段、状态码、错误码**一律以 OpenAPI 为准**；端点
速查表（method / path / 作用 / 最低角色 / operationId）、鉴权判定顺序与接入写法见
[docs/INTEGRATION.md](docs/INTEGRATION.md)，本文只写部署侧。

> **契约版本提示**：`grove-openapi.yaml` 与 `libs/ktem/ktem/api/` 已同步到 **v2**
> （`info.version: 2.0.0`，21 个 operation / 42 个 schema，新增角色化 token、知识库/文档写端点与
> 本体写入；设计见 [docs/API_V2_DESIGN.md](docs/API_V2_DESIGN.md)）。线上发布标签为
> `grove-v0.3.2`；`scripts/check_grove_api_schema.py` 结构校验与 schema parity 均为 PASS。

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
# 通过时输出 SELFTEST PASSED: 595/595 checks（S3 模式含 1 项前缀清理断言）

# 契约一致性：逐 schema/字段比对代码与 spec（应输出 structure PASS + schema parity PASS）
.venv/bin/python scripts/check_grove_api_schema.py --spec grove-openapi.yaml

# 控制台 E2E 烟测（建库 → 重启 → 上传索引 → API 验证 → 清理，见 docs/CONSOLE_SMOKE.md）
.venv/bin/python scripts/smoke_console_flow.py --help
```

自测覆盖（S3 模式 595 checks；本地文件存储为 594）：鉴权 401 / 角色 403 / 越权 404、`ETag`→304、请求校验 400、
`kb_version_stale` 409 / `conflict` 409、`kb_rebuilding` / `kb_not_ready` 503（真的写
`grove_rebuilding` 与空库触发）、token 签发/列表/吊销与 bootstrap 不可吊销、知识库
创建/改名/删除（`provisioning`/`deleting` 轮询）、文档上传/轮询/删除（含空库首篇）、本体
版本读写与 turtle 导出 3 个类不塌陷 + rdflib 往返、`version` 计数器稳定与推进。

自测隔离（不会碰线上数据）：

- 每次运行在 run 级临时目录（默认系统 temp；`--workdir DIR` 指定父目录）下建独立 sqlite：
  `GROVE_INDEX_DB` 指向它，`flowsettings` 的 `KH_APP_DATA_DIR` / `KH_USER_DATA_DIR` /
  `KH_DATABASE` / `KH_FILESTORAGE_PATH` / docstore / vectorstore 路径也全部改到该目录，
  不写 `ktem_app_data`。
- 临时 `ktem__index` 先写入 id=9000 哨兵行，使 `POST /kbs` 分配的 kb id 全部 ≥ 9001
  （不撞共享后端里的 `kh_index_{id}` 集合/图）；创建时即断言 id ≥ 9001，结束时删哨兵与
  临时 DB（`--keep` 除外，它会打印保留的 workdir）。
- `GROVE_FILE_STORE=s3` 时把 `GROVE_S3_PREFIX` 强制覆盖成 `selftest/<run-id>/`（绝不用部署的
  `grove/`），其余 `GROVE_S3_*`（endpoint / bucket / region / access key / secret /
  path-style）从环境继承；结束时删除该前缀并断言残留 0。
- 允许指向外部/共享后端，但启动时打印后端地址、kb id 区间（≥9001）与 S3 前缀；检测到
  `KH_SEMANTICA_QDRANT_URL` / `KH_SEMANTICA_GRAPH_HOST`（或 S3 endpoint）非 loopback 时打印
  `running against external/shared backends (isolated by temp DB + id≥9001 + own S3 prefix)`。

运行需要的环境变量：`GROVE_VECTOR_BACKEND`、对应向量/图后端的 `KH_SEMANTICA_*`（如
`KH_SEMANTICA_QDRANT_URL` / `KH_SEMANTICA_GRAPH_HOST` / `KH_SEMANTICA_GRAPH_PORT` 及凭证）、
embedding/rerank 配置（`KH_GROVE_EMBEDDING_*` / `GROVE_EMBEDDING_DIMENSION` /
`KH_SEMANTICA_RERANKER_BACKEND` / `KH_GROVE_RERANK_*`，本地模型需已有快照）；
`GROVE_FILE_STORE=s3` 时还需 `GROVE_S3_ENDPOINT` / `GROVE_S3_BUCKET` / `GROVE_S3_REGION` /
`GROVE_S3_ACCESS_KEY_ID` / `GROVE_S3_SECRET_ACCESS_KEY` / `GROVE_S3_PATH_STYLE`
（`GROVE_S3_PREFIX` 无需配置且会被覆盖）。

### 文件表与旧文档回填

文档端点的元数据与状态机放在与 `ktem__index` 同库的 `grove__files` 表（列：`file_id`, `kb_id`,
`file_name`, `content_type`, `size_bytes`, `status`, `status_reason`, `chunk_count`,
`created_at`, `updated_at`, `indexed_at`, `sha256`），`doc_count` 改为该表的 `COUNT(*)`（全状态计入）。
`sha256` 是旧版本升级时幂等 `ALTER TABLE` 加上的列，旧行从 `index__{kb}__source.path` 回填
（canonical 文件名）。
既有库里由 UI 或 `scripts/grove_seed_demo.py` 索引的文档没有 `grove__files` 行：API 启动时以及
首次查询某 kb 文件/描述时会从 `index__{kb}__source` 回填缺失行（`file_id`/`file_name`/`size` 取自
source，`status=ready`，`chunk_count` 取该文件的可检索块数：`index__{kb}__index` 中
`relation_type='vector'` 的去重 target_id 数，无向量行时回退 `relation_type='document'`；每个 chunk
同时有 document 与 vector 两条账，不能两者合计），按 `file_id`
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
4. 开启「图检索（导入自动生成图谱并参与检索）」后，新导入的文档按本体约束抽取实体与关系写进图，检索时图参与（G2 合并式）。

不符合本体的抽取会被拒（domain/range 违规、未知谓词），拒绝原因可读。
实测：13 篇真实文档 → 实体 236 条全过本体、关系 114 条过滤 7%、成本约 ¥0.04。

**图检索开关（`config.graph_retrieval_enabled`，bool，默认 false）**

- 设置位置：控制台 Semantica Collection 设置页的「本体抽取（OBIE）· 管理员」面板（也可在 Index config 中直接配 `graph_retrieval_enabled`）。
  旧键 `config.obie_enabled` 保留为向后兼容别名：新键缺省时回退旧键，所以已配了 `obie_enabled=true` 的库（如 kb2/kb3）自动视为开。
- **开**：新导入/重索引的文档按本体自动抽取实体/关系写图 + 检索时图参与（G2 合并式：query 词典实体链接 → 1 跳关系邻居 → `MENTION` chunk 的 `file_id` → 扩召回向量结果，仅保留候选文件且满足调用方 `doc_ids` 作用域，再与基线候选按 chunk id 去重合并后走现有 rerank；无候选/图不可达/任何异常退回基线，`/search` 响应契约不变）。
- **关**：抽取和图检索都不做；检索与旧版完全一致（不读图、不扩召回、不改打分）。
- **已导入资料不自动补图**：切换开关/保存设置不会扫描旧 chunk；回填只走手动脚本 `scripts/obie_extract_kb.py`。
- 对检索的影响：默认关闭；开启后仅在链接到实体且候选在作用域内时并入图候选，无候选时退基线，不修改向量检索语义与打分。

**执行链路与图形态**

- 开关是每个库的 `config.graph_retrieval_enabled`（默认 false；旧键 `config.obie_enabled` 向后兼容别名）+ `config.obie_ontology`（JSON）。两者齐备才生效；
  关库保持原行为——只写 `GroveChunk`，图里不出现实体，检索也不读图。
- 索引写腿完成后由后台线程逐 chunk 抽取（`semantica/obie/runner.py`），`GroveChunk` 结构与写入完全不动。
  Prompt 注入本体词表与 domain/range；`SchemaValidator` 确定性门禁；失败只记日志，不影响向量检索与索引状态。
- 节点 `:GroveEntity`：`biz_id = {collection}:entity:{ontology_class}:{归一化 name}`（strip/去首尾引号与标点/压缩空白/去尾部「的」/ASCII 小写，中文保持原样），
  属性 `name` / `ontology_class` / `collection`，MERGE 幂等；同类且归一后同名的实体合并为同一节点。
  Prompt 要求 `entity.text` 为简洁规范的名词短语（建议 ≤20 字，去整句/从句、保留区分性限定与数字单位、不带引号句号），
  并给出正反例。
- 边 `:MENTION`：`(GroveChunk)-[:MENTION]->(GroveEntity)`；本体谓词关系边：
  `(GroveEntity)-[:<谓词安全名>]->(GroveEntity)`，带 `collection` + `file_id`（及 `chunk_biz_id` / `predicate`）
  以支持按文件清理、重抽幂等。
- 清理：删文件/删库路径同步清 `MENTION`、该 `file_id` 的关系边以及「无任何 MENTION 指向」的孤儿实体。
- 观测：每次抽取发结构化事件 `obie.complete`（`collection, file_id, chunks, entities, relations, rejected, tokens, ms`）；
  另有护栏 `GROVE_OBIE_MAX_CHUNKS` / `GROVE_OBIE_RUN_TIMEOUT` / `GROVE_OBIE_TIMEOUT` / `GROVE_OBIE_CONCURRENCY`。
- 描述对象：`graph_retrieval_enabled=true`（或旧别名 `obie_enabled=true`）且本体存在的库，`graph.schema_version` 报 `grove-graph-2`
  （`node_label` 仍为 `GroveChunk`，`node_count` 仍只数 `GroveChunk`）；其余库仍 `grove-chunk-1`。
- 模型配置默认复用 `GROVE_CHAT_*`，可用 `GROVE_OBIE_API_BASE` / `GROVE_OBIE_API_KEY` / `GROVE_OBIE_MODEL` 覆盖。

**已有文档回填**（例如试点库 kb2；`--dry-run` 先看 chunk 数，`--force` 忽略 `graph_retrieval_enabled=false`（旧键 `obie_enabled=false`），
`--rebuild` 先清该 collection 的 `GroveEntity`/`MENTION`/关系边再重抽，幂等）：

```bash
python scripts/obie_extract_kb.py --kb-id 2 --dry-run
python scripts/obie_extract_kb.py --kb-id 2
python scripts/obie_extract_kb.py --kb-id 2 --rebuild
```

直连图查询（路径 B，只读）示例：

```cypher
MATCH (e:GroveEntity) WHERE e.collection = $collection
RETURN e.biz_id, e.name, e.ontology_class LIMIT 10
MATCH (c:GroveChunk)-[:MENTION]->(e:GroveEntity)
WHERE c.file_id = $file_id RETURN c.text, e.name, e.ontology_class LIMIT 10
MATCH (a:GroveEntity)-[r]->(b:GroveEntity)
WHERE r.collection = $collection AND r.file_id = $file_id
RETURN a.name, type(r), r.predicate, b.name LIMIT 10
```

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

| 降级项                                          | 现状                                                                                                                       |
| ----------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| MMR 多样性检索                                  | 不暴露；换芯 collection 上显式 `NotImplementedError`（宁响勿错）                                                           |
| 缩略图 / 非 text chunk                          | Semantica 腿只索引 text chunk                                                                                              |
| 表格增强（prioritize_table，裸 Chroma `where`） | 不暴露；换芯 collection 上显式报错                                                                                         |
| FTS text/hybrid 模式                            | 全文检索档仍由保留的 LanceDB docstore 承担（中文弱，非 Grove 引入）                                                        |
| 图谱读腿不参与检索（默认）                      | 默认关闭，与旧版一致；库开启 `graph_retrieval_enabled` 后为 G2 合并式候选并入（无候选/异常退基线），不改向量打分与响应契约 |

**本体导出**：Semantica 0.7.0 的 `to_owl()` 会在中文本体上把多个类塌缩成同一个 `:Entity`
并丢失 properties，因此 API 使用 Grove 自写的序列化器（`ktem/api/ontology.py`），
`scripts/grove_selftest.py` 里有对应的回归断言。

## 遗留台账

- **MERGE 并发竞态**：同 biz_id 并发 MERGE 理论可双建（未压测）；当前单写线程场景低风险。
- **跨轮 chunk 抖动**：uuid4 file_id 的 BPE 长度影响切分预算，reindex 后 chunk 总数可合法
  漂移 ±1/文件（上游既有行为）；对账断言按「当轮图==当轮 chunk 精确相等 + 跨轮 <2×」设计。
- **评测样本小**：reranker 质量结论基于 15 条锚点查询（hit@1 0.733 = 11/15 档）；
  扩查询集后需复跑。
- **OBIE 抽取是后台 best-effort**：索引/上传响应不等待抽取完成（`obie.complete` 事件里的 `skipped`/`failed`
  可看出被护栏截断或失败的 chunk）；本体演进后需用 `scripts/obie_extract_kb.py --force` 重抽回填。
- **实体去重仅按 biz_id 归一**：同名同类的跨 chunk 实体合为一个节点；不做跨类/相似度合并（留待后续）。

## 目录导航

| 想看什么           | 去哪                                       |
| ------------------ | ------------------------------------------ |
| 应用怎么接入       | [docs/INTEGRATION.md](docs/INTEGRATION.md) |
| 接口契约（权威）   | [grove-openapi.yaml](grove-openapi.yaml)   |
| 全部环境变量       | [grove.example.env](grove.example.env)     |
| 项目背景与决策记录 | `品牌-HayekAI/基础研发/Grove/`（业务仓库） |
