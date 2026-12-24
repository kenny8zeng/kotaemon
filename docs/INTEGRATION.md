# Grove 应用接入指南（v2）

> **契约在哪（单一真源）**：仓库内 [`grove-openapi.yaml`](../grove-openapi.yaml)（OpenAPI 3.1；v2：21 个 operation / 15 个 path / 42 个 schema）。在线入口（都在 **API 入口**，免 token）：`<API 入口>/openapi.json`（契约原文）、`<API 入口>/docs`（Swagger UI，需浏览器能访问 CDN）。
> **端点、字段、状态码、错误码一律以 OpenAPI 为准；本文只讲契约里读不出来的东西**（选型、判定顺序、状态机直觉、幂等/重试策略、路径 B 直连）。
> 面向**应用项目组开发者**：**Grove 不能 import**，只能走 HTTP（路径 A）或用 semantica 实例直连存储（路径 B）。

## 1. 概览

**Grove 是通用的本体知识库中间件**：文档上传/解析/分块、中文检索 + 重排 + 引文定位、多用户多库隔离、管理控制台，以及一套可读可写的 HTTP API。**你的应用不用自己造一套知识库，接进来即可。**
索引沿用 kotaemon 成熟 loader；v2 起可经 API 上传、查看索引状态、删除文档；角色（`reader`/`writer`/`admin`）与 `kb_ids` 作用域；本体可由业务场景生成 OWL 并经 API 写入新版本。中文检索 + 重排实测 hit@5 0.85（API embedding + 重排）。

## 2. 两个入口，别搞混（最容易踩的坑）

| 地址                            | 是什么           | 谁用                         |
| ------------------------------- | ---------------- | ---------------------------- |
| `https://grove-console.example` | **控制台**（UI） | 人：上传文档、看引文、调检索 |
| `https://grove-api.example`     | **API**          | 程序                         |

（地址是占位：每客户独立部署，实际值由部署方给，是配置不是常量。）**两个入口相互独立**：把 `/kbs` 打到**控制台**域名会得到 **404**；它的 `/openapi.json` 返回的是 UI 自己的路径表（几十条 Web 路径，不是 Grove 的 v2 契约）。**写客户端只认 API 入口。**

## 3. 鉴权要点

`Authorization: Bearer <token>`。除 `GET /health`、`GET /openapi.json`、`GET /docs` 三个公开端点外都要 Bearer token，没有匿名读模式；缺 token / 格式错 / 未知 / 已吊销 → `401`。

- **bootstrap token** = 部署环境变量 `GROVE_API_KEY`；`GET /auth/whoami` 返回 `token_id: "bootstrap"`、`name: "GROVE_API_KEY"`、`role: "admin"`、`kb_ids: null`、`bootstrap: true`。设了 `GROVE_KB_IDS` 时它的 `kb_ids` 就是该列表，于是只是 **scoped admin**。它不出现在 `GET /auth/tokens`，也不能通过 API 吊销（`DELETE /auth/tokens/bootstrap` → 409，`details.reason = "bootstrap_token"`）；**轮换 = 改环境变量并重启**。
- **管理型 token** 由 unscoped admin 调 `POST /auth/tokens` 签发，带 `name`、`role` 和可选 `kb_ids`。Grove 只存哈希，**明文只在 201 响应的 `token` 字段出现一次**；丢了只能吊销重签。吊销即时生效、不可恢复。
- **`kb_ids`**：`null` = 本部署全部知识库（含以后新建的）；显式数组 = 仅这些 id（创建 token 时要求非空且每个 id 已存在，否则 `400 invalid_request`）。
- **角色** `reader ⊂ writer ⊂ admin`：reader 可读（列库、描述对象、文件与本体读、search、chat、whoami）；writer 追加文档上传/删除；admin 追加改/删库与写本体。`POST /kbs` 与 `/auth/tokens*` 要求 **unscoped admin**（`role == "admin"` 且 `kb_ids == null`），否则 `403`、`details.reason = "unscoped_admin_required"`（受限 admin 若能建库或签发 token 就能绕过自己的作用域）。逐端点最低角色见 §4 与 OpenAPI。

**判定顺序（必须按此实现，防探测）**：① **认证** → `401`；② **作用域**（仅带 `{kb_id}` 的路由）：`kb_ids != null` 且 `kb_id ∉ kb_ids` → **`404`，永远不是 403**；③ **角色**：作用域内但角色不足 → `403`；④ **资源与状态**：不存在 → `404`（与作用域外同一文案/形状，不带 `kb_id`），状态不允许 → `503` / `409` / `404`（见 §6–§7）。
关键点：**作用域先于角色**——否则 scoped reader 对作用域外 `kb_id` 的写会拿到 403，泄露「这个库存在」。`GET /kbs` 恰好返回 token 作用域内的全部知识库（含 `provisioning` / `deleting`）。

## 4. 端点速查表（21 个 operation）

