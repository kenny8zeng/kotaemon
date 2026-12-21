# Grove API v2 设计说明

> 状态：**契约与设计定稿，实现待排期**（本轮只改 `grove-openapi.yaml` 与文档，不改 `libs/ktem/ktem/api/` 实现）。
> 契约权威：[`grove-openapi.yaml`](../grove-openapi.yaml)（`info.version: 2.0.0`，`schema_version: "2"`，OpenAPI 3.1）。
> 相关： [`docs/INTEGRATION.md`](INTEGRATION.md)（v1 接入指南，写端点落地后随之更新）、
> `接口规范/未来能力清单.md`（不进入契约的 future 清单）。

## 1. 范围

v2 把 v1 的「7 个只读端点」扩成「读 + 写 + token 管理」的完整契约，**原地替换 v1**（路径仍是 `/kbs/...`，不并存、无 `/v1` 前缀）：

| 分组   | 端点                                                                                    | 角色要求                                    |
| ------ | --------------------------------------------------------------------------------------- | ------------------------------------------- |
| 公开   | `GET /health`、`GET /openapi.json`、`GET /docs`                                         | 免 token                                    |
| 认证   | `GET /auth/whoami`                                                                      | 任意有效 token                              |
| 认证   | `POST /auth/tokens`、`GET /auth/tokens`、`DELETE /auth/tokens/{token_id}`               | unscoped admin（`role=admin, kb_ids=null`） |
| 知识库 | `GET /kbs`、`GET /kbs/{kb_id}`                                                          | reader 及以上                               |
| 知识库 | `POST /kbs`、`PATCH /kbs/{kb_id}`、`DELETE /kbs/{kb_id}`                                | admin（`POST /kbs` 还要求 unscoped admin）  |
| 文档   | `GET /kbs/{kb_id}/files`、`GET /kbs/{kb_id}/files/{file_id}`                            | reader 及以上                               |
| 文档   | `POST /kbs/{kb_id}/files`、`DELETE /kbs/{kb_id}/files/{file_id}`                        | writer 及以上                               |
| 检索   | `POST /kbs/{kb_id}/search`、`POST /kbs/{kb_id}/chat`                                    | reader 及以上                               |
| 本体   | `GET /kbs/{kb_id}/ontology/versions`、`GET /kbs/{kb_id}/ontology/versions/{version_id}` | reader 及以上                               |
| 本体   | `PUT /kbs/{kb_id}/ontology`                                                             | admin                                       |

共 21 个 operation、15 个 path、42 个 `components.schemas`。

**不进契约**（保持 future 清单，见 `接口规范/未来能力清单.md`）：重建触发（`POST .../rebuild`）、抽取状态（`GET .../extraction`）、webhook 推送、配额与用量。

## 2. 资源模型

| 资源            | 标识                               | 说明                                                                                           |
| --------------- | ---------------------------------- | ---------------------------------------------------------------------------------------------- |
| KnowledgeBase   | `kb_id`（`^[A-Za-z0-9_-]{1,64}$`） | 由 `ktem__index` 行 + 各存储腿组成；`KbDescriptor` 是它的投影视图，不是第二事实源              |
| File            | `file_id`（同规则）                | 挂在某个 kb 下的一份文档；状态机 + `chunk_count`；`doc_count` 是 kb 下 file 总数（全状态计入） |
| Token           | `token_id`（`tok_*`）              | 管理型 bearer token：`name` / `role` / `kb_ids` 作用域；明文只在签发响应出现一次               |
| OntologyVersion | `version_id`（`ov_*`）             | 某 kb 的一个本体版本；`is_current` 标记现行版本；写操作只追加新版本，不改旧版本                |

### 2.1 `KbDescriptor` 的 v2 变化

- `schema_version: "2"`。
- 新增必填字段：
  - `index_type`：`semantica`（向量+图+本体）或 `collection`（纯文件集合，无图无本体），创建后不可变。
  - `doc_count`：kb 下文档总数（`pending`/`indexing`/`ready`/`failed` 全算），等于 `GET /kbs/{kb_id}/files` 可翻页的总条数；空库为 0。
