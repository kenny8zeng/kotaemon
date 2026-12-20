# Grove 应用接入指南（v2）

> **契约版本提示**：仓库内 [`grove-openapi.yaml`](../grove-openapi.yaml) 是 **v2** 契约
> （`info.version: 2.0.0`、`KbDescriptor.schema_version: "2"`、OpenAPI 3.1；共 21 个
> operation、15 个 path、42 个 schema）。v2 **原地替换 v1**：路径不变（仍是 `/kbs/...`，
> 没有 `/v1` 前缀，也不并存），新增角色化 token、知识库/文档写端点与本体写入。设计说明见
> [`docs/API_V2_DESIGN.md`](API_V2_DESIGN.md)；**字段与语义的最终权威是
> [`grove-openapi.yaml`](../grove-openapi.yaml)**（在线版是 API 入口的 `/openapi.json`）。

面向**应用项目组开发者**：把 Grove 知识库接进你自己的应用服务。看完即可动手。**Grove 不能
import**，只能走 HTTP（路径 A）或用 semantica 实例直连存储（路径 B）。

## 1. 概览：Grove 是什么

**Grove 是通用的本体知识库中间件**：文档上传/解析/分块、中文检索 + 重排、引文定位、
多用户多库隔离、管理控制台，以及一套可读可写的 HTTP API。**你的应用不用自己造一套知识库，
接进来即可。**

| 通常要自己造的                             | Grove 已有                                                                     |
| ------------------------------------------ | ------------------------------------------------------------------------------ |
| 文档上传、解析（PDF/Word/Excel/OCR）、分块 | ✅ 沿用 kotaemon 成熟 loader；v2 起可通过 API 上传、查看索引状态、删除         |
| 中文向量检索 + 重排 + 引文定位             | ✅ 实测 hit@5 0.85（API embedding + 重排）                                     |
| 多用户 / 多库隔离、权限                    | ✅ 索引级 + 行级隔离；API v2 支持角色（reader/writer/admin）与 `kb_ids` 作用域 |
| 管理控制台（上传、浏览、调试检索）         | ✅ Gradio，直接用                                                              |
| 本体定义与校验                             | ✅ 业务场景 → OWL 本体（可人工改）→ 校验/导出；v2 可通过 API 写入新版本        |
| 对外接口契约                               | ✅ OpenAPI 3.1（21 operation）+ 本指南                                         |

## 2. 两个入口，别搞混（最容易踩的坑）

| 地址                            | 是什么           | 谁用                         |
| ------------------------------- | ---------------- | ---------------------------- |
| `https://grove-console.example` | **控制台**（UI） | 人：上传文档、看引文、调检索 |
| `https://grove-api.example`     | **API**          | 程序                         |

（两个地址都是占位：每客户独立部署，实际值由部署方给，是配置不是常量。）

**两个入口相互独立**：把 `/kbs` 打到**控制台**域名会得到 **404**；它的 `/openapi.json` 返回的是
UI 自己的路径表（几十条 Web 路径，不是 Grove 的 v2 契约）。**写客户端只认 API 入口。**

## 3. 鉴权（v2）

```text
Authorization: Bearer <token>
```

除三个公开端点（`GET /health`、`GET /openapi.json`、`GET /docs`）外，所有端点都要 Bearer
token。缺 token / 格式错 / 未知 / 已吊销 → **`401 unauthorized`**。没有匿名读模式。

### 3.1 两类 token

- **bootstrap token**：部署环境变量 `GROVE_API_KEY`。它是部署级 **admin**，`GET /auth/whoami`
  返回 `token_id: "bootstrap"`、`name: "GROVE_API_KEY"`、`role: "admin"`、`kb_ids: null`、
  `bootstrap: true`。若部署设置了 `GROVE_KB_IDS`，bootstrap 的 `kb_ids` 就是该列表，于是它是
  **scoped admin**，不再是 unscoped admin（不能建库/管理 token）。它不出现在 `GET /auth/tokens`，
  也不能通过 API 吊销（`DELETE /auth/tokens/bootstrap` → `409 conflict`，`details.reason = "bootstrap_token"`）；轮换方式 = 改环境变量并重启。
- **管理型 token**：由 unscoped admin 调 `POST /auth/tokens` 签发，带 `name`、`role`
  （`reader` / `writer` / `admin`）和可选 `kb_ids` 作用域。Grove 只存哈希，**明文只在 201 响应的
  `token` 字段出现一次**；丢了只能吊销后重签。吊销即时生效，不可恢复。

### 3.2 角色与作用域

角色层级：`reader` ⊂ `writer` ⊂ `admin`。

| 能力                                                            | reader | writer | admin |
| --------------------------------------------------------------- | :----: | :----: | :---: |
| `GET /kbs`、`GET /kbs/{kb_id}`、`GET /auth/whoami`              |   ✅   |   ✅   |  ✅   |
| `POST .../search`、`POST .../chat`                              |   ✅   |   ✅   |  ✅   |
| 文件列表 / 单文件状态；本体版本列表 / 导出                      |   ✅   |   ✅   |  ✅   |
| `POST .../files`、`DELETE .../files/{file_id}`                  |   ❌   |   ✅   |  ✅   |
| `PATCH /kbs/{kb_id}`、`DELETE /kbs/{kb_id}`、`PUT .../ontology` |   ❌   |   ❌   |  ✅   |
| `POST /kbs`                                                     |   ❌   |   ❌   | ✅\*  |
| `POST/GET /auth/tokens`、`DELETE /auth/tokens/{token_id}`       |   ❌   |   ❌   | ✅\*  |

\* 要求 **unscoped admin**：`role == "admin"` 且 `kb_ids == null`。作用域受限的 admin 调
`POST /kbs` 或任何 `/auth/tokens` 端点 → `403 forbidden`，`details.reason = "unscoped_admin_required"`（受限 admin 若能创建库或签发 token，就能绕过自己的作用域）。

`kb_ids` 是 token 的作用域：`null` 表示本部署的全部知识库（含以后新建的）；显式数组表示仅这些
id（创建 token 时要求非空且每个 id 已存在，否则 `400 invalid_request`）。

### 3.3 判定顺序（必须按此实现，防探测）

1. **认证**：缺失 / 格式错 / 未知 / 已吊销 → `401 unauthorized`。
2. **作用域**（仅带 `{kb_id}` 的路由）：`kb_ids != null` 且 `kb_id ∉ kb_ids` →
   `404 not_found`（**永远不是 403**）。
3. **角色**：作用域内但角色不足 → `403 forbidden`。
4. **资源与状态**：不存在 → `404 not_found`（与作用域外同一文案/形状，不带 `kb_id`）；
   状态不允许 → `503` / `409` / `404`（见 §10）。

关键点：**作用域先于角色**。否则 scoped reader 对作用域外 `kb_id` 的写操作会拿到 403，泄露
「这个库存在」。`GET /kbs` 恰好返回 token 作用域内的全部知识库（`kb_ids: null` 时为全部，含
`provisioning` / `deleting`）。

### 3.4 认证端点

| 端点                             | 最低角色       | 说明                                                                                  |
| -------------------------------- | -------------- | ------------------------------------------------------------------------------------- |
| `GET /auth/whoami`               | 任意有效 token | 返回 `{token_id, name, role, kb_ids, bootstrap}`                                      |
| `POST /auth/tokens`              | unscoped admin | 签发 token；`201` 返回 `TokenIssued`（含明文 `token`，仅此一次）                      |
| `GET /auth/tokens`               | unscoped admin | 管理型 token 元数据列表（新 → 旧，游标分页）；**不含明文也不含 hash**；不含 bootstrap |
| `DELETE /auth/tokens/{token_id}` | unscoped admin | 吊销；`204` 无 body；可吊销正在调用自己的 token；`bootstrap` → `409`；未知 id → `404` |

```bash
BASE=https://grove-api.example
ADMIN=<unscoped-admin-token>   # 部署方给，勿写进仓库；bootstrap 也是 unscoped admin

# 我是谁 / 能做什么
curl -s "$BASE/auth/whoami" -H "Authorization: Bearer $ADMIN"

# 给应用签发一把只读、限定 kb 2 的 token（明文只在这次响应里）
curl -s -X POST "$BASE/auth/tokens" -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' \
  -d '{"name":"my-app-reader","role":"reader","kb_ids":["2"]}'

# 列表（核对后记得吊销多余/过期的）
curl -s "$BASE/auth/tokens" -H "Authorization: Bearer $ADMIN"
curl -s -X DELETE "$BASE/auth/tokens/<token_id>" -H "Authorization: Bearer $ADMIN"
```

`POST /auth/tokens` 响应示例：