**详细 schema / 字段 / 状态码 / 错误码看 OpenAPI**（`grove-openapi.yaml` 或在线 `/openapi.json`）。

| Method   | Path                                          | 作用                           | 最低角色       | operationId                  |
| -------- | --------------------------------------------- | ------------------------------ | -------------- | ---------------------------- |
| `GET`    | `/health`                                     | 存活 + 各依赖状态              | 免 token       | `getHealth`                  |
| `GET`    | `/openapi.json`                               | 契约原文（OpenAPI 3.1）        | 免 token       | `getOpenapiDocument`         |
| `GET`    | `/docs`                                       | Swagger UI                     | 免 token       | `getDocs`                    |
| `GET`    | `/auth/whoami`                                | 当前 token 身份                | 任意有效 token | `whoAmI`                     |
| `POST`   | `/auth/tokens`                                | 签发管理型 token               | unscoped admin | `createToken`                |
| `GET`    | `/auth/tokens`                                | 列出管理型 token               | unscoped admin | `listTokens`                 |
| `DELETE` | `/auth/tokens/{token_id}`                     | 吊销 token                     | unscoped admin | `deleteToken`                |
| `GET`    | `/kbs`                                        | 按作用域列知识库               | reader+        | `listKnowledgeBases`         |
| `POST`   | `/kbs`                                        | 创建知识库（异步）             | unscoped admin | `createKnowledgeBase`        |
| `GET`    | `/kbs/{kb_id}`                                | 描述对象（`KbDescriptor`）     | reader+        | `getKnowledgeBaseDescriptor` |
| `PATCH`  | `/kbs/{kb_id}`                                | 改名 / 改描述                  | admin          | `updateKnowledgeBase`        |
| `DELETE` | `/kbs/{kb_id}`                                | 删除知识库（异步）             | admin          | `deleteKnowledgeBase`        |
| `GET`    | `/kbs/{kb_id}/files`                          | 文档列表                       | reader+        | `listKnowledgeBaseFiles`     |
| `POST`   | `/kbs/{kb_id}/files`                          | 上传文档（异步索引）           | writer+        | `uploadKnowledgeBaseFile`    |
| `GET`    | `/kbs/{kb_id}/files/{file_id}`                | 单文件索引状态                 | reader+        | `getKnowledgeBaseFile`       |
| `DELETE` | `/kbs/{kb_id}/files/{file_id}`                | 同步删除文档                   | writer+        | `deleteKnowledgeBaseFile`    |
| `PUT`    | `/kbs/{kb_id}/ontology`                       | 写入本体（追加为新版本）       | admin          | `putOntology`                |
| `GET`    | `/kbs/{kb_id}/ontology/versions`              | 本体版本列表                   | reader+        | `listOntologyVersions`       |
| `GET`    | `/kbs/{kb_id}/ontology/versions/{version_id}` | 本体定义（`format=`）          | reader+        | `getOntologyVersion`         |
| `POST`   | `/kbs/{kb_id}/search`                         | 检索 → `RetrievedChunk` 列表   | reader+        | `searchKnowledgeBase`        |
| `POST`   | `/kbs/{kb_id}/chat`                           | 检索 + 生成 + 引文（同步单轮） | reader+        | `chatWithKnowledgeBase`      |

## 5. 快速上手（5 分钟）

跟部署方要 **origin** 和 **token**（只读要 reader token；写库/文档/本体要对应角色）。走路径 B 还要另拿向量/图存储的**存储凭证**——另一套密钥，描述对象只告诉你类型（`access.credential`），不发值。

```bash
export GROVE_API_BASE=https://grove-api.example   # 部署方给，注意是 API 入口
export GROVE_API_KEY=<token>                      # 部署方给；应用侧建议用 scoped token
curl -s "$GROVE_API_BASE/auth/whoami" -H "Authorization: Bearer $GROVE_API_KEY"
curl -s "$GROVE_API_BASE/kbs" -H "Authorization: Bearer $GROVE_API_KEY"
curl -s -i "$GROVE_API_BASE/kbs/2" -H "Authorization: Bearer $GROVE_API_KEY" \
    -H 'If-None-Match: W/"kb-2-v7-9f3a1c"'          # 没变 → 304 无 body
curl -s -X POST "$GROVE_API_BASE/kbs/2/search" -H "Authorization: Bearer $GROVE_API_KEY" \
    -H 'Content-Type: application/json' -d '{"query":"退货的运费由谁承担？","top_k":5}'
```

## 6. 关键概念：`state` / `version` / `ETag` / `schema_version`