- `state` 枚举扩为 6 个（见 §4.1）。
- 其余字段（`embedding`/`vectors`/`graph`/`ontology`/`retrieval`/`access`/`version`/`etag`）语义与 v1 完全一致；`vectors` 仍可为 `null`（`provisioning` 时必然为 `null` 或尚未测量）。

### 2.2 物理坐标仍不可推导

`vectors.collection`、`graph.graph_name` 等物理名继续只从描述对象读，**不得由 `kb_id` 推导**；`index_type` 只决定命名习惯（`kh_index_{id}` vs `index_{id}`），不构成推导承诺。

## 3. 权限模型

### 3.1 token 两类

1. **bootstrap token**：部署环境变量 `GROVE_API_KEY`。`GET /auth/whoami` 返回 `token_id: "bootstrap"`、`name: "GROVE_API_KEY"`、`role: "admin"`、`kb_ids: null`（若部署设置了 `GROVE_KB_IDS`，则 `kb_ids` 为其列表，bootstrap 也变成 scoped admin）、`bootstrap: true`。不出现在 `GET /auth/tokens`，不能通过 API 吊销（`DELETE /auth/tokens/bootstrap` → `409 conflict`，`details.reason = "bootstrap_token"`）；轮换方式 = 改环境变量并重启。
2. **管理型 token**：`POST /auth/tokens` 签发，带 `name`/`role`/`kb_ids`。Grove 只存哈希（建议 `sha256`，外加部署级 pepper 可选），明文只在 201 响应的 `token` 字段出现一次。吊销即时生效，不可恢复。

### 3.2 角色（层级：reader ⊂ writer ⊂ admin）

| 能力                               | reader | writer | admin |
| ---------------------------------- | :----: | :----: | :---: |
| `GET /kbs`、`GET /kbs/{kb_id}`     |   ✅   |   ✅   |  ✅   |
| `POST .../search`、`POST .../chat` |   ✅   |   ✅   |  ✅   |
| 本体列表/导出版本                  |   ✅   |   ✅   |  ✅   |
| 文件列表 / 单文件状态              |   ✅   |   ✅   |  ✅   |
| `POST` / `DELETE .../files`        |   ❌   |   ✅   |  ✅   |
| `PATCH` / `DELETE /kbs/{kb_id}`    |   ❌   |   ❌   |  ✅   |
| `POST /kbs`                        |   ❌   |   ❌   | ✅\*  |
| `PUT /kbs/{kb_id}/ontology`        |   ❌   |   ❌   |  ✅   |
| `/auth/tokens` 增删查              |   ❌   |   ❌   | ✅\*  |
| `GET /auth/whoami`                 |   ✅   |   ✅   |  ✅   |

\* 要求 **unscoped admin**：`role == admin` 且 `kb_ids == null`。作用域受限的 admin 调 `POST /kbs` 或任何 `/auth/tokens` 端点 → `403 forbidden`，`details.reason = "unscoped_admin_required"`。原因：受限 admin 若能创建 kb 或签发 token，就能造出自己作用域外的新 kb / 全量 token，等于绕过作用域。

### 3.3 判定顺序（必须按此实现，防探测）

1. **认证**：缺失/格式错/未知/已吊销 → `401 unauthorized`。
2. **作用域**（仅带 `{kb_id}` 的路由）：`token.kb_ids != null` 且 `kb_id ∉ kb_ids` → `404 not_found`（**永远不是 403**）。
3. **角色**：角色不足 → `403 forbidden`。
4. **资源与状态**：不存在 → `404 not_found`（与作用域外同一文案/形状，不带 `kb_id`）；状态不允许 → `503` / `409`。

关键点：**作用域先于角色**。否则 scoped reader 对作用域外 `kb_id` 写操作会拿到 403，泄露「这个库存在」。

`GET /kbs` 恰好返回 token 作用域内的全部 kb（`kb_ids: null` 时为全部，含 `provisioning`/`deleting`）。`kb_ids` 为显式数组时：创建 token 时要求每个 id 已存在且数组非空，否则 `400 invalid_request`。