```json
{
  "token_id": "tok_7f2a11",
  "name": "my-app-reader",
  "role": "reader",
  "kb_ids": ["2"],
  "created_at": "2026-01-01T00:00:00+00:00",
  "token": "<plaintext-token>"
}
```

`GET /auth/whoami` 响应示例（bootstrap，未设 `GROVE_KB_IDS`）：

```json
{
  "token_id": "bootstrap",
  "name": "GROVE_API_KEY",
  "role": "admin",
  "kb_ids": null,
  "bootstrap": true
}
```

## 4. 端点表（v2 全量 21 个 operation）

| 端点                                              | 作用                              | 最低角色       | 异步 / 幂等 / 备注                                                                                      |
| ------------------------------------------------- | --------------------------------- | -------------- | ------------------------------------------------------------------------------------------------------- |
| `GET /health`                                     | 存活 + 各依赖状态                 | 免 token       | 部署级信号；**不能**判断某个库能不能用（看 `KbDescriptor.state`）                                       |
| `GET /openapi.json`                               | 契约原文（OpenAPI 3.1）           | 免 token       | 本部署实际服务的契约                                                                                    |
| `GET /docs`                                       | Swagger UI                        | 免 token       | 需浏览器能访问 CDN                                                                                      |
| `GET /auth/whoami`                                | 当前 token 身份                   | reader+        | 只读、幂等                                                                                              |
| `POST /auth/tokens`                               | 签发 token                        | unscoped admin | `201`；**非幂等**（重发会多签一把）                                                                     |
| `GET /auth/tokens`                                | 列出管理型 token                  | unscoped admin | 游标分页、新 → 旧                                                                                       |
| `DELETE /auth/tokens/{token_id}`                  | 吊销 token                        | unscoped admin | `204`；即时生效；`bootstrap` → `409 conflict`                                                           |
| `GET /kbs`                                        | 按 token 作用域列库               | reader+        | 游标分页（`limit` 1–200，默认 50）；`state` 过滤；含 `provisioning`/`deleting`                          |
| `POST /kbs`                                       | 创建知识库                        | unscoped admin | `201` + `Location`/`Retry-After`；**异步**（`provisioning`）；**非幂等**；重名 `409`                    |
| `GET /kbs/{kb_id}`                                | 描述对象（`KbDescriptor`）        | reader+        | `ETag` + `If-None-Match` → `304`；`version` 是计数器                                                    |
| `PATCH /kbs/{kb_id}`                              | 改名 / 改描述                     | admin          | `200` + `ETag`；`expected_version` 不符 → `409 kb_version_stale`；重名 → `409 conflict`                 |
| `DELETE /kbs/{kb_id}`                             | 删除知识库                        | admin          | `202` + `Location`/`Retry-After`；**异步**（`deleting`）；已 `deleting` 再删仍 `202`                    |
| `GET /kbs/{kb_id}/files`                          | 文档列表（`FileList`）            | reader+        | 游标分页、旧 → 新；`deleting` 的库回 `404`                                                              |
| `POST /kbs/{kb_id}/files`                         | 上传文档（`multipart/form-data`） | writer+        | `202` + `Location`/`Retry-After`；**异步索引**（`pending` → `indexing` → `ready`/`failed`）；**非幂等** |
| `GET /kbs/{kb_id}/files/{file_id}`                | 单文件索引状态（`FileObject`）    | reader+        | `status` / `status_reason` / `chunk_count` 轮询对象                                                     |
| `DELETE /kbs/{kb_id}/files/{file_id}`             | 同步删除文档                      | writer+        | `204`，无 body；清 source/docstore/向量/图腿；重复删 `404`（视为已删）                                  |
| `PUT /kbs/{kb_id}/ontology`                       | 写入本体（追加为新版本）          | admin          | `201` + `Location`/`ETag`；`If-Match` 不符 → `409 kb_version_stale`；仅改定义，不重抽                   |
| `GET /kbs/{kb_id}/ontology/versions`              | 本体版本列表                      | reader+        | 新 → 旧；游标分页；`is_current` 标记现行版本                                                            |
| `GET /kbs/{kb_id}/ontology/versions/{version_id}` | 本体定义（`format=`）             | reader+        | `version_id` 可为 `current`；默认 `turtle`；不可用格式 → `406`                                          |
| `POST /kbs/{kb_id}/search`                        | 检索 → `RetrievedChunk` 列表      | reader+        | 只读、幂等；`expected_version` 可做乐观锁；分数不可跨库比较                                             |
| `POST /kbs/{kb_id}/chat`                          | 检索 + 生成 + 引文                | reader+        | 只读、幂等；同步单轮；超时按 ≥120s 设；`grounded` / `degraded` 看响应                                   |

## 5. 快速上手（5 分钟）

跟部署方要 **origin** 和 **token**（只读场景要 reader token；管理库/文档/本体要对应
writer/admin 角色）。走路径 B 还要另拿向量/图存储的**存储凭证**——另一套密钥，描述对象只告诉你
要不要（`access.credential`），不发值。

```bash
# 两个入口不要混：控制台（给人）与 API（给程序）是两个独立入口。
export GROVE_API_BASE=https://grove-api.example   # 部署方给，注意是 API 入口
export GROVE_API_KEY=<token>                      # 部署方给；bootstrap 是 admin，应用侧建议用 scoped token

# 0) 先看这个 token 的角色与作用域
curl -s "$GROVE_API_BASE/auth/whoami" -H "Authorization: Bearer $GROVE_API_KEY"

# 1) 这个 token 能用哪些库；items[].kb_id 是后面所有请求的 id
curl -s "$GROVE_API_BASE/kbs" -H "Authorization: Bearer $GROVE_API_KEY"

# 2) 描述对象；把上次响应的 ETag 放进 If-None-Match，没变就是 304 且无 body
curl -s -i "$GROVE_API_BASE/kbs/2" -H "Authorization: Bearer $GROVE_API_KEY" \
    -H 'If-None-Match: W/"kb-2-v7-9f3a1c"'

# 3) 检索：query 是纯文本，向量由 Grove 自己算
curl -s -X POST "$GROVE_API_BASE/kbs/2/search" -H "Authorization: Bearer $GROVE_API_KEY" \
    -H 'Content-Type: application/json' \
    -d '{"query":"退货的运费由谁承担？","top_k":5}'
```

```python
import os, requests

BASE = os.environ["GROVE_API_BASE"].rstrip("/")
HEADERS = {"Authorization": f"Bearer {os.environ['GROVE_API_KEY']}"}
kb_id = requests.get(f"{BASE}/kbs", headers=HEADERS, timeout=10).json()["items"][0]["kb_id"]

resp = requests.get(f"{BASE}/kbs/{kb_id}", headers=HEADERS, timeout=10)
resp.raise_for_status()
descriptor = resp.json()                # 缓存它；resp.headers["ETag"] 用于条件请求

hits = requests.post(f"{BASE}/kbs/{kb_id}/search", timeout=60,
                     headers={**HEADERS, "Content-Type": "application/json"},
                     json={"query": "退货的运费由谁承担？", "top_k": 5}).json()
for hit in hits["results"]:
    print(hit["rank"], round(hit["score"], 3), hit["file_name"], hit["text"][:40])
```

你会用到的描述字段：`schema_version`（v2 是 `"2"`）、`state` / `state_reason`、
`index_type`（`semantica` / `collection`）、`doc_count`；`embedding.model`（路径 B 必须照它
embed）；`vectors.{backend,endpoint,collection,dimension,distance,point_count}`；
`graph.{enabled,backend,endpoint,graph_name,node_label}`；
`ontology.{enabled,current_version_id,version_label,formats,definition_url,class_count,property_count}`；
`retrieval.{modes,default_mode,default_top_k,max_top_k,max_query_length,rerank,supported_filters}`；
`access.{direct_access_allowed,granted_legs,credential}`。`collection` / `graph_name` 是**物理名，
不能由 `kb_id` 推导**，照抄。

## 6. 知识库管理（POST / PATCH / DELETE）

### 6.1 `state` 与描述对象（v2 新增字段）

`KbDescriptor` 在 v2 中新增必填字段：

- `schema_version: "2"`。
- `index_type`：`semantica`（向量 + 图 + 本体）或 `collection`（纯文件集合，只有向量腿，无图无
  本体）；创建后**不可变**。
- `doc_count`：该库文档总数（`pending`/`indexing`/`ready`/`failed` 全算），等于
  `GET /kbs/{kb_id}/files` 可翻页的总条数；空库为 0。

`state` 枚举扩为 6 个：`provisioning` / `ready` / `rebuilding` / `migration_pending` /
`degraded` / `deleting`（详见 §10 状态机）。`degraded` 的 `state_reason` 说明原因（人读，
不要解析）。