- **`schema_version: "2"`** 是 `KbDescriptor` 必填字段；v2 只做加法，必须忽略并容忍未知字段与未知枚举值（遇未知值不崩、不盲目重试）。
- **`state`（6 个）**：`provisioning` / `ready` / `rebuilding` / `migration_pending` / `degraded` / `deleting`；优先级 `deleting` > `provisioning` > `rebuilding` > `migration_pending` > `degraded` > `ready`。转移：

  ```text
  (create) → provisioning → ready | degraded | deleting
  ready ↔ rebuilding
  ready / rebuilding / degraded → migration_pending → rebuilding → ready
  任意状态 → deleting → (资源消失，GET 返回 404)
  ```

  - `deleting` 的非对称是**有意**的：控制面读（`GET /kbs`、`GET /kbs/{kb_id}`）仍能看到 `state: deleting`，数据面（检索/问答/文件/本体）与其余写操作一律 `404`（再次 `DELETE /kbs/{kb_id}` 仍幂等回 `202`）；**以 `GET /kbs/{kb_id}` 变 404 作为删除完成信号**（不是看 DELETE 响应）。
  - **空库 `degraded` + `vectors: null` 是正常的**：新建库 provisioning 完成后还没有第一篇文档，此时允许上传第一篇（`POST .../files` 202）与删除文件；索引完成后向量/图腿就绪、通常转 `ready`。但无向量时检索/问答 `503 kb_not_ready`，本体写要求 `state == "ready"`。
  - **向量由 Semantica Collection 的文档导入内置产生**：建库后、首次上传前 `vectors: null` / `degraded` 是正常态；上传并索引完成会自动创建该 kb 的 Qdrant 集合与 FalkorDB 图（集合名 `kh_index_{id}`），**不需要**另建/另导 File Collection，也不需要手动建 Qdrant 集合。
  - `state_reason` / `status_reason` 是人读原因，**不要解析**。

- **`version` 是计数器**：描述内容变了才 +1（`etag` 由它派生）；`state = deleting` 时描述对象仍回 `200`，拆除完成才 `404`。缓存描述对象并分钟级轮询；`/search`、`/chat` 的 `kb_version` 与缓存 `version` 不一致时立刻重拉。
- **`ETag` + `If-None-Match`**：没变回 `304`（一次往返、无 body）。条件写：`PATCH` 带 `expected_version`、`PUT ontology` 带 `If-Match`，不符 → `409 kb_version_stale`；重拉后重试一次。
- **物理坐标不能由 `kb_id` 推导**：`vectors.collection`、`graph.graph_name` 照抄描述对象；向量后端是部署级单选（全站所有 kb 同一个）；`vectors` 可为 `null`。
- **`graph.schema_version`**：`grove-chunk-1` = 图里只有 `GroveChunk` 节点；`grove-graph-2` = 该库 `graph_retrieval_enabled=true`（旧键 `obie_enabled=true` 仍作为向后兼容别名）且配置了本体，图里额外可能有 `GroveEntity` / `MENTION` / 谓词关系边（`graph.node_label` 与 `node_count` 仍只指 `GroveChunk`）。判断实体图能力看 `schema_version`，不要假定所有库都有。

## 7. 异步协议、幂等与冲突

**异步协议**：接受响应带 `Location`（轮询路径）与 `Retry-After`（秒，首次轮询建议间隔）；先按 `Retry-After` 等待，之后退避并轮询 `Location`。**没有 job id、没有取消端点**；`state` / `status` 是唯一权威进度信号。

| 操作                  | 成功码 | body 状态字段                                | 轮询目标                  | 完成判定                     |
| --------------------- | ------ | -------------------------------------------- | ------------------------- | ---------------------------- |
| `POST /kbs`           | `201`  | `KbDescriptor.state`（快时可能直接 `ready`） | `GET /kbs/{kb_id}`        | `state` 离开 `provisioning`  |
| `DELETE /kbs/{kb_id}` | `202`  | `KbDeletion.state: "deleting"`               | `GET /kbs/{kb_id}`        | 该端点返回 `404`             |
| `POST .../files`      | `202`  | `FileObject.status: "pending"`               | `GET .../files/{file_id}` | `status` 为 `ready`/`failed` |

- 文件 `status`：`pending` → `indexing` → `ready` | `failed`；`failed` 是该次上传的**终态**（删除后重传才会重试，不会自动重试）。等结果轮询单文件端点，不要轮询列表。
- `DELETE .../files/{file_id}` 是**同步** `204`；`DELETE /kbs/{kb_id}` 是**异步** `202`——别混。
- 非 `ready` 是状态门禁，**不用 409**：按 OpenAPI 回 `503 kb_rebuilding` / `503 kb_not_ready`（带 `Retry-After`）或 `404`（`deleting`）。

**幂等**：