## 4. 状态机

### 4.1 知识库 `state`

枚举：`provisioning` / `ready` / `rebuilding` / `migration_pending` / `degraded` / `deleting`（v1 的 4 个 + 2 个新增）。

| state               | 含义                                                            | 检索/问答                                                  | 文件写入（上传/删除）、本体写                                              | PATCH | DELETE      | GET 描述对象    |
| ------------------- | --------------------------------------------------------------- | ---------------------------------------------------------- | -------------------------------------------------------------------------- | ----- | ----------- | --------------- |
| `provisioning`      | 已创建，正在分配存储/建索引行；`vectors` 可为 `null`            | `503 kb_not_ready`                                         | `503 kb_not_ready`                                                         | 允许  | 202         | 200             |
| `ready`             | 可用                                                            | 正常                                                       | 正常                                                                       | 允许  | 202         | 200             |
| `rebuilding`        | 正在重建；坐标有效、内容在变                                    | `503 kb_rebuilding`                                        | `503 kb_rebuilding`                                                        | 允许  | 202         | 200             |
| `migration_pending` | 盘上向量出自旧 embedding 模型，**坐标已失效**                   | `503 kb_not_ready`                                         | `503 kb_not_ready`                                                         | 允许  | 202         | 200             |
| `degraded`          | 某腿不可用，或 provisioning 只完成了一部分（看 `state_reason`） | 有向量时正常（`degraded:true`），无向量 `503 kb_not_ready` | 文件写入允许（空库=待上传第一篇，有向量时正常）；本体写 `503 kb_not_ready` | 允许  | 202         | 200             |
| `deleting`          | 已接受删除，后台拆除中                                          | `404 not_found`                                            | `404 not_found`                                                            | `404` | 202（幂等） | 200（直到 404） |

转移：

```text
(create) → provisioning → ready | degraded | deleting
ready ↔ rebuilding
ready / rebuilding / degraded → migration_pending → rebuilding → ready
任意状态 → deleting → (资源消失，GET 返回 404)
```

- **命名理由**：`provisioning`/`deleting` 与既有 `rebuilding`/`migration_pending` 同为进行时/挂起态；`degraded` 继续承担「部分可用 / 部分失败」的归宿，不引入额外的 `failed` 终态（失败原因放 `state_reason`，排障靠日志与 `request_id`）。
- 状态计算优先级（实现建议）：`deleting` > `provisioning` > `rebuilding` > `migration_pending` > `degraded` > `ready`。
- **空库首篇上传**：新建知识库完成 provisioning 后尚无向量腿（`state: degraded`、`vectors: null`）。文件写入门按「`state=degraded` 且无向量」放行 `POST/DELETE .../files`，否则新库永远无法灌入第一篇文档；`provisioning`/`rebuilding`/`migration_pending`/`deleting` 仍按上表拦截。检索/问答仍要求 `vectors.point_count > 0`（空库 `503 kb_not_ready`），本体写仍仅 `ready` 允许。
- `deleting` 的非对称是**有意**的：控制面读（`GET /kbs/{kb_id}`、`GET /kbs`、本体读）仍能看到 `state: deleting`，数据面（检索/文件）与写操作一律 `404`，客户端以「`GET /kbs/{kb_id}` 变 404」作为删除完成信号。

### 4.2 文件 `status`

状态：`pending` → `indexing` → `ready` | `failed`。

| status     | 含义                                           | `chunk_count` | `status_reason`          |
| ---------- | ---------------------------------------------- | ------------- | ------------------------ |
| `pending`  | 已接收、已落盘，待索引 worker 领取             | 0             | `null`                   |
| `indexing` | 解析/切分/embedding/写向量与图腿进行中         | 0             | `null`                   |
| `ready`    | 索引完成                                       | 实际块数      | `null`                   |
| `failed`   | 索引失败，该次上传**终态**：删除后重传才会重试 | 0             | 失败原因（人读，不解析） |