### 6.2 创建：`POST /kbs`

```bash
curl -s -i -X POST "$GROVE_API_BASE/kbs" \
  -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"name":"my-kb","description":"optional","index_type":"semantica"}'
```

- 只有 **unscoped admin** 可调用；成功 `201` 返回 `KbDescriptor`，`state` 为 `provisioning`
  （快时可能已直接 `ready`），并带 `Location: /kbs/{kb_id}` 与 `Retry-After`。
- **异步**：轮询 `GET /kbs/{kb_id}` 直到 `state` 离开 `provisioning`。`ready` 是成功；
  `degraded` 表示 setup 完成但尚未完全可用（`state_reason` 给出原因）：空库还没有向量腿就是
  正常的一种 `degraded`，可直接上传第一篇（见 §7.4）；其他 `degraded` 需按 `state_reason`
  检查或删除。
- 新库完成 provisioning 后、尚无第一篇文档时通常处于 `degraded`、`vectors: null`
  （`state_reason` 类似「vector leg not found ...」）；这是正常的空库状态，仍然可以上传第一篇
  文档（见 §7.4）。
- 名字在部署内唯一（包含仍在 `deleting` 的库）：重名 `409 conflict`，`details.field = "name"`、`details.reason = "name_taken"`。**非幂等**：超时后不要盲目重发，先 `GET /kbs` 按
  `name` 核对。
- `index_type` 省略时默认 `semantica`。

### 6.3 描述对象与缓存：`GET /kbs/{kb_id}`

- 响应带 `ETag` 和 `Cache-Control`；带 `If-None-Match: <ETag>` 没变时回 `304`（一次往返、
  无 body）。
- `version` 是计数器：描述内容变了才 +1；`etag` 由它派生。缓存描述对象并分钟级轮询；
  `/search`、`/chat` 响应里的 `kb_version` 与缓存的 `version` 不同时立刻重拉。
- `state = deleting` 时该端点仍回 `200`（可看到 `state: deleting`），直到拆除完成后变成
  `404` —— **`404` 是删除完成的信号**。

### 6.4 改名 / 改描述：`PATCH /kbs/{kb_id}`

```bash
curl -s -X PATCH "$GROVE_API_BASE/kbs/3" \
  -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"name":"my-kb-renamed","expected_version":4}'
```

- 需要 `admin`（库在作用域内）；`body` 至少给 `name` 或 `description` 之一，否则
  `400 invalid_request`。`description: null` 清空描述，省略 `description` 保持不变。
- 只改元数据，不动内容、坐标与 `index_type`；成功 `200` 返回更新后的 `KbDescriptor`（带新
  `ETag`），`version` +1。
- 带 `expected_version` 时做乐观锁：与当前 `version` 不符 → `409 kb_version_stale`，不做任何
  修改；重拉描述对象后重试一次。
- 目标名字与其他库（含 `deleting`）冲突 → `409 conflict`（`name_taken`）。
- 除 `deleting`（该状态回 `404`）外，任何状态都允许 PATCH。

### 6.5 删除：`DELETE /kbs/{kb_id}`

```bash
curl -s -i -X DELETE "$GROVE_API_BASE/kbs/3" -H "Authorization: Bearer $ADMIN"
# 202 {"kb_id":"3","state":"deleting"} + Location: /kbs/3 + Retry-After
curl -s -i "$GROVE_API_BASE/kbs/3" -H "Authorization: Bearer $ADMIN"   # 直到 404
```

- 需要 `admin`（库在作用域内）；`202` 返回 `KbDeletion`（永远带 `state: "deleting"`），带
  `Location` 与 `Retry-After`。
- 后台异步拆除文档、向量、图与索引行。`GET /kbs/{kb_id}` 在拆除期间仍回 `200` +
  `state: "deleting"`，完成后 `404 not_found`（**这是完成信号**）。
- `deleting` 期间：检索、文件端点、`PATCH`、`PUT ontology`、本体读都回 `404 not_found`；
  `GET /kbs` 仍会列出（直到行消失）。
- **天然幂等**：已 `deleting` 再删 → 同样 `202`；不存在/作用域外 → `404`。

## 7. 文档管理（`/kbs/{kb_id}/files`）

### 7.1 列表：`GET /kbs/{kb_id}/files`

- `reader+`；游标分页（`limit` 1–200，默认 50），按创建顺序旧 → 新；响应 `FileList`
  `{kb_id, items: [FileObject], next_cursor}`。
- 除 `deleting`（`404`）外任何状态可读；`provisioning` 时列表为空。
- 等某个上传结果时轮询单文件端点，不要轮询列表。

### 7.2 上传：`POST /kbs/{kb_id}/files`

`multipart/form-data`，只有一个必填的 `file` part（part 的 filename 成为 `file_name`，part 的
`Content-Type` 成为 `content_type`）。

```bash
curl -s -i -X POST "$GROVE_API_BASE/kbs/3/files" \
  -H "Authorization: Bearer $WRITER_OR_ADMIN" \
  -F "file=@scripts/sample_docs/01-return-refund-policy.md;type=text/markdown"
# 202 FileObject(status=pending) + Location: /kbs/3/files/<file_id> + Retry-After
```

- 需要 `writer+`；成功 `202`，body 是 `FileObject`，`status: "pending"`，带 `Location`（轮询
  路径）与 `Retry-After`。
- **异步索引**：`pending` → `indexing` → `ready` | `failed`，轮询
  `GET /kbs/{kb_id}/files/{file_id}`；`status` 是唯一权威进度信号（没有 job id / 取消端点）。
- **非幂等**：重传同名/同字节会产生第二个独立 `file_id`（不做去重）；超时后先 `GET /kbs/{kb_id}/files` 按 `file_name` 核对再决定是否重传。
- 生命周期门禁：`provisioning` / `rebuilding` / `migration_pending` → `503`；`deleting` →
  `404`；**空库（`degraded` 且无向量）允许上传第一篇**（`202`，见 §7.4）；`degraded` 有向量时
  也允许。
- 上传大小上限由部署的 `GROVE_MAX_UPLOAD_BYTES` 决定（默认 50 MiB = 52428800 字节）：超限
  `413 payload_too_large`（`details.max_bytes`），在落盘前拒绝，不产生文件记录。
- 文档类型对照部署 loader 白名单（按文件名后缀 + part 的 `Content-Type`）：不支持的类型
  `415 unsupported_media_type`（`details.content_type`），在落库前拒绝，不会「先接受后索引
  失败」。常见白名单见 [`grove.example.env`](../grove.example.env) 与部署的 loader；以实际响应
  为准。

### 7.3 单文件状态与删除

- `GET /kbs/{kb_id}/files/{file_id}`（`reader+`）：返回 `FileObject`：

  | 字段                                                    | 说明                                             |
  | ------------------------------------------------------- | ------------------------------------------------ |
  | `file_id` / `file_name` / `content_type` / `size_bytes` | 文档标识、原始文件名、声明的 media type、字节数  |
  | `status`                                                | `pending` / `indexing` / `ready` / `failed`      |
  | `status_reason`                                         | `failed` 时的人读原因（不要解析）；其余为 `null` |
  | `chunk_count`                                           | `ready` 后为可检索块数；其余为 0                 |
  | `created_at` / `updated_at` / `indexed_at`              | 时间戳；`indexed_at` 仅在 `ready` 后非空         |

  `failed` 是**该次上传的终态**：删除该文件后重新上传才会重试（不会自动重试）。文件或库不存在、
  不在作用域、库正在 `deleting` 都回 `404 not_found`（不可区分）。

- `DELETE /kbs/{kb_id}/files/{file_id}`（`writer+`）：**同步**语义，`204` 无 body 表示文档和它
  索引出的 chunks/向量/图节点都已清除；`pending`/`indexing` 中删除即取消。已删再删回 `404`，
  客户端把 DELETE 的 `404` 当作「已达成」。`rebuilding` → `503 kb_rebuilding`；
  `provisioning`/`migration_pending` → `503 kb_not_ready`；`deleting` → `404`；`degraded`（含空库、有向量时）允许。

### 7.4 空库上传第一篇（重要）

新建知识库完成 provisioning 后还没有向量腿：`state: "degraded"`、`vectors: null`。此时：

- `POST /kbs/{kb_id}/files`（以及 `DELETE .../files/{file_id}`）**允许**（`202`，`status: pending`）——否则新库永远无法灌入第一篇文档。
- 检索/问答在 `vectors.point_count == 0`（或 `vectors: null`）时仍回 `503 kb_not_ready`。
- 本体写入仍要求 `state == "ready"`（`degraded` 回 `503 kb_not_ready`）。
- 第一篇文档索引完成（`status: ready`、`chunk_count > 0`）后，向量腿/图腿就绪，库通常转为
  `state: "ready"`；之后可正常检索、写本体。