| 操作                                  | 重试语义                                                                                         |
| ------------------------------------- | ------------------------------------------------------------------------------------------------ |
| 读端点、`search`、`chat`              | 天然幂等（只读）；`expected_version` 可做乐观锁                                                  |
| `DELETE /kbs/{kb_id}`                 | 天然幂等：已 `deleting` 再删 → 同样 `202`；不存在/作用域外 → `404`                               |
| `DELETE .../files/{file_id}`          | 已删再删 → `404`；客户端把 DELETE 的 `404` 当作「已达成」                                        |
| `PATCH /kbs/{kb_id}` / `PUT ontology` | 条件写（`expected_version` / `If-Match`）；不符 → `409 kb_version_stale`；重放 `PUT` 会建新版本  |
| `POST /kbs`                           | **非幂等**：超时勿盲目重发，先 `GET /kbs` 按 `name` 核对；重名再发 → `409`（含 `deleting` 的库） |
| `POST /auth/tokens`                   | **非幂等**：重发多签一把；超时后先 `GET /auth/tokens` 核对再吊销多余                             |
| `POST .../files`                      | **非幂等**：重传产生第二个 `file_id`（不去重）；超时后先 `GET .../files` 按 `file_name` 核对     |

契约不引入 `Idempotency-Key`：读/条件写用 `expected_version`/`If-Match`，创建类用「重名/列表核对」兜底。**`409` 只用于三件事**：重名（`conflict`，`details.reason = "name_taken"`）、吊销 bootstrap token（`conflict`，`bootstrap_token`）、`expected_version` / `If-Match` 不符（`kb_version_stale`）。

## 8. 错误处理与检索判据（契约读不出来的部分）

- 所有非 2xx 是同一信封 `{error:{code,message,request_id,retry_after_seconds,details}}`；**按 `code` 分支，永不解析 `message`**；报障带上 `request_id`。
- **`404` 不区分「不存在」和「无权限」，这是故意的**（防探测，别拿 id 枚举）；`403` 只用于作用域内角色不足。`Retry-After` / `retry_after_seconds` **只在 `kb_rebuilding` / `kb_not_ready` / `rate_limited` 有值**，其余码重试无用（`upstream_unavailable` 可短暂退避）。
- **分数与 `min_score`（做「证据够不够」判据时看这里）**：默认 `mode=vector_rerank`，`score` 是重排分（0~1）：相关 top1 **0.99 量级**，无关 **≤0.0001**；`min_score ≈ 0.5` 时相关 1–2 条、无关 0 条（能真正给空）。
- ⚠️ **阈值必须在本实例上标定**：换 embedding 模型、向量后端或重排开关，刻度整体会变。`mode=vector`（无重排）分数压缩在约 0.57–0.69、相关与无关高度重叠——**不要在 `mode=vector` 上靠 `min_score` 过滤**。
- `score` 不可跨知识库、不可跨 `mode` 比较；看 `mode` 与 `reranked_by` 判断它是什么分。
- `degraded: true` = 非关键组件被跳过（如重排器/图腿不可用），结果可用、质量可能下降；`/chat` 的 `grounded: false` = 知识库未覆盖该问题的**正常答案**（`citations` 为空），不是故障，别原样重试。
- `/chat` 是**同步、单轮**；超时按 **≥120s** 设，超时算「结果未知」而非失败（可能已计费）。未配 `GROVE_CHAT_*` → `503 upstream_unavailable`（`message` 点名缺哪些变量），`/search` 不受影响。

## 9. 常见误区与边界

- **越权回 404 还是 403**：作用域外永远 404；作用域内角色不足才 403。scoped admin 调 `POST /kbs` 或 `/auth/tokens*` 得 403 `unscoped_admin_required`。
- **token 明文丢了**：`POST /auth/tokens` 明文只在 201 出现一次，Grove 只存哈希，找不回来；吊销旧的重签。bootstrap 只能改 `GROVE_API_KEY` 并重启。
- **`state=deleting` 时描述对象仍 200**：直到拆除完成才 404；数据面/其余写操作一律 404（再次 DELETE 仍 202）。
- **本体校验的问题列表来自 Semantica，且分 error/warning**：控制台生成/校验本体时先经 `semantica.ontology` 的 `OntologyValidator` / `OntologyQualityGate` / `NamingConventions` / `CompetencyQuestionsManager`，再过抽取器 `ExtractionSchema.from_ontology`；只有破坏抽取的（无类、未定义端点、无法被抽取器加载）是 error，命名/覆盖度/能力问题建议是 warning。存盘 JSON 形状与 `PUT ontology` 契约不变；命名规范化只作用于新生成的本体，不改写已有本体。
- **`PUT ontology` 后没看到文档被重抽**：预期行为——只写入新版本定义（`source: "imported"`），不触发重新抽取；重抽是操作员的重建动作，不在契约内。
- **`format=turtle` 不会 406**：`turtle`/`json` 总是可用；`rdfxml`/`json-ld` 在 rdflib 缺失时不可用（请求回 406，`code` 仍是 `invalid_request`）。选格式前看 `ontology.formats`。
- **显式拒绝、不静默降级**：`include.vectors=true`（服务不回向量）、`filters.metadata`、未知字段、`mode` 不在 `retrieval.modes` 内 → `400`；超 `GROVE_MAX_UPLOAD_BYTES`（默认 50 MiB）→ `413 payload_too_large`；类型不在 loader 白名单 → `415 unsupported_media_type`（均在落盘/落库前拒绝）。
- **不能做什么**（别按它设计）：没有触发重建/重抽端点；没有实体/关系查询接口（开启图检索的库图里会有 `GroveEntity` / `MENTION` / 谓词边，只能按路径 B 只读直连图查询，且不要把实体当作所有库都有）；无 Webhook/配额/用量；无服务端多轮会话；无上传去重 / `Idempotency-Key`；一个部署对应一个客户（不做每部署多租户，token 只能在部署内收窄）。
- **把 `/kbs` 打到控制台域名**：404。客户端只认 API 入口。