删除单文件（`DELETE .../files/{file_id}`）是**同步**语义（`204`）：一个文件的拆除是有界的，不引入 `deleting` 状态；`pending`/`indexing` 中删除即取消。

上传门禁与检索门禁共用生命周期判定但不要求既有向量：`provisioning`/`rebuilding`/`migration_pending` → `503`，`deleting` → `404`；`degraded` 且无向量（新建库尚未入第一篇）允许 `POST .../files`（`202`，`status: pending`）。

### 4.3 OntologyVersion

- `GET .../ontology/versions` 新 → 旧；`version_id` 可用 `current`。
- `PUT /kbs/{kb_id}/ontology` 追加新版本：`source: "imported"`，`version_label` 取自 body 的 `document.version`（可空），并把该 kb 的 `version`/`ETag` 推进一格；旧版本保持可读。
- **只改定义，不触发重新抽取**：对新文档按新本体抽实体是操作员的重建动作，不在契约内。

## 5. 异步 / 幂等 / 冲突语义

### 5.1 异步协议

| 操作                  | 成功码 | body 状态字段                                            | 轮询目标                  | 完成判定                     |
| --------------------- | ------ | -------------------------------------------------------- | ------------------------- | ---------------------------- |
| `POST /kbs`           | `201`  | `KbDescriptor.state`（`provisioning`，快时直接 `ready`） | `GET /kbs/{kb_id}`        | `state` 离开 `provisioning`  |
| `DELETE /kbs/{kb_id}` | `202`  | `KbDeletion.state: "deleting"`                           | `GET /kbs/{kb_id}`        | 该端点返回 `404`             |
| `POST .../files`      | `202`  | `FileObject.status: "pending"`                           | `GET .../files/{file_id}` | `status` 为 `ready`/`failed` |

- 所有异步接受响应都带 `Location`（轮询路径）与 `Retry-After`（秒，首次轮询建议间隔）。
- 没有 job id、没有取消端点：`state`/`status` 是唯一权威进度信号。
- 实现上 DB 状态即事实：worker 重启后可恢复（`pending` 重排、`indexing` 中断标记 `failed` 或重试，见 §8.4）。

### 5.2 幂等

| 操作                         | 重试语义                                                                                                          |
| ---------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `DELETE /kbs/{kb_id}`        | 天然幂等：已 `deleting` 再删 → 同样 `202`；不存在 → `404`                                                         |
| `DELETE .../files/{file_id}` | 已删再删 → `404`；客户端把 DELETE 的 `404` 当作「已达成」                                                         |
| `PUT /kbs/{kb_id}/ontology`  | 条件写：`If-Match` 不匹配 → `409 kb_version_stale`；同一份 body 重放会建新版本，阻塞「心不死的重试」靠 `If-Match` |
| `PATCH /kbs/{kb_id}`         | 条件写：`expected_version` 不匹配 → `409 kb_version_stale`                                                        |
| `search` / `chat`            | 天然幂等（只读）；`expected_version` 可做乐观锁                                                                   |
| `POST /kbs`                  | **非幂等**：超时后不要盲目重发，用 `GET /kbs` 按 `name` 核对；重名再发会得到 `409 conflict`                       |
| `POST /auth/tokens`          | **非幂等**：重发会签发第二把 token；超时后先 `GET /auth/tokens` 按 `name`/时间核对再吊销多余的                    |
| `POST .../files`             | **非幂等**：重传会产生第二个 `file_id`；超时后先 `GET .../files` 按 `file_name` 核对                              |

契约不引入 `Idempotency-Key` 头：读/条件写用既有 `expected_version`/`If-Match`，创建类用「重名/列表核对」兜底；这是有意的范围边界。

### 5.3 冲突（`409`）一览

| 场景                                      | code               | `details`                               |
| ----------------------------------------- | ------------------ | --------------------------------------- |
| `POST /kbs` 名字已被占用（含 `deleting`） | `conflict`         | `{field: "name", reason: "name_taken"}` |
| `DELETE /auth/tokens/bootstrap`           | `conflict`         | `{reason: "bootstrap_token"}`           |
| `expected_version` / `If-Match` 不符      | `kb_version_stale` | 可选 `{expected, actual}`               |