## 8. 本体（ontology）

本体是知识库的一部分；描述对象里的 `ontology` 只是**引用**（`current_version_id`、
`version_label`、`definition_url`、`formats`、`class_count`、`property_count`、
`updated_at`），本体正文从版本端点取。

### 8.1 读版本

```bash
# 版本列表：新 → 旧；每条 summary 含 version_id / version_label / created_at /
# is_current / class_count / property_count / source
curl -s "$BASE/kbs/2/ontology/versions" -H "Authorization: Bearer $KEY"

# 取当前版本（默认 turtle）；version_id 也可以写 current
curl -s "$BASE/kbs/2/ontology/versions/current" -H "Authorization: Bearer $KEY"
curl -s "$BASE/kbs/2/ontology/versions/current?format=json" -H "Authorization: Bearer $KEY"
```

- `reader+`；游标分页（`limit`/`cursor`），新 → 旧。`version_id` 可用字面量 `current`。
  查询不存在的版本/知识库、或库正在 `deleting` → `404`。库还没有本体时列表返回空页，取定义
  `404`。
- `format` 默认 `turtle`；`json` 是 Grove 存储/抽取消费的表单，`rdfxml`/`json-ld` 在 rdflib
  可用时提供。**`turtle` / `json` 总是可用**；`rdfxml`/`json-ld` 在可选组件缺失时不可用
  （先看描述对象的 `ontology.formats`，别写死），请求不可用格式回 `406`（`code` 仍是
  `invalid_request`）。
- `source` 取值：`generated`（业务场景生成）、`edited`（控制台人工改）、`imported`（通过
  `PUT /kbs/{kb_id}/ontology` 或控制台粘贴/上传整份导入）。

### 8.2 写入：`PUT /kbs/{kb_id}/ontology`

```bash
ETAG=$(curl -s -i "$BASE/kbs/3" -H "Authorization: Bearer $ADMIN" | awk -F': ' 'tolower($1)=="etag"{print $2}' | tr -d '\r')
curl -s -i -X PUT "$BASE/kbs/3/ontology" \
  -H "Authorization: Bearer $ADMIN" \
  -H "If-Match: $ETAG" \
  -H 'Content-Type: application/json' \
  -d '{
    "name": "after-sales",
    "base_uri": "https://grove.example.org/ontology/aftersales/",
    "version": "2026-01-01",
    "classes": [{"name": "Policy", "label": "政策"}],
    "properties": [{"name": "appliesTo", "domain": ["Policy"], "range": ["Product"]}]
  }'
# 201 OntologyVersionSummary + Location: /kbs/3/ontology/versions/<ov_id> + ETag
```

- 需要 `admin`（库在作用域内）。body 是 `OntologyDocument`
  （`name` / `base_uri` / `classes` / `properties`，可选 `version`、`competency_questions`；
  未知字段保留）；形状不合法 → `400 invalid_request`（`details` 指字段），不写入。
- 追加新版本：`source: "imported"`，`version_label` 取自 body 的 `document.version`（可空），
  旧版本保持可读；并推进该库的 `version` / `ETag`。
- `If-Match` 传 `GET /kbs/{kb_id}` 的 `ETag` 做条件写：不匹配 → `409 kb_version_stale`，本体
  不变。
- 成功 `201` 返回 `OntologyVersionSummary`（`is_current: true`）+ `Location` + 新 `ETag`。
- **只改定义，不触发重新抽取**：已索引 chunks 不会被重抽；对新文档按新本体抽实体是操作员的重建
  动作，不在本契约内（也没有重建触发端点）。
- 状态门禁：仅 `state == "ready"` 允许；`rebuilding` → `503 kb_rebuilding`；`provisioning` /
  `migration_pending` / `degraded` → `503 kb_not_ready`；`deleting` → `404`。

## 9. 检索与问答

### 9.1 检索：`POST /kbs/{kb_id}/search`

```bash
curl -s -X POST "$BASE/kbs/2/search" \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"query":"退货运费由谁承担？","top_k":3}'
```

请求字段：`query`（纯文本，Grove 自己 embed）、`top_k`（默认 `retrieval.default_top_k`，上限
`retrieval.max_top_k`）、`mode`（`vector` / `vector_rerank`，必须在 `retrieval.modes` 内）、
`filters.file_ids`、`include.{text,metadata,vectors}`、`min_score`、`expected_version`。

响应 `SearchResponse`：`kb_id`、`kb_version`、`query`、`mode`、`reranked_by`（没重排时为
`null`）、`results[]`、`degraded`、`took_ms`。每条 `RetrievedChunk` 含
`chunk_id / rank / score / file_id / file_name / page_label / text / metadata / vector`
（`vector` 恒为 `null`：服务不回向量；`metadata` 在 `include.metadata=false` 时为 `null`）。

**分数与 `min_score`（做「证据够不够」判据时看这里）**

- 默认 `mode=vector_rerank`（向量召回 → 重排），`score` 是重排分（0~1）。
- 实测区分度：相关查询 top1 **0.99 量级**；无关查询 **≤0.0001**。
- 传 `"min_score": 0.5` → 相关查询返回 1–2 条、无关查询返回 **0 条**（能真正给空）；建议取
  ≈0.5。
- ⚠️ **阈值必须在本实例上标定**：换 embedding 模型、换向量后端或开关重排，刻度整体会变。
  实测 `mode=vector`（无重排）下 Qdrant cosine 分数被压缩在很窄的区间（约 0.57–0.69）、相关与
  无关高度重叠 —— **不要在 `mode=vector` 上靠 `min_score` 过滤**。契约原文也注了「only use a
  threshold calibrated against this knowledge base」。
- 想只走向量序：传 `"mode": "vector"`（可用值看描述对象的 `retrieval.modes`）。
- `score` 不可跨知识库、不可跨 `mode` 比较；看 `mode` 与 `reranked_by` 判断它是什么分。
- 支持的过滤：`filters.file_ids`（按文件）；`filters.metadata` **未实现**，用了 → `400`；
  `include.vectors=true` 不支持（服务不回向量）→ `400`。
- `degraded: true` 表示非关键组件被跳过（如重排器不可用、图腿不可用），结果仍可用、排序质量
  可能下降。
- 状态门禁：`provisioning` / `rebuilding` / `migration_pending` / 无向量 `degraded` → `503 kb_not_ready` 或 `503 kb_rebuilding`（带 `Retry-After`）；`deleting` → `404`。
  `expected_version` 不符 → `409 kb_version_stale`。

### 9.2 问答：`POST /kbs/{kb_id}/chat`

```bash
curl -s -X POST "$BASE/kbs/2/chat" \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"query":"退货运费由谁承担？","top_k":3}'
```

请求字段：`query`、`top_k`、`mode`、`filters`、`answer.{language,style}`（`style` 取
`concise`/`detailed`）、`include_context`（默认 `false`；`true` 时每条 citation 带完整
`text`）、`expected_version`。

响应 `ChatResponse`：

| 字段                                         | 说明                                                                                                                |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `answer`                                     | 回答文本；`grounded=false` 时是「知识库未覆盖该问题」的说明，**是正常答案不是错误**                                 |
| `citations[]`                                | 引到的证据（`index`/`chunk_id`/`file_id`/`file_name`/`page_label`/`score`/`quote`/`text`）；`grounded=false` 时为空 |
| `grounded`                                   | 回答是否由检索证据支持；`false` 表示知识库里没有覆盖该问题，别当成故障重试                                          |
| `degraded`                                   | 是否跳过了非关键组件（重排器/图腿不可用）；答案可用，置信度可能较低                                                 |
| `model`                                      | 回答模型标识（审计/成本归因），未配置时可为 `null`                                                                  |
| `kb_id` / `kb_version` / `query` / `took_ms` | 所属库、计算时的库版本、原问题、服务端耗时                                                                          |

- 这是**同步、单轮**调用；会话状态归调用方（把历史改写进问题，或自己用 `/search` 拼 prompt）。
- `/chat` 超时按 **≥120s** 设；超时算「结果未知」而不是失败（可能已计费，重试要权衡）。
- 该部署未配 `GROVE_CHAT_*` 时回 `503 upstream_unavailable`（`message` 点名缺哪些变量），
  `/search` 不受影响。
- 状态门禁与 `/search` 相同。

## 10. 状态机、异步 / 幂等与冲突

### 10.1 知识库 `state`（6 个）