## 10. 兼容与版本承诺

**v2 原地替换 v1**：路径不变（`/kbs/...`，没有 `/v1` 前缀，不并存）；部署一旦服务 v2，v1 就没了。v1 客户端可观察到的破坏性变更：① 新增写端点（建/改/删库、文档上传/删除、本体写入）与 token 管理面，不是只读扩展；② 鉴权引入角色（`reader`/`writer`/`admin`）与 `kb_ids` 作用域，写端点可能回 403，新增 `/auth/*` 端点；③ `KbState` 新增枚举 `provisioning`、`deleting`，按 `state` 分支的客户端必须补分支，不能把未知状态当 `ready`；④ `KbDescriptor` 新增必填 `index_type`、`doc_count`，`schema_version` 升为 `"2"`；⑤ 新错误码 `forbidden`(403)、`conflict`(409)、`payload_too_large`(413)、`unsupported_media_type`(415)，`upstream_unavailable` 从 500 修正为 **503**。其余（只读端点路径与语义、`ETag`/`304`、`expected_version`、`ErrorObject` 等）沿用不变；设计说明见 [`docs/API_V2_DESIGN.md`](API_V2_DESIGN.md)。

**稳定承诺**：端点与路径、错误信封与 `code`、响应 schema（`schema_version` 只做加法、未知字段/枚举必须容忍）、`404` 代替 `403` 的作用域隐藏、异步以 `state`/`status` 为唯一进度信号。

**可能变**：坐标值（`vectors.endpoint/collection`、`graph.endpoint/graph_name`）、`version` 数值、`point_count`/`node_count`（会漂移，只用于判断空库/异常缩水）、`message` 文案、本体 `current_version_id`、token 明文格式。感知：`ETag` + `If-None-Match`、`version`、响应 `kb_version` 不一致就重拉、条件写收到 `409 kb_version_stale`。**`GET /health` 是部署级存活信号，不能判断某个库能不能用**——那看 `KbDescriptor.state`。

## 11. 两条接入路径怎么选

|                        | 路径 A：走 Grove API                     | 路径 B：semantica 实例直连存储                |
| ---------------------- | ---------------------------------------- | --------------------------------------------- |
| 做什么                 | `POST /kbs/{kb_id}/search`、`/chat`      | 从描述对象取坐标，自己连存储                  |
| 谁负责 embed/重排/过滤 | Grove                                    | 你（**必须用描述对象里那个 embedding 模型**） |
| 适合                   | 要引文、要问答、不想碰向量               | 自定义检索策略、图算法、硬延迟指标            |
| 代价                   | 只能用 Grove 支持的参数；重建期按 503 等 | 自己管连接与凭证；坐标随升级变（契约不变）    |
| 承诺                   | 唯一承诺跨 Grove 升级可用的路径          | 性能旁路，**不是第二份契约**                  |

**默认选 A；只有 A 明确满足不了时才走 B**：要自己 rerank / 融合多路召回、要多跳图遍历或图算法、端到端 P99 有毫秒级硬指标（自己 embed query 也要时间）。只是「搜到相关段落并给出处」→ 用 A。
**向量后端是部署级单选**（全站所有 kb 统一，`kb_id` 只是隔离命名空间）；能否直连向量腿看描述对象的 `vectors.backend` 与 `access.granted_legs`（见 [`docs/VECTOR_BACKEND.md`](VECTOR_BACKEND.md)）。

> 写操作（建库、上传/删除文档、写本体）一律走 API（§4 端点）或控制台；**不要用路径 B 直连写存储**，否则会与 Index 表/其他腿不一致。

## 12. 路径 B：用 semantica 实例操作知识库

**坐标全部从描述对象读，不要写死、不要由 `kb_id` 推导。** Grove 不依赖你的环境，你也不需要 Grove 的代码。

### 12.1 用 API 拿 Qdrant / FalkorDB 的实例信息

两步：`GET /kbs` 拿知识库列表 → `GET /kbs/{kb_id}` 拿描述对象，存储坐标在里面。