> 说明：状态不允许的写操作**不用 409**，而是按状态门禁返回 `503 kb_rebuilding` / `503 kb_not_ready`（带 `Retry-After`）或 `404`（`deleting`），与 v1 的检索门禁保持一致。

## 6. 错误码（13 个）

统一信封不变：`{error:{code,message,request_id,retry_after_seconds?,details?}}`。按 `code` 分支，不解析 `message`；报障带 `request_id`。

| code                     | HTTP | 触发                                                                                    | `retry_after_seconds` / `Retry-After` |
| ------------------------ | ---- | --------------------------------------------------------------------------------------- | :-----------------------------------: |
| `invalid_request`        | 400  | body/参数不合 schema、多余字段、越界、`406` 不可用格式（`code` 仍为 `invalid_request`） |                  无                   |
| `unauthorized`           | 401  | 缺 token / 格式错 / 未知 / 已吊销                                                       |                  无                   |
| `forbidden`              | 403  | 角色不足；或需要 unscoped admin（`details.reason = unscoped_admin_required`）           |                  无                   |
| `not_found`              | 404  | 不存在 / 不在 `kb_ids` 作用域（同形）/ kb 正在 `deleting`                               |                  无                   |
| `conflict`               | 409  | 重名 kb；吊销 bootstrap token（见 §5.3）                                                |                  无                   |
| `kb_version_stale`       | 409  | `expected_version` / `If-Match` 与当前版本不符                                          |                  无                   |
| `payload_too_large`      | 413  | 上传超限；`details.max_bytes`                                                           |                  无                   |
| `unsupported_media_type` | 415  | 文档类型不受支持；`details.content_type`                                                |                  无                   |
| `rate_limited`           | 429  | 限流                                                                                    |                **有**                 |
| `kb_rebuilding`          | 503  | kb 重建中                                                                               |                **有**                 |
| `kb_not_ready`           | 503  | `provisioning`、`migration_pending`、无向量 `degraded`                                  |                **有**                 |
| `upstream_unavailable`   | 503  | 存储腿 / 模型网关 / 索引器 / token 存储不可用                                           |            无（指数退避）             |
| `internal`               | 500  | 未预期错误                                                                              |                  无                   |

- 新增 4 个码：`forbidden`、`conflict`、`payload_too_large`、`unsupported_media_type`。
- **修正 v1 不一致**：v1 规范把 `upstream_unavailable` 写在 `500` 响应里，但服务实际回 `503`；v2 明确归到 `503`（`UpstreamUnavailable` / `ServiceUnavailable` 响应组件）。

## 7. v1 → v2 变更清单

**Breaking（客户端可观察）**

1. 认证引入角色与作用域：任意有效 token 在写端点可能得到 `403 forbidden`；`/auth/*` 为新增面。
2. `KbState` 新增 `provisioning`、`deleting`（旧客户端 `switch(state)` 必须补分支）。
3. `KbDescriptor` 新增必填 `index_type`、`doc_count`，`schema_version` 升 `"2"`。
4. 错误码新增 4 个。
5. v1 的「只读契约」承诺被替换：现在有写端点，且**不并存 v1**。

**修正/澄清**

- `upstream_unavailable` 文档状态从 `500` 修正为 `503`。
- `ErrorObject`、`OntologyClassDefinition`、`OntologyPropertyDefinition` 从内联提升为有名 schema（仅 `$ref` 目标变化，线上 JSON 不变）。
- `SearchInclude.vectors` 的说明明确「当前传 `true` 会被 `400` 拒绝」（与实现一致）。

**沿用不变**

- 7 个 v1 端点的路径、请求/响应字段与语义（含 `ETag`/`304`、`version`、`expected_version`、分数不可跨库比较、`include.vectors`/`filters.metadata` 被拒）。
- `404` 代替 `403` 的作用域隐藏语义（现在还多了 `403` 只用于「作用域内角色不足」）。
- 统一错误信封与 `Retry-After` 只给 transient 码的约定。

**版本策略**