| state               | 含义                                                          | 检索/问答                                                   | 文件上传/删除、本体写                                                    | PATCH / DELETE        | GET 描述对象        |
| ------------------- | ------------------------------------------------------------- | ----------------------------------------------------------- | ------------------------------------------------------------------------ | --------------------- | ------------------- |
| `provisioning`      | 已创建，正在分配存储/建索引行；`vectors` 可为 `null`          | `503 kb_not_ready`                                          | `503 kb_not_ready`                                                       | 允许 / `202`          | `200`               |
| `ready`             | 可用                                                          | 正常                                                        | 正常                                                                     | 允许 / `202`          | `200`               |
| `rebuilding`        | 正在重建；坐标有效但内容在变                                  | `503 kb_rebuilding`                                         | `503 kb_rebuilding`                                                      | 允许 / `202`          | `200`               |
| `migration_pending` | 盘上向量出自旧 embedding 模型，**坐标已失效**                 | `503 kb_not_ready`                                          | `503 kb_not_ready`                                                       | 允许 / `202`          | `200`               |
| `degraded`          | 某腿不可用，或 provisioning 只完成一部分（看 `state_reason`） | 有向量时正常（`degraded: true`），无向量 `503 kb_not_ready` | 文件写允许（空库=待上传第一篇，有向量时正常）；本体写 `503 kb_not_ready` | 允许 / `202`          | `200`               |
| `deleting`          | 已接受删除，后台拆除中                                        | `404 not_found`                                             | `404 not_found`                                                          | `404` / `202`（幂等） | `200`（直到 `404`） |

状态计算优先级：`deleting` > `provisioning` > `rebuilding` > `migration_pending` > `degraded` > `ready`。转移：

```text
(create) → provisioning → ready | degraded | deleting
ready ↔ rebuilding
ready / rebuilding / degraded → migration_pending → rebuilding → ready
任意状态 → deleting → (资源消失，GET 返回 404)
```

- `deleting` 的非对称是**有意**的：控制面读（`GET /kbs/{kb_id}`、`GET /kbs`）仍能看到
  `state: deleting`，数据面（检索/文件）与写操作一律 `404`，客户端以「`GET /kbs/{kb_id}` 变
  404」作为删除完成信号。
- 普通 CRUD 的状态不允许**不用 409**：按上表回 `503 kb_rebuilding` / `503 kb_not_ready`（带
  `Retry-After`）或 `404`；`409` 只用于重名、bootstrap token、`expected_version`/`If-Match`
  冲突（见 §10.5）。

### 10.2 文件 `status`（4 个）

状态：`pending` → `indexing` → `ready` | `failed`。

| status     | 含义                                           | `chunk_count` | `status_reason`          |
| ---------- | ---------------------------------------------- | ------------- | ------------------------ |
| `pending`  | 已接收、已落盘，待索引 worker 领取             | 0             | `null`                   |
| `indexing` | 解析/切分/embedding/写向量与图腿进行中         | 0             | `null`                   |
| `ready`    | 索引完成                                       | 实际块数      | `null`                   |
| `failed`   | 索引失败，该次上传**终态**：删除后重传才会重试 | 0             | 失败原因（人读，不解析） |

`DELETE .../files/{file_id}` 是**同步** `204`；`DELETE /kbs/{kb_id}` 是**异步** `202`——别把
两者混了。

### 10.3 异步协议

| 操作                  | 成功码 | body 状态字段                                            | 轮询目标                  | 完成判定                     |
| --------------------- | ------ | -------------------------------------------------------- | ------------------------- | ---------------------------- |
| `POST /kbs`           | `201`  | `KbDescriptor.state`（`provisioning`，快时直接 `ready`） | `GET /kbs/{kb_id}`        | `state` 离开 `provisioning`  |
| `DELETE /kbs/{kb_id}` | `202`  | `KbDeletion.state: "deleting"`                           | `GET /kbs/{kb_id}`        | 该端点返回 `404`             |
| `POST .../files`      | `202`  | `FileObject.status: "pending"`                           | `GET .../files/{file_id}` | `status` 为 `ready`/`failed` |

- 所有异步接受响应都带 `Location`（轮询路径）与 `Retry-After`（秒，首次轮询建议间隔）；遵守
  `Retry-After` 再开始轮询，之后做退避。
- 没有 job id、没有取消端点：`state`/`status` 是唯一权威进度信号。

### 10.4 幂等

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

契约不引入 `Idempotency-Key` 头：读/条件写用 `expected_version`/`If-Match`，创建类用「重名/
列表核对」兜底。

### 10.5 冲突（`409`）一览

| 场景                                                     | code               | `details`                               |
| -------------------------------------------------------- | ------------------ | --------------------------------------- |
| `POST /kbs` / `PATCH /kbs/{kb_id}` 重名（含 `deleting`） | `conflict`         | `{field: "name", reason: "name_taken"}` |
| `DELETE /auth/tokens/bootstrap`                          | `conflict`         | `{reason: "bootstrap_token"}`           |
| `expected_version` / `If-Match` 不符                     | `kb_version_stale` | 可选 `{expected, actual}`               |

## 11. 错误信封与 13 个错误码

所有非 2xx 都是同一个信封：
`{error:{code,message,request_id,retry_after_seconds,details}}`。**按 `code` 分支，永不解析
`message`**；报障带上 `request_id`。

| code                     | HTTP | 常见成因 / 触发                                                                                                                       | 正确反应                                           | `Retry-After` / `retry_after_seconds` |
| ------------------------ | ---- | ------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------- | ------------------------------------- |
| `invalid_request`        | 400  | body/参数不合 schema、多余字段、`top_k` 越界、`mode` 不支持、`filters.metadata`、`include.vectors`；`406` 不可用格式（`code` 仍是它） | 放弃；按 `details` 修请求                          | 无                                    |
| `unauthorized`           | 401  | 缺 token / 格式错 / 未知 / 已吊销                                                                                                     | 放弃，向部署方换/重签 token                        | 无                                    |
| `forbidden`              | 403  | 作用域内但角色不足；或需要 unscoped admin（`details.reason = unscoped_admin_required`）                                               | 放弃；换更高角色或 unscoped admin                  | 无                                    |
| `not_found`              | 404  | 不存在 / 不在 `kb_ids` 作用域（同形）/ kb 正在 `deleting` / 本体版本或文件不存在                                                      | 放弃；重拉 `GET /kbs` 确认；DELETE 的 404 视为已删 | 无                                    |
| `conflict`               | 409  | 重名 kb；吊销 bootstrap token                                                                                                         | 放弃；按 `details.reason` 处理                     | 无                                    |
| `kb_version_stale`       | 409  | `expected_version` / `If-Match` 与当前版本不符                                                                                        | 重拉描述对象，重试一次                             | 无                                    |
| `payload_too_large`      | 413  | 上传超限；`details.max_bytes`                                                                                                         | 放弃；裁剪/拆分文档后重传                          | 无                                    |
| `unsupported_media_type` | 415  | 文档类型不受支持；`details.content_type`                                                                                              | 放弃；换受支持格式                                 | 无                                    |
| `rate_limited`           | 429  | 触发限流                                                                                                                              | 按 `Retry-After` 退避重试                          | **有**                                |
| `kb_rebuilding`          | 503  | kb 重建中                                                                                                                             | 按 `Retry-After` 重试                              | **有**                                |
| `kb_not_ready`           | 503  | `provisioning`、`migration_pending`、无向量 `degraded`、本体写时库非 `ready`                                                          | 按 `Retry-After` 重试 + 告警                       | **有**                                |
| `upstream_unavailable`   | 503  | 存储腿 / 模型网关 / 索引器 / token 存储不可用；`/chat` 未配 `GROVE_CHAT_*`                                                            | 短暂故障指数退避重试；`/chat` 这个是配置问题       | 无                                    |
| `internal`               | 500  | Grove 内部错误                                                                                                                        | 退避重试；持续出现带 `request_id` 报障             | 无                                    |

两条硬规矩：**404 不区分「不存在」和「无权限」，这是故意的**，别拿 id 去枚举；**`Retry-After`
与 `retry_after_seconds` 只在 `kb_rebuilding` / `kb_not_ready` / `rate_limited` 有值**，其余码
重试无用（`upstream_unavailable` 可短暂退避重试）。

### 重试示例

