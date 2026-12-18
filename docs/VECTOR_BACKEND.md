# Grove 向量后端规范

面向**部署方与 Grove 维护者**：一个 Grove 部署只选一个向量后端，所有知识库、所有索引类型共用它。
应用怎么接入见 [docs/INTEGRATION.md](INTEGRATION.md)，部署总览见 [README.grove.md](../README.grove.md)。

## 1. 原则：向量后端是部署级单选

- **一个 Grove 部署只选一个向量后端。** 取值范围 = semantica `VectorStore.SUPPORTED_BACKENDS`：
  `faiss` / `weaviate` / `qdrant` / `milvus` / `pinecone` / `pgvector` / `inmemory` / `sqlite`。
  选定后写进部署配置，对**所有 kb、所有索引类型**（File Collection、Semantica Collection）统一生效。
- **`kb_id` 只是隔离命名空间**：同一个后端上按 kb 分集合/命名空间，不决定用哪个后端——
  kb 之间不能各用各的后端。
- **索引类型只决定功能，不决定存储**：File Collection 还是 Semantica Collection，决定的是
  OBIE / 图谱等能力，不是向量落在哪。
- **不硬绑 qdrant。** 当前部署取 `qdrant` 只是第一个业务应用的选择；换后端不改"统一走同一个
  适配层"这条结构。任何把某后端写死在索引类型、调用点或描述对象里的做法都违反本节。

## 2. 配置

部署环境变量 **`GROVE_VECTOR_BACKEND`（必填）**：

| 情况                                                  | 行为                                                                          |
| ----------------------------------------------------- | ----------------------------------------------------------------------------- |
| 未设置 / 为空                                         | **启动失败**，明确报缺哪个变量                                                |
| 不在白名单内（拼错、未知值）                          | **启动失败**，列出白名单                                                      |
| 在白名单内但本版本未 wired（`faiss` / `qdrant` 之外） | **启动失败**，报 `whitelisted but not wired`（`GroveApiSettings.problems()`） |
| 合法值                                                | 该部署唯一向量后端，全站生效                                                  |

本版本 wired 后端 = `faiss`、`qdrant`；白名单内其余值在 `GroveApiSettings.problems()` 报
`whitelisted but not wired` 启动失败。

**不许静默回退默认。** 未配置时退回某个内置后端（例如 semantica/flowsettings 的历史默认），
会让部署"看起来能跑"，实际写入的不是运维以为的后端。

后端连接配置按值映射，不猜地址：

| `GROVE_VECTOR_BACKEND` | 连接配置                                                                                                      |
| ---------------------- | ------------------------------------------------------------------------------------------------------------- |
| `qdrant`               | `KH_SEMANTICA_QDRANT_URL`（示例占位：`http://host.docker.internal:6333`）+ 可选 `KH_SEMANTICA_QDRANT_API_KEY` |
| 其它后端               | 同样由部署环境显式配置该后端的连接项，未配置即启动失败                                                        |

- **每 kb 一个集合**，集合/命名空间名 `kh_index_{id}`（`id` = kb 的索引 id）。
- **向量维度来自 embedding 模型配置的真值**（本地模型或 API 模型的真实输出维度）。
  **禁止用 512 之类的默认值兜底**：维度与模型不一致时写入/检索会直接坏掉或静默错分。

## 3. 唯一适配层

**向量读写一律经 `semantica.VectorStore`。** Grove 不写任何后端直连代码——不 import `qdrant_client`
之类客户端，不自己拼 REST/gRPC 请求去读写向量。本版本 wired 后端 = `faiss`、`qdrant`；
白名单内其余值在 `GroveApiSettings.problems()` 报 `whitelisted but not wired` 启动失败。

只允许 **3 条后端无关的补丁**，它们只依赖 `VectorStore` 的通用能力，不针对某一后端：

| 缺口（semantica 0.7.0）                                                          | Grove 的补丁                                                   | 原因                                                |
| -------------------------------------------------------------------------------- | -------------------------------------------------------------- | --------------------------------------------------- |
| qdrant 的 search filter 只支持每键等值 `MatchValue`，表达不了 `file_id IN (...)` | file scope 过滤 = 召回后按 `file_id` 后过滤（多召回再裁剪）    | 无法在存储侧下推集合成员过滤，又不许绕开适配层直连  |
| `count()` 对未实现该能力的后端抛 `NotImplementedError`                           | count = 读 Grove 自己的 Index 台账（`relation_type='vector'`） | 计数不能因后端能力差异而塌；台账是 Grove 已有事实源 |
| 没有 drop / delete_collection                                                    | 删库 = 取台账里的 vector ids，逐条 `delete_vectors`            | 清理要跨后端可用，不引入后端专属管理 API            |

这 3 条不构成"给某后端开后门"：换成白名单里任何后端都应同样成立。

## 4. 描述对象规则（`KbDescriptor` 的 `vectors` / `graph` / `access`）

**只报实测。** 描述对象是对外契约，写进去的端点、集合、维度、计数必须是此刻能核到的事实：

- **qdrant 后端**：目标 collection **存在才报** `vectors`，`point_count` 取实测值；不存在就报「无向量腿」。
- **faiss 后端**：per-index 目录**存在才报**；没有就报「无向量腿」。
- **`access.granted_legs` ⊆ 实测腿**：没实测到的腿不授权。`faiss` 后端**不带** `vector` 直连腿
  （faiss 是 Grove 进程内的本地文件，外部进程连不上）。
- **`access.direct_access_allowed` 如实**：按实测腿与授权条件得出，不配合假腿。
- **`vectors.dimension` 与 `embedding.model` 的真实维度自洽**：报模型真实输出维度，
  不用默认值补。
- **禁止兜底臆造**：不得在缺实测时用模板拼出端点 / 维度 / 计数（例如"默认 qdrant + 某集合名 + 512 维 + 0 点"）。
- **没有实测腿时 `vectors` 字段为 `null`**（不报半真半假的空腿）。

## 5. 后端切换手册

换向量后端不是改一个开关就完，按下面做：

1. **改部署配置**：设置新的 `GROVE_VECTOR_BACKEND` 及对应连接配置；确认 embedding 模型与维度。
2. **全量重建索引 / 迁移数据**：旧后端的向量不会出现在新后端里。必须对**所有 kb**重建索引
   （或迁移全部向量）并核对台账与实测点数。**不能只给某一个库换后端**——部署级单选，全站一个值。
3. **重标定 `min_score`**：不同后端的相似度实现与分数刻度不同，**分数不可跨后端比较**。
   切换后必须用新后端的真实实例重跑标定，不能沿用旧阈值。

## 6. 反例（当前事故，简短）

以下都是被本规范禁止的写法，来自最近一次实例事故：

- **索引类型写死后端**：`libs/ktem/ktem/index/file/semantica/pipelines.py:404` 构造
  `VectorStore(backend="faiss", ...)`，导致 kb2 实际落在 faiss，与部署预期（qdrant）不一致。
  违反 §1「后端是部署级单选」。
- **描述对象兜底臆造**：`_vector_leg` 的兜底把一个 Chroma 空库报成
  `qdrant + kh_index_1 + 512 维 + 0 点`，与真实后端、真实集合名、真实模型维度都对不上。
  违反 §4「只报实测」。
- **部署没设配置就静默回退**：环境里缺向量后端配置，程序静默退回历史默认（Chroma），
  部署方以为在用预期后端。违反 §2「必填 + 未设/未知启动失败」。