- `info.version`（`2.0.0`）是 API 版本，只在破坏性变更时动；v2 原地替换 v1，不加路径前缀。
- `KbDescriptor.schema_version: "2"` 是描述对象 schema 版本；后续只做加法，未知字段必须忽略。
- 枚举（`KbState`、`FileStatus`、`ErrorObject.code`）后续可增员：客户端遇未知值不崩、不盲目重试。

## 8. 实现要点（实现另派）

本轮**未改** `libs/ktem/ktem/api/` 任何代码；以下是把 v2 落地的施工图。

### 8.1 代码落点

| 文件                                | 要改什么                                                                                                                                                                 |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `libs/ktem/ktem/api/schema.py`      | 按 v2 `components.schemas` 增补 13 个 schema、更新 4 处枚举/必填（`KbState`、`ErrorObject._ERROR_CODES`、`KbDescriptor` 的 `index_type`/`doc_count`、`KbSummary.state`） |
| `libs/ktem/ktem/api/errors.py`      | 加 4 个错误码与状态映射（403/409/413/415）；`RETRYABLE_CODES` 保持 3 个                                                                                                  |
| `libs/ktem/ktem/api/config.py`      | 新环境变量（建议）：`GROVE_MAX_UPLOAD_BYTES`（默认如 50 MiB）、token/文件存储路径（复用 `GROVE_INDEX_DB` 同库）                                                          |
| `libs/ktem/ktem/api/index_store.py` | token 表、文件表的读写；kb 状态标记读写；`doc_count` 查询；ontology 版本历史读写                                                                                         |
| `libs/ktem/ktem/api/descriptor.py`  | `state` 计算加 `deleting`/`provisioning` 优先级；输出 `index_type`、`doc_count`；`schema_version` → `"2"`                                                                |
| `libs/ktem/ktem/api/service.py`     | 新增 14 个 operation 的行为：token 签发/列表/吊销、kb CRUD、文件上传/列表/状态/删除、本体写入；状态门禁集中实现                                                          |
| `libs/ktem/ktem/api/server.py`      | 新增路由 + 鉴权中间件升级（解析 token → 身份；路由声明所需角色；kb 作用域检查先于角色检查）；`/openapi.json` 直接服务新 yaml                                             |
| `scripts/check_grove_api_schema.py` | 已改好：结构校验 + parity 报告；实现追平后无需再改脚本本身                                                                                                               |

### 8.2 持久化：表与键

**现有表 `ktem__index`（复用，加 config 键）**

- 继续用 `grove_rebuilding*`、`grove_kb_version` + `grove_kb_version_digest`、`grove_created_at`/`grove_updated_at`、`grove_description`。
- 新增建议键：`grove_provisioning`（bool）、`grove_provisioning_reason`、`grove_provisioning_retry_after`、`grove_deleting`（bool）、`grove_deleting_since`、`grove_index_type`（`semantica`/`collection`）。
- 本体历史：现在只有当前 `obie_ontology` + `obie_ontology_updated_at`。v2 需存版本历史：建议 `grove_ontology_versions`（JSON 数组：`{version_id, version_label, created_at, source, document}`）与 `grove_ontology_current_version_id`；`obie_ontology` 仍指向现行版本以保 UI/抽取兼容。**所有写操作都在 `BEGIN IMMEDIATE` 事务内读-改-写**（沿用 `write_index_config` 的模式）。
- 创建 kb：插入 `ktem__index` 行（`name`、`index_type` 用既有 `ktem.index.file.semantica.SemanticaFileIndex` / `ktem.index.file.FileIndex` 全路径）、写 `grove_created_at`、`grove_provisioning=true`；后台任务完成分配后清 `grove_provisioning`。
- 删除 kb：置 `grove_deleting=true`；后台任务清文件记录、删向量 collection、删图、删 `ktem__index` 行；行消失即 `404`。
- 权限：只有 API 服务进程的写路径改这些键；读取保持现有只读打开方式。

**新表 `grove__api_tokens`（与 `ktem__index` 同库）**