```python
import time, requests

RETRYABLE = {"kb_rebuilding", "kb_not_ready", "rate_limited", "upstream_unavailable", "internal"}

class GroveFailure(RuntimeError):
    def __init__(self, status, error):
        super().__init__(f"{error['code']}: {error['message']} (request_id={error['request_id']})")
        self.status, self.code, self.request_id = status, error["code"], error["request_id"]

def grove_request(method, path, *, base, token, attempts=4, timeout=60, headers=None, **kwargs):
    """只重试临时错误；优先用服务端给的等待时间，没给才指数退避。"""
    for attempt in range(attempts):
        response = requests.request(
            method, f"{base}{path}", timeout=timeout, **kwargs,
            headers={"Authorization": f"Bearer {token}", **(headers or {})})
        if response.status_code < 400:
            return response                    # 含 304：body 为空，用缓存
        error = response.json()["error"]        # 非 2xx 一定是 ErrorEnvelope
        if error["code"] not in RETRYABLE or attempt == attempts - 1:
            raise GroveFailure(response.status_code, error)
        time.sleep(error["retry_after_seconds"] or 2 ** attempt)
```

## 12. 两条接入路径怎么选

|                        | 路径 A：走 Grove API                     | 路径 B：semantica 实例直连存储                |
| ---------------------- | ---------------------------------------- | --------------------------------------------- |
| 做什么                 | `POST /kbs/{kb_id}/search`、`/chat`      | 从描述对象取坐标，自己连存储                  |
| 谁负责 embed/重排/过滤 | Grove                                    | 你（**必须用描述对象里那个 embedding 模型**） |
| 适合                   | 要引文、要问答、不想碰向量               | 自定义检索策略、图算法、硬延迟指标            |
| 代价                   | 只能用 Grove 支持的参数；重建期按 503 等 | 自己管连接与凭证；坐标随升级变（契约不变）    |
| 承诺                   | 唯一承诺跨 Grove 升级可用的路径          | 性能旁路，**不是第二份契约**                  |

**默认选 A；只有 A 明确满足不了时才走 B。** 判断清单，任一命中才考虑 B：

- 要自己 rerank（换模型、自定义打分）或自己融合多路召回？→ B 的向量腿。
- 要在 chunk 图上做多跳遍历、路径查询、图算法？→ B 的图腿。
- 端到端 P99 有毫秒级硬指标？→ 考虑 B（自己 embed query 也要花时间）；只是「搜到相关段落并给出处」→ 用 A。

**向量后端是部署级单选**：一个 Grove 部署只用一个向量后端，全站所有 kb 统一；`kb_id` 只是
隔离命名空间，不存在「这个库用 qdrant、那个库用 faiss」。能不能直连向量腿，看各自描述对象的
`vectors.backend` 与 `access.granted_legs`（取值规则见 [`docs/VECTOR_BACKEND.md`](VECTOR_BACKEND.md)）。

> 写操作（建库、上传/删除文档、写本体）一律走 API（§6–§8）或控制台；**不要用路径 B 直连写
> 存储**，否则会与 Index 表/其他腿不一致。

## 13. 路径 B：用 semantica 实例操作知识库

想在业务服务里直接操作知识库（而不是走 HTTP）时，用 **API 拿到的存储坐标** 自己建 semantica
实例。**坐标全部从描述对象读，不要写死、不要由 `kb_id` 推导。** Grove 不依赖你的环境，你也不需要
Grove 的代码。

### 13.1 用 API 拿 Qdrant / FalkorDB 的实例信息

两步：`GET /kbs` 拿知识库列表 → `GET /kbs/{kb_id}` 拿描述对象，存储坐标在里面。

| 想连                 | 读描述对象的哪些字段                                                                                                                                     | 占位示例                                                                                                                       |
| -------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| **Qdrant**（向量腿） | `vectors.backend`（`qdrant` 才可连）· `vectors.endpoint`（URL）· `vectors.collection` · `vectors.dimension` · `vectors.distance` · `vectors.point_count` | `endpoint=https://qdrant.example:6333`，`collection=<物理集合名>`，`dimension=<整数>`，`distance=cosine`，`point_count=<整数>` |
| **FalkorDB**（图腿） | `graph.enabled` · `graph.backend`（`falkordb`）· `graph.endpoint.host` / `.port` / `.tls` / `.username` · `graph.graph_name` · `graph.node_label`        | `host=graph.example`，`port=6379`，`graph_name=<物理图名>`，`node_label=GroveChunk`                                            |
| **授权**             | `access.direct_access_allowed`（必须是 `true`）· `access.granted_legs`（只能连列表里的腿）· `access.credential`（`none` / `api_key`）                    | `direct_access_allowed=true`，`credential=none`，`granted_legs=["vector","graph","ontology"]`                                  |

```python
import os, requests

BASE = os.environ["GROVE_API_BASE"].rstrip("/")
H = {"Authorization": f"Bearer {os.environ['GROVE_API_KEY']}"}

for item in requests.get(f"{BASE}/kbs", headers=H, timeout=10).json()["items"]:
    d = requests.get(f"{BASE}/kbs/{item['kb_id']}", headers=H, timeout=10).json()
    v = d.get("vectors") or {}; g = d.get("graph") or {}; a = d.get("access") or {}
    print(item["kb_id"], item["name"])
    print("  vector:", v.get("backend"), v.get("collection"), v.get("endpoint"), v.get("dimension"))
    print("  graph :", g.get("enabled"), g.get("backend"), g.get("graph_name"), g.get("endpoint"))
    print("  legs  :", a.get("granted_legs"), "| direct:", a.get("direct_access_allowed"))
```

**坐标仍然必须逐 kb 读描述对象**：向量后端是部署级单选（全站所有 kb 同一个后端），但集合名 /
图名 / 端点和维度这些坐标只能从描述对象拿，**不能由 `kb_id` 推导**（规则可能变，值是权威）。

**`vectors` 可能是 `null`**：向量腿没实测到（例如刚换后端、集合还没建、空库还没有第一篇文档）时
描述对象不报假腿，此时路径 B 的向量腿不可用，只能走路径 A。

### 13.2 操作各个隔离的知识空间

隔离单位 = 一个知识库（`kb_id`），每个知识库有自己的存储命名空间：

| 腿          | 每个知识库的空间                             | 命名从哪来           |
| ----------- | -------------------------------------------- | -------------------- |
| FalkorDB 图 | **一张专属图**                               | `graph.graph_name`   |
| Qdrant 集合 | **一个专属 collection**                      | `vectors.collection` |
| faiss       | **一个本地目录（Grove 进程内，外部连不上）** | —                    |

**后端不是每 kb 挑一个**：向量后端由部署配置单选，全站所有 kb 同一个值（`kb_id` 只是隔离
命名空间）。上表说的是「同一个后端上怎么按 kb 分空间」，不是「每个 kb 各选一个后端」。

**四条规则**：

1. 要操作哪个空间，就用**那个 kb 描述对象里的名字**建客户端；名字**不能由 `kb_id` 推导**
   （规则可能变，值是权威）。
2. **不要跨库复用坐标**：拿 A 库的图名去连另一个 kb（或另一部署）的库，看到的是别的空间或空。
   节点自带 `collection` 属性（= `graph_name`）、`biz_id` 也是 `{collection}:...` 前缀，可自检。
3. **可见范围由 token 的作用域决定**：`GET /kbs` 只返回这个 token 能看到的 kb；范围外的
   `kb_id` 返回 **404 而不是 403**（防探测，别去猜）。
4. 每个 kb 的向量维度以描述对象的 `vectors.dimension` 为准（逐库读），维度对不上就是配错了。

```python
# 接上面的 BASE / H；GraphStore 的安装见 13.3
from semantica.graph_store import GraphStore

for item in requests.get(f"{BASE}/kbs", headers=H, timeout=10).json()["items"]:
    d = requests.get(f"{BASE}/kbs/{item['kb_id']}", headers=H, timeout=10).json()
    a = d.get("access") or {}; g = d.get("graph") or {}
    if not a.get("direct_access_allowed") or "graph" not in (a.get("granted_legs") or []):
        continue
    if not (g.get("enabled") and g.get("backend") == "falkordb"):
        continue
    store = GraphStore(backend="falkordb",
                       host=g["endpoint"]["host"], port=g["endpoint"]["port"],
                       graph_name=g["graph_name"])       # 这一库的图名
    store.connect()
    print(item["kb_id"], item["name"], store.get_stats()["node_count"])
    store.close()
```

### 13.3 图腿（FalkorDB）：用 semantica `GraphStore` 查 `GroveChunk`

**业务服务端装包**：

```bash
pip install "semantica[graph-falkordb,vectorstore-qdrant]==0.7.0"
```

> 一次装齐两条腿：`graph-falkordb` 带 FalkorDB 客户端、`vectorstore-qdrant` 带 Qdrant 客户端
> —— 都是 semantica 自己的 extra（你不用直接 import 它们）。装完图腿（13.3）与向量腿（13.4）
> 都能用。
>
> ⚠️ semantica 0.7.0 要求 `pydantic>=2.13.4`。若你的服务钉了旧 pydantic：单独开一个 venv
> （Grove 自己就是这么干的）。