| 想连                 | 读描述对象的哪些字段                                                                                                                               | 占位示例                                                                                                                       |
| -------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| **Qdrant**（向量腿） | `vectors.backend`（`qdrant` 才可连）· `vectors.endpoint` · `vectors.collection` · `vectors.dimension` · `vectors.distance` · `vectors.point_count` | `endpoint=https://qdrant.example:6333`，`collection=<物理集合名>`，`dimension=<整数>`，`distance=cosine`，`point_count=<整数>` |
| **FalkorDB**（图腿） | `graph.enabled` · `graph.backend`（`falkordb`）· `graph.endpoint.{host,port,tls,username}` · `graph.graph_name` · `graph.node_label`               | `host=graph.example`，`port=6379`，`graph_name=<物理图名>`，`node_label=GroveChunk`                                            |
| **授权**             | `access.direct_access_allowed`（必须 `true`）· `access.granted_legs`（只能连列表里的腿）· `access.credential`（`none` / `api_key`）                | `direct_access_allowed=true`，`credential=none`，`granted_legs=["vector","graph","ontology"]`                                  |

```python
import os, requests

BASE = os.environ["GROVE_API_BASE"].rstrip("/")
H = {"Authorization": f"Bearer {os.environ['GROVE_API_KEY']}"}
for item in requests.get(f"{BASE}/kbs", headers=H, timeout=10).json()["items"]:
    d = requests.get(f"{BASE}/kbs/{item['kb_id']}", headers=H, timeout=10).json()
    v, g, a = d.get("vectors") or {}, d.get("graph") or {}, d.get("access") or {}
    print(item["kb_id"], item["name"], "| vector:", v.get("backend"), v.get("collection"),
          v.get("endpoint"), v.get("dimension"), "| graph:", g.get("enabled"),
          g.get("graph_name"), g.get("endpoint"), "| access:", a.get("granted_legs"),
          a.get("direct_access_allowed"))
```

**`vectors` 可能是 `null`**（向量腿没实测到：刚换后端、集合还没建、空库还没有第一篇文档）：此时路径 B 的向量腿不可用，只能走路径 A。坐标逐 kb 读描述对象：集合名 / 图名 / 端点 / 维度都不能由 `kb_id` 推导。

### 12.2 各个隔离的知识空间

隔离单位 = 一个知识库（`kb_id`），每个知识库有自己的存储命名空间：

| 腿          | 每个知识库的空间                             | 命名从哪来           |
| ----------- | -------------------------------------------- | -------------------- |
| FalkorDB 图 | **一张专属图**                               | `graph.graph_name`   |
| Qdrant 集合 | **一个专属 collection**                      | `vectors.collection` |
| faiss       | **一个本地目录（Grove 进程内，外部连不上）** | —                    |

① 操作哪个空间就用**那个 kb 描述对象里的名字**建客户端；② **不要跨库复用坐标**：拿 A 库的图名连 B 库或另一部署，看到的是别的空间或空（节点自带 `collection` 属性 = `graph_name`，`biz_id` 也是 `{collection}:...` 前缀，可自检）；③ **可见范围由 token 作用域决定**：作用域外 `kb_id` 返回 404 而不是 403（防探测）；④ 向量维度以 `vectors.dimension` 为准（逐库读），对不上就是配错了。

### 12.3 图腿（FalkorDB）：用 semantica `GraphStore` 查 `GroveChunk` / `GroveEntity`

```bash
pip install "semantica[graph-falkordb,vectorstore-qdrant]==0.7.0"
```

> 一次装齐两条腿：`graph-falkordb` 带 FalkorDB 客户端、`vectorstore-qdrant` 带 Qdrant 客户端（都是 semantica 自己的 extra，不用直接 import）。⚠️ semantica 0.7.0 要求 `pydantic>=2.13.4`；你的服务钉了旧 pydantic 就单独开一个 venv（Grove 自己就是这么干的）。

```python
from semantica.graph_store import GraphStore

g = GraphStore(backend="falkordb",
               host=descriptor["graph"]["endpoint"]["host"],   # 如 graph.example
               port=descriptor["graph"]["endpoint"]["port"],   # 如 6379
               graph_name=descriptor["graph"]["graph_name"])   # 物理图名，照抄
g.connect()
print(g.get_stats())  # {'graph_name': '<图名>', 'node_count': 5, 'relationship_count': 0,
                      #  'label_counts': {'GroveChunk': 5}, ...}
rows = g.execute_query(
    "MATCH (n:GroveChunk) WHERE n.file_name ENDS WITH $suffix "
    "RETURN n.file_id, n.page_label, n.text LIMIT 3",
    {"suffix": "return-refund-policy.md"},
)
for file_id, page_label, text in rows["records"]:
    print(file_id, page_label, text[:40])
# 启用图检索的库（graph.schema_version == "grove-graph-2"）还会有实体与关系：
entities = g.execute_query(
    "MATCH (e:GroveEntity) WHERE e.collection = $c "
    "RETURN e.name, e.ontology_class LIMIT 5",
    {"c": descriptor["graph"]["graph_name"]},
)
mentions = g.execute_query(
    "MATCH (c:GroveChunk)-[:MENTION]->(e:GroveEntity) "
    "WHERE c.file_id = $fid RETURN c.text, e.name LIMIT 5",
    {"fid": "<file_id>"},
)
g.close()
```