| 列           | 说明                                                                  |
| ------------ | --------------------------------------------------------------------- |
| `token_id`   | PK，`tok_` + 随机                                                     |
| `name`       | 标签，可重复                                                          |
| `role`       | `reader`/`writer`/`admin`                                             |
| `kb_ids`     | JSON 数组或 `NULL`（`NULL` = 全部）                                   |
| `token_hash` | 明文的 `sha256`（hex）；**不存明文**，比较用 `secrets.compare_digest` |
| `created_at` | 时间戳                                                                |

- 查 token：对来 token 求 hash → 按 `token_hash` 查行；bootstrap 用 `compare_digest` 比 `GROVE_API_KEY`。
- 吊销 = 删行（或 `revoked_at`，二选一；契约表现一致：立即 `401`）。
- 权限：仅 `server.py` 的 token 管理端点与鉴权中间件读写；`whoami` 只读当前身份。

**新表 `grove__files`（与 `ktem__index` 同库）**

| 列                                         | 说明                                  |
| ------------------------------------------ | ------------------------------------- |
| `file_id`                                  | PK（UUID 或随机）                     |
| `kb_id`                                    | 所属 kb                               |
| `file_name`                                | 原始文件名                            |
| `content_type`                             | 上传声明的 media type，可空           |
| `size_bytes`                               | 字节数                                |
| `status`                                   | `pending`/`indexing`/`ready`/`failed` |
| `status_reason`                            | 失败原因（其余为 NULL）               |
| `chunk_count`                              | 可检索块数（ready 后填）              |
| `created_at` / `updated_at` / `indexed_at` | 时间戳                                |

- `doc_count` = `SELECT COUNT(*) FROM grove__files WHERE kb_id = ?`。
- 文件原文/分块仍归 kotaemon 既有 source/index 表（`index__{id}__source` 等）与向量/图腿；`grove__files` 是 API 侧的元数据与状态机，避免直接耦合 UI 表结构。
- 权限：上传/删除（writer+）走写事务；列表/状态（reader+）只读；worker 只更新 `status*`/`chunk_count`/`indexed_at`。
- **实现补充（Stage 3）**：`grove__files` 在首次上传或首次读时按需建表；`doc_count` 已切到它的
  `COUNT(*)`。既有文档（例如 kb2 的 5 篇演示文档、UI 导入）在 API 启动和首次查询某 kb 时从
  `index__{kb}__source` 回填缺失行（`file_id`/`file_name`/`size` 取 source，`status=ready`，
  `chunk_count` 取该文件的可检索块数：`index__{kb}__index` 里 `relation_type='vector'` 的去重
  `target_id` 数，没有向量行时回退 `relation_type='document'`；每个 chunk 有一条 document 行和
  一条 vector 行，不能两者合计），按 `file_id` 去重、不重复插入；
  `scripts/grove_seed_demo.py` 保持原样，不写 `grove__files`。上传原文暂存在
  `<filestorage>/index_{kb_id}/uploads/{file_id}/{file_name}`，由 worker/删除清理；真实索引器复用
  `SemanticaFileIndex`/`FileIndex` 与既有 pipeline，runner 可注入便于单测。

### 8.3 权限与路由

- 鉴权中间件：解析 `Authorization: Bearer` → 身份对象 `{token_id, name, role, kb_ids, bootstrap}`；解析失败 → `401`。
- 每个路由声明最低角色（`reader`/`writer`/`admin`）；带 `{kb_id}` 的路由按 §3.3 顺序执行「作用域 404 → 角色 403 → 资源/状态」。
- `POST /kbs` 与 `/auth/tokens*` 增加 `unscoped_admin` 断言。
- `GET /kbs` 过滤 `kb_id ∈ scope`；`GET /auth/whoami` 对所有角色开放。
- 现有 `test_grove_api.py` 与 `scripts/grove_selftest.py` 要补：403/404 顺序（scoped reader 越界写 → 404）、`kb_ids: null` vs 显式数组、吊销后 401、bootstrap 不可吊销（409）、whoami 两种形态。

### 8.4 异步 worker（建议方案）