**建实例 + 查**：

```python
from semantica.graph_store import GraphStore

g = GraphStore(
    backend="falkordb",
    host=descriptor["graph"]["endpoint"]["host"],    # 如 graph.example
    port=descriptor["graph"]["endpoint"]["port"],    # 如 6379
    graph_name=descriptor["graph"]["graph_name"],    # 物理图名，照抄描述对象
)
g.connect()

print(g.get_stats())
# {'graph_name': '<物理图名>', 'node_count': 5, 'relationship_count': 0,
#  'label_counts': {'GroveChunk': 5}, 'relationship_type_counts': {}}

rows = g.execute_query(
    "MATCH (n:GroveChunk) WHERE n.file_name ENDS WITH $suffix "
    "RETURN n.file_id, n.page_label, n.text LIMIT 3",
    {"suffix": "return-refund-policy.md"},
)
for file_id, page_label, text in rows["records"]:
    print(file_id, page_label, text[:40])
g.close()
```

**返回值形状**：`execute_query` 返回 **dict**：`{success, records, header, statistics, metadata}`，
数据在 `rows["records"]`（列表的列表，按 `RETURN` 的顺序）。

**节点长什么样**（`graph.node_label` = `GroveChunk`）：

| 属性                                   | 说明                                          |
| -------------------------------------- | --------------------------------------------- |
| `biz_id`                               | `{collection}:{file_id}:{chunk_id}`（唯一键） |
| `text`                                 | chunk 正文                                    |
| `file_id` / `file_name` / `page_label` | 引文定位元数据                                |
| `collection`                           | 集合名（= `graph_name`）                      |

**两点实测提醒**：

- `get_nodes()` **不返回属性**（`properties: {}`）→ 读属性用 `execute_query` 的 Cypher。
- 中文 `CONTAINS` 可用（FalkorDB 是字符串包含，不是分词）：`WHERE n.text CONTAINS $kw`。

**边界（重要）**：

- **只读**：不要用 `GraphStore` 的 create/delete 方法直接改图 —— 写路径归 Grove（API 写端点
  或控制台），绕过去会让图与向量腿、Index 表不一致。
- 图里**只有 `GroveChunk` 节点，没有实体/关系边**（`relationship_count: 0`，本体抽取未接线）。

### 13.4 向量腿（`semantica.vector_store.VectorStore`）：什么时候能直连，怎么连

前提：`state == "ready"`、`access.direct_access_allowed` 为真、`vector` 在 `granted_legs` 里、
`vectors` 非 `null` 且 `vectors.backend == "qdrant"`。`degraded` 等非 `ready` 状态先看
`state_reason` 与 `vectors`/`point_count`，不要把过期或无向量腿的坐标当真。

**先看 `vectors.backend`**：

| 值       | 能不能直连 | 说明                                                                                                              |
| -------- | ---------- | ----------------------------------------------------------------------------------------------------------------- |
| `qdrant` | ✅         | 用 `semantica.vector_store.VectorStore` 连 `vectors.endpoint` + `vectors.collection`（下面代码）                  |
| `faiss`  | ❌         | Grove 进程内文件，没有网络端点 —— 向量检索走路径 A（`/search`）；这种部署下 `access.granted_legs` 也不含 `vector` |

**建实例 + 查**：

```python
import numpy as np
from semantica.vector_store import VectorStore

v = descriptor["vectors"]        # backend == "qdrant" 时；为 None 说明没有向量腿
store = VectorStore(
    backend="qdrant",
    config={"url": v["endpoint"],               # 如 https://qdrant.example:6333
            "collection_name": v["collection"],  # 物理集合名 —— 照抄，别用 kb_id 拼
            "dimension": v["dimension"]},
)
hits = store.search_vectors(query_vector, k=3)  # np.array(float32)，len == vectors.dimension
for h in hits[:3]:
    m = h["metadata"]
    print(round(h["score"], 4), m["file_name"], m["text"][:40])
```

**查询向量自己算**：**必须用描述对象里 `embedding.model` 那个模型**（同一模型空间，OpenAI 兼容
`/embeddings`），`embedding.revision` 也要对上；并检查向量长度 == `vectors.dimension`
—— 维度对不上就是配错了，立刻停：

```python
import numpy as np, requests

EMBED_BASE = "<你的 embedding 服务地址>"          # OpenAI 兼容，须是描述对象里那个模型
EMBED_KEY = "<你的 embedding key>"

def embed_query(text, model):
    r = requests.post(f"{EMBED_BASE}/embeddings",
                      headers={"Authorization": f"Bearer {EMBED_KEY}"},
                      json={"model": model, "input": text}, timeout=60)
    r.raise_for_status()
    return np.array(r.json()["data"][0]["embedding"], dtype=np.float32)

query_vector = embed_query("退货运费由谁承担？", descriptor["embedding"]["model"])
assert len(query_vector) == descriptor["vectors"]["dimension"]
```

`embedding.provider=local` 时模型在 Grove 进程里，你拿不到 → 这种部署只能走路径 A。

**构造时可以甩掉 semantica 自带的 FastEmbed**：`VectorStore` 会顺手实例化自己的
`EmbeddingGenerator`（默认 FastEmbed 的 `BAAI/bge-small-en-v1.5`）；装了 fastembed 的机器会被它拖去
下载/加载模型（离线环境重试几十秒）。你只传自己的向量，可以临时禁掉：

```python
from semantica.vector_store import vector_store as vsv

_orig = vsv.EmbeddingGenerator
vsv.EmbeddingGenerator = lambda *a, **k: None
try:
    store = VectorStore(backend="qdrant", config={...})
finally:
    vsv.EmbeddingGenerator = _orig
```

**返回值**：list，每项 `{id, score, metadata}`（另带 `vector` / `distance` 两个空字段），
`metadata` = `{file_id, file_name, page_label, chunk_id, text}`。

⚠️ **`score` 是该后端自己的相似度（cosine，实测落在约 0.57–0.69 的窄区间），与 `/search` 默认
`vector_rerank` 的分数（0.99 量级）不同源** —— 别混用、别跨库比，也别拿去比 `min_score`。
分数方向跟 `vectors.distance` 走，不保证 0~1。

**限制（如实）**：

- **过滤只支持单键等值**：`filter={"file_id": "..."}` 还行，`file_id IN (...)` 表达不了 →
  要按文件筛就拿 `metadata["file_id"]` 自己筛（多取几个候选再后过滤）。
- **无 `count()`**（点数看描述对象的 `vectors.point_count`）；**无 drop**（建/删集合也不做）。
- **只读**：写路径归 Grove（API 写端点或控制台）—— 别用 `VectorStore` 的写方法动这些
  collection，绕过去会让向量腿与图腿、Index 表不一致。

**多个 kb：各建各的，不跨库复用**：

```python
import requests

for item in requests.get(f"{BASE}/kbs", headers=H, timeout=10).json()["items"]:
    d = requests.get(f"{BASE}/kbs/{item['kb_id']}", headers=H, timeout=10).json()
    v = d.get("vectors")
    if not v or v.get("backend") != "qdrant":
        continue
    store = VectorStore(backend="qdrant",
                        config={"url": v["endpoint"],
                                "collection_name": v["collection"],   # 这一库的 collection
                                "dimension": v["dimension"]})
    hits = store.search_vectors(query_vector, k=3)
    print(item["kb_id"], item["name"], [h["metadata"]["file_name"] for h in hits])
```

每个 kb 的 `collection` / `dimension` 各是各的；拿一个 kb 的坐标去连另一个库，看到的是别的空间或空。

## 14. 现在能做什么 / 不能做什么

**能**：列库、读描述对象、检索（含重排）、问答（`grounded`/`degraded`）、建库/改名/删库、
文档列表/上传/状态轮询/删除、本体版本导出与写入（`PUT /kbs/{kb_id}/ontology`）、token 签发/
列表/吊销、健康检查、Swagger 在线试。

**不能**（别按它设计）：

- **触发重建 / 重抽**：没有 `POST .../rebuild`，也没有抽取状态端点；`PUT ontology` 只改定义。
- **本体抽取执行**：能生成/编辑/写入/导出本体；「让新导入文档按本体抽实体」还没接线。
- **图谱/本体推理**：没有实体/关系查询接口（图腿定位治理/溯源，不做检索增强——实测图扩展召回
  是负收益）；本体/图谱不进检索。
- **Webhook / 配额与用量**：不在契约内。
- **服务端多轮会话**：`/chat` 是单轮同步；历史由调用方维护。
- **上传去重 / `Idempotency-Key`**：同文件重传产生第二个 `file_id`；创建类操作按「重名/列表
  核对」兜底。