- **返回值**：`execute_query` 返回 **dict** `{success, records, header, statistics, metadata}`，数据在 `rows["records"]`（列表的列表，按 `RETURN` 顺序）。
- **节点**（`graph.node_label` = `GroveChunk`）属性：`biz_id`（`{collection}:{file_id}:{chunk_id}` 唯一键）、`text`、`file_id` / `file_name` / `page_label`（引文元数据）、`collection`（= `graph_name`）。
- **实体图（可选，`graph.schema_version = "grove-graph-2"`）**：`graph_retrieval_enabled=true`（旧键 `obie_enabled=true` 兼容）且本体存在的库，索引/回填后会额外写入
  `:GroveEntity`（`biz_id = {collection}:entity:{ontology_class}:{归一化 name}`——strip/去首尾引号与标点/压缩空白/去尾部「的」/ASCII 小写，
  属性 `name` / `ontology_class` / `collection`）、
  `(GroveChunk)-[:MENTION]->(GroveEntity)` 边，以及本体谓词关系边 `(GroveEntity)-[:<谓词安全名>]->(GroveEntity)`
  （边带 `collection` + `file_id` + `chunk_biz_id` + `predicate`）。`graph.node_label` 与 `graph.node_count` 仍指
  `GroveChunk` 节点；其余库（含未开启图检索的 kb）仍是 `grove-chunk-1`，图里只有 `GroveChunk`、无关系边。
- **实测**：`get_nodes()` **不返回属性**（`properties: {}`）→ 读属性用 `execute_query` 的 Cypher；中文 `CONTAINS` 可用（FalkorDB 是字符串包含，不是分词）。
- **开关与检索影响（每个库独立，默认 false）**：控制台 Semantica Collection 设置页的本体抽取面板中开启/关闭「图检索（导入自动生成图谱并参与检索）」（配置键 `graph_retrieval_enabled`）。
  开 = 新导入自动抽取写图 + `/search`/`/chat` 检索时图参与（G2 合并式候选并入，无候选/图不可达/异常退回基线，响应契约不变）；
  关 = 抽取与图检索都不做，与旧版完全一致。**已导入资料不自动补图**，回填只走手动脚本 `scripts/obie_extract_kb.py`。
- **边界**：**只读**（别用 `GraphStore` 的 create/delete 改图，写路径归 Grove 的 API 或控制台）；
  实体/关系只写入开启图检索的库，调用方必须以 `graph.schema_version` 判断，不能假定 `GroveEntity` 一定存在。

### 12.4 向量腿（`semantica.vector_store.VectorStore`）

前提：`state == "ready"`、`access.direct_access_allowed` 为真、`vector` 在 `granted_legs` 里、`vectors` 非 `null` 且 `vectors.backend == "qdrant"`。非 `ready` 状态先看 `state_reason` 与 `vectors`/`point_count`，不要把过期或无向量腿的坐标当真。`faiss` 是 Grove 进程内文件、无网络端点，连不上：这种部署 `access.granted_legs` 也不含 `vector`，走路径 A。

```python
import numpy as np, requests
from semantica.vector_store import VectorStore

v = descriptor["vectors"]        # backend == "qdrant" 时；None 表示没有向量腿
store = VectorStore(backend="qdrant", config={
    "url": v["endpoint"],                 # 如 https://qdrant.example:6333
    "collection_name": v["collection"],   # 物理集合名 —— 照抄，别用 kb_id 拼
    "dimension": v["dimension"],
})
# 查询向量自己算：必须用描述对象里的 embedding.model（OpenAI 兼容 <EMBED_BASE>/embeddings，
# body {"model": model, "input": text}），embedding.revision 也要对上；向量长度必须 ==
# vectors.dimension，对不上立刻停。provider=local 时模型在 Grove 进程里，你拿不到 → 只能走 A。
query_vector = embed_query("退货运费由谁承担？", descriptor["embedding"]["model"])
assert len(query_vector) == v["dimension"]

hits = store.search_vectors(query_vector, k=3)  # np.array(float32)
for h in hits[:3]:
    m = h["metadata"]
    print(round(h["score"], 4), m["file_name"], m["text"][:40])
```

`embed_query(text, model)` = 向 `<EMBED_BASE>/embeddings` POST `{"model": model, "input": text}`（Bearer `<EMBED_KEY>`），取 `data[0].embedding` 转 `np.float32`。

**甩掉 semantica 自带的 FastEmbed**：`VectorStore` 会顺手实例化自己的 `EmbeddingGenerator`（默认 FastEmbed `BAAI/bge-small-en-v1.5`）；装了 fastembed 的机器会被拖去下载/加载模型（离线环境重试几十秒）。只传自己的向量时可临时禁掉：