仓库当前没有任务队列，建议在 API 进程内起单 worker 线程（或独立子命令），DB 即队列：

1. `POST /files`：校验 kb 状态 → 校验 413/415 → 落原文 + `grove__files` 行（`pending`）→ 202。
2. worker 循环：`UPDATE grove__files SET status='indexing' WHERE file_id=? AND status='pending'` 原子领取 → 调既有 `SemanticaFileIndex` 索引流水线（loader → chunk → embedding → 写向量腿/图腿/源表）→ 成功置 `ready` + `chunk_count` + `indexed_at`，失败置 `failed` + `status_reason`。
3. 进程重启恢复：**实现选择把残留 `indexing` 行改回 `pending` 重试**（首次 worker pass 执行；重跑前清理可能残留的腿，索引失败才置 `failed`）；`pending` 继续消费。
4. 同 kb 串行：per-kb 锁（`KbWorker` 内按 kb 的 `threading.Lock`，单个 worker 线程本身也顺序处理文件队列），避免并发写同一向量集合/图。
5. kb 建档/拆除同理：`grove_provisioning` / `grove_deleting` 标记由 worker 清除；删除任务幂等可重入。

### 8.5 上传与本体写入要点

- **413**：流式读取 multipart，超过 `GROVE_MAX_UPLOAD_BYTES` 立即回 `413`（`details.max_bytes`），不落盘。
- **415**：以 part 的 Content-Type + 文件名后缀对照 loader 白名单；不支持的类型在落库前拒绝（`details.content_type`）。白名单与既有 loader 能力对齐（PDF/Office/Markdown/文本/HTML 等），具体清单在实现里从 `ktem` loader 派生，不写死在契约里。
- **`PUT /ontology`**：body 用 `OntologyDocument` 校验（`additionalProperties: true` 保留扩展字段）；校验失败 → 400 + `details` 指字段；通过后追加版本（`source: "imported"`，`version_label = document.version ?? null`），推进 `kb_version`/`ETag`，返回 201 + `Location`/`ETag`。`If-Match` 与 `GET /kbs/{kb_id}` 的 `ETag` 比对，不符 → `409 kb_version_stale`。
- **`PATCH /kbs`**：允许改名/改描述；`name` 唯一性检查与 `POST /kbs` 共用（含 `deleting`），冲突 → `409 conflict`。

### 8.6 校验与门禁（当前状态）

- `python -c "yaml.safe_load(open('grove-openapi.yaml'))"` 通过；`pre-commit run --all-files` 通过。
- `scripts/check_grove_api_schema.py --structure-only` → `PASS`（42 schemas、21 operations；`$ref` 全解析、operationId 唯一、示例逐条过 Draft 2020-12 校验）。
- 完整比对（默认模式）**当前退出码 1，属预期**：`spec structure: PASS`，`schema parity: PENDING/FAIL — 33 differences（13 schemas、12 operations 尚未实现）`。待实现对照表：
  - schema.py 缺 13 个 schema：`CreateKbRequest`、`CreateTokenRequest`、`FileList`、`FileObject`、`FileStatus`、`FileUpload`、`KbDeletion`、`TokenIssued`、`TokenList`、`TokenRole`、`TokenSummary`、`UpdateKbRequest`、`WhoAmI`。
  - 未服务 12 个 operation：`GET /auth/whoami`、`POST/GET /auth/tokens`、`DELETE /auth/tokens/{token_id}`、`POST /kbs`、`PATCH/DELETE /kbs/{kb_id}`、`GET/POST /kbs/{kb_id}/files`、`GET/DELETE /kbs/{kb_id}/files/{file_id}`、`PUT /kbs/{kb_id}/ontology`。
  - 共享 schema 的 8 处差异：`KbState`/`KbSummary.state`/`KbDescriptor.state` 枚举 +2；`ErrorObject.code` 枚举 +4；`KbDescriptor` 必填 +2（`index_type`、`doc_count`）。
- 实现落地后，默认模式必须变为 `PASS`（退出码 0）；在此之前**不要**用 `--structure-only` 冒充 parity 通过。