- **每部署多租户隔离**：一个部署对应一个客户；token 只能在部署内按角色与 `kb_ids` 收窄。

## 15. 接入前先对齐三件事（避免返工）

1. **你的知识库从哪来**：客户给文档？还是要从业务系统同步？Grove 现在支持控制台上传或
   `POST /kbs/{kb_id}/files` 上传（异步索引）；仍**没有**对接你系统的增量同步通道。
2. **embedding / 重排用什么**：部署方已配好模型；自己部署可自选（本地模型免费但 hit@5 只有
   0.625；API embedding + 重排 0.85）。模型换了刻度就变。
3. **你要「检索」还是「问答」**：两者都可用；注意分数刻度跟模型/重排器绑定，阈值别跨实例搬；
   `grounded=false` 是「知识库没有覆盖」的正常答案，不是故障。

## 16. 参考文档（仓库内）

| #   | 文档                                          | 解决什么问题                                                              | 什么时候看         |
| --- | --------------------------------------------- | ------------------------------------------------------------------------- | ------------------ |
| 1   | **本文**（`docs/INTEGRATION.md`）             | 入门 + 客户端写法：鉴权、端点表、知识库/文档/本体写、状态与错误码、路径 B | 先看               |
| 2   | [`grove-openapi.yaml`](../grove-openapi.yaml) | 契约权威（v2）：21 operation / 42 schema、字段、约束、错误码、示例        | ✅ 必读            |
| 3   | [`docs/API_V2_DESIGN.md`](API_V2_DESIGN.md)   | v2 设计说明：角色与作用域、状态机、异步/幂等/冲突、v1→v2 破坏性变更       | 升级/评审时        |
| 4   | [`docs/VECTOR_BACKEND.md`](VECTOR_BACKEND.md) | 向量后端**部署级单选**：可选值、切换与重建约束、适配层边界                | 换后端 / 路径 B 前 |
| 5   | [`README.grove.md`](../README.grove.md)       | 自部署/运维总览：外部依赖、配置项、API 服务/镜像与 CI 用法                | 自己部署或运维时   |
| 6   | [`grove.example.env`](../grove.example.env)   | 环境变量清单：自己部署要配什么                                            | 自部署时           |
| 7   | [`docs/CONSOLE_SMOKE.md`](CONSOLE_SMOKE.md)   | 控制台 E2E 烟测（Gradio 建库/上传 → API 验证 → 清理）                     | 验收控制台流程时   |

**两条在线入口**（都在 API 入口上，免 token）：`<API入口>/openapi.json`（契约原文）；
`<API入口>/docs`（Swagger UI，需浏览器能访问 unpkg CDN）。

## 17. 常见误区（v2）

- **越权到底回 404 还是 403**：作用域外（`kb_id ∉ kb_ids`）**永远 404**；作用域内角色不足才
  **403**。判定顺序是认证 401 → 作用域 404 → 角色 403 → 资源/状态，别反过来实现。scoped admin
  调 `POST /kbs` 或 `/auth/tokens*` 会得到 403（`details.reason = unscoped_admin_required`）。
- **token 明文丢了怎么办**：`POST /auth/tokens` 的明文只在 201 响应出现一次，Grove 只存哈希，
  找不回来；吊销旧的、重签一把。bootstrap（`GROVE_API_KEY`）不能通过 API 吊销，改环境变量并
  重启。
- **新库刚建好是 `degraded` / `vectors: null`**：这是空库的正常状态，第一篇文档可以正常上传
  （`202` → `pending`）并在索引完成后转 `ready`；但此时检索/问答是 `503 kb_not_ready`，本体写
  也是 `503 kb_not_ready`。
- **`state=deleting` 时 `GET /kbs/{kb_id}` 还回 200**：直到后台拆除完成才 404；数据面/写操作
  一律 404。判定删除完成看「描述对象 404」，不是看 DELETE 响应。
- **`DELETE` 文档是同步 `204`，`DELETE` 知识库是异步 `202`**：前者删完才返回；后者要轮询。
- **传了 `format=turtle` 却 406**：不会。`turtle`/`json` 总是可用；406（`code` 仍是
  `invalid_request`）属于 `rdfxml`/`json-ld`，它们在可选组件缺失时不可用。选格式前先看
  `ontology.formats`，别写死。
- **`PUT ontology` 后没看到文档被重抽**：预期行为——它只写入新版本定义，不触发重新抽取；重抽是
  操作员重建动作，不在契约内。
- **`include.vectors=true` 被拒（400）**：服务不回向量。要向量就自己 embed（路径 B）。
- **`filters.metadata` 被拒（400）**：只实现 `retrieval.supported_filters` 里的，当前是
  `file_ids`。
- **`/chat` 回 503**：这个部署没配 `GROVE_CHAT_*`，`message` 点名缺哪个；`/search` 不受影响。
- **把 `grounded=false` 当错误**：它是「知识库里没有覆盖该问题」的正常答案（`citations` 为
  空），不要原样重试；`degraded=true` 才是「结果可用但非关键组件被跳过」。
- **库里有文件却搜不到**：先看 `state`（`provisioning`/`migration_pending`/空向量都回 `503 kb_not_ready`），再看是不是 `filters.file_ids` 收窄了范围，或 `min_score` 设太高。
- **传了 `mode=vector_rerank` 却 400**：`retrieval.modes` 没列它（重排不可用），改用 `vector`。
- **别用 409 处理状态门禁**：状态不允许写用 `503 kb_rebuilding` / `503 kb_not_ready` / `404`（`deleting`）；`409` 只用于重名、bootstrap token 与版本/ETag 冲突。
- **把 `/kbs` 打到控制台域名**：404。控制台与 API 是两个独立入口，客户端只认 API 入口。

## 18. 变更与兼容承诺

### 18.1 v1 → v2 破坏性变更清单

v2 **原地替换** v1 只读契约：路径不变（`/kbs/...`），没有 `/v1` 前缀，不并存；一旦部署服务 v2，
v1 就没了。客户端可观察到的破坏性变更：

1. **v1 只读契约被替换**：现在有写端点（建库/改名/删库、文档上传/删除、本体写入）与 token
   管理面；这些端点不是加法意义上的只读扩展。
2. **鉴权引入角色与作用域**：每个 token 带 `role`（`reader`/`writer`/`admin`）与可选 `kb_ids`；
   任意有效 token 在写端点可能得到 `403 forbidden`；新增四个 `/auth/*` 端点。
3. **`KbState` 新增枚举**：`provisioning`、`deleting`——旧客户端按 `state` 分支（`switch`）必须
   补分支，不能把未知状态当 `ready`。
4. **`KbDescriptor` 新增必填字段**：`index_type`、`doc_count`，且 `schema_version` 升级为
   `"2"`。
5. **新 4 个错误码**：`forbidden`（403）、`conflict`（409）、`payload_too_large`（413）、
   `unsupported_media_type`（415）；`upstream_unavailable` 文档状态从 500 修正为 **503**。

其他修正/澄清（非破坏性）：`ErrorObject`、`OntologyClassDefinition`、
`OntologyPropertyDefinition` 从内联提升为有名 schema（线上 JSON 不变）；`SearchInclude.vectors`
的说明明确「当前传 `true` 会被 400 拒绝」；v1 的 7 个只读端点的路径、请求/响应字段与语义沿用
不变（`ETag`/`304`、`version`、`expected_version`、分数不可跨库比较、`include.vectors`/
`filters.metadata` 被拒）。

### 18.2 稳定承诺

**稳定**：端点与路径、错误信封与 13 个错误码、`KbDescriptor` 及所有响应 schema
（`schema_version` 只做加法，未知字段必须忽略并容忍未知枚举值——遇未知值不崩、不盲目重试）、
`404` 代替 `403` 的作用域隐藏语义（`403` 只用于「作用域内角色不足」）、异步资源以
`state`/`status` 为唯一进度信号。

**可能变**：坐标值（`vectors.endpoint/collection`、`graph.endpoint/graph_name`）、`version`
数值、`point_count`/`node_count`（会漂移，只用于判断空库/异常缩水）、`message` 文案、本体
`current_version_id`、token 明文格式细节（对客户端是不透明字符串）。**怎么感知**：`ETag` +
`If-None-Match` 便宜地发现「没变」；`version`；响应里的 `kb_version` 不一致就重拉；带
`expected_version` / `If-Match` 的请求会收到 `409 kb_version_stale`。监控用 `GET /health`
（免鉴权，逐依赖报 `ok/degraded/error/disabled`），它是部署级存活信号，**不能用它判断某个库
能不能用**——那看 `KbDescriptor.state`。