```python
from semantica.vector_store import vector_store as vsv

_orig = vsv.EmbeddingGenerator
vsv.EmbeddingGenerator = lambda *a, **k: None
try:
    store = VectorStore(backend="qdrant", config={...})
finally:
    vsv.EmbeddingGenerator = _orig
```

- **返回值**：list，每项 `{id, score, metadata}`（另带 `vector` / `distance` 空字段），`metadata` = `{file_id, file_name, page_label, chunk_id, text}`。
- ⚠️ **`score` 是该后端自己的相似度（cosine，实测约 0.57–0.69），与 `/search` 默认 `vector_rerank` 的分数（0.99 量级）不同源**——别混用、别跨库比，也别拿去比 `min_score`；方向跟 `vectors.distance` 走，不保证 0~1。
- **限制**：过滤只支持单键等值（`filter={"file_id": "..."}` 还行，`file_id IN (...)` 表达不了，要按文件筛就取多个候选再按 `metadata["file_id"]` 后过滤）；无 `count()`（点数看 `vectors.point_count`）；无 drop；**只读**（别用 `VectorStore` 的写方法动 collection，写路径归 Grove 的 API 或控制台）。多个 kb 各建各的 `VectorStore`，不跨库复用坐标。

## 13. 文档原件存储（`GROVE_FILE_STORE`）

上传的文档原件字节可放对象存储，部署面开关（不是应用侧可控）：

| `GROVE_FILE_STORE` | canonical 对象                            | 上传临时对象                                                                       |
| ------------------ | ----------------------------------------- | ---------------------------------------------------------------------------------- |
| `local`（默认）    | `KH_FILESTORAGE_PATH/index_{kb}/{sha256}` | `index_{kb}/uploads/{file_id}/{file_name}`                                         |
| `s3`               | `{GROVE_S3_PREFIX}{kb}/files/{sha256}`    | `{GROVE_S3_PREFIX}{kb}/uploads/{file_id}/{file_name}`（文件名 URL-safe，中文保留） |

- **配置**：`s3` 必填 `GROVE_S3_ENDPOINT` / `GROVE_S3_BUCKET` / `GROVE_S3_ACCESS_KEY_ID` /
  `GROVE_S3_SECRET_ACCESS_KEY`；可选 `GROVE_S3_REGION`（默认 `us-east-1`）、`GROVE_S3_PREFIX`
  （默认 `grove/`）、`GROVE_S3_PATH_STYLE`（默认 `true`）、`GROVE_FILE_TMP_DIR`。缺项/未知值启动失败。
  RustFS：endpoint + `GROVE_S3_PATH_STYLE=true` + region `us-east-1`；R2：endpoint
  `https://<account-id>.r2.cloudflarestorage.com` + `GROVE_S3_REGION=auto`。
- **边界**：只有文档原件在 S3；LanceDB docstore、SQLite 台账（`grove__files` / `index__*`）、
  chunk/markdown 与模型缓存仍本地；向量 Qdrant / 图 FalkorDB 本来就远程。对象存储不通过 API
  下载（无下载端点），接入方仍按 §4/§12 走检索/问答或直连向量/图。
- **运维**：`scripts/migrate_filestore_to_s3.py` 做 local→S3 迁移（默认 dry-run；`--apply` 逐条校验
  size+sha256；`--delete-local` 校验全过后删本地）。**切回 `local` 需反向迁移**（目前无反向脚本，
  按同样布局从 S3 拷回 `KH_FILESTORAGE_PATH`）。

## 14. 参考文档（仓库内）

| #   | 文档                                          | 解决什么问题                                                           | 什么时候看         |
| --- | --------------------------------------------- | ---------------------------------------------------------------------- | ------------------ |
| 1   | **本文**（`docs/INTEGRATION.md`）             | 契约入口、鉴权与判定顺序、端点速查、异步/幂等、路径 B 直连             | 先看               |
| 2   | [`grove-openapi.yaml`](../grove-openapi.yaml) | **契约权威（v2）**：21 operation / 42 schema、字段、约束、错误码、示例 | ✅ 必读            |
| 3   | [`docs/API_V2_DESIGN.md`](API_V2_DESIGN.md)   | v2 设计说明：角色与作用域、状态机、异步/幂等/冲突、v1→v2 破坏性变更    | 升级/评审时        |
| 4   | [`docs/VECTOR_BACKEND.md`](VECTOR_BACKEND.md) | 向量后端**部署级单选**：可选值、切换与重建约束、适配层边界             | 换后端 / 路径 B 前 |
| 5   | [`README.grove.md`](../README.grove.md)       | 自部署/运维总览：外部依赖、配置项、API 服务/镜像与 CI 用法             | 自己部署或运维时   |
| 6   | [`grove.example.env`](../grove.example.env)   | 环境变量清单：自己部署要配什么                                         | 自部署时           |
| 7   | [`docs/CONSOLE_SMOKE.md`](CONSOLE_SMOKE.md)   | 控制台 E2E 烟测（Gradio 建库/上传 → API 验证 → 清理）                  | 验收控制台流程时   |
