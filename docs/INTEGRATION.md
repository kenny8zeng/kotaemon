# Grove 应用接入指南

> **契约版本提示**：仓库内 [`grove-openapi.yaml`](../grove-openapi.yaml) 已升级为 **v2**（`schema_version: "2"`，
> 新增角色化 token、知识库/文档写端点与本体写入，见 [`docs/API_V2_DESIGN.md`](API_V2_DESIGN.md)）。
> 本指南描述的是**当前已上线的 v1 只读实现**；v2 实现落地后本指南会随之更新。

面向**应用项目组开发者**：把 Grove 知识库接进你自己的应用服务。看完即可动手；契约权威是
[`grove-openapi.yaml`](../grove-openapi.yaml)（7 个只读端点）。**Grove 不能 import**，只能走
HTTP（路径 A）或用 semantica 实例直连存储（路径 B）。

## 1. 概览：Grove 是什么

**Grove 是通用的本体知识库中间件**：文档上传/解析/分块、中文检索 + 重排、引文定位、
多用户多库隔离、管理控制台，以及一套只读 HTTP API。**你的应用不用自己造一套知识库，接进来即可。**

| 通常要自己造的                             | Grove 已有                                    |
| ------------------------------------------ | --------------------------------------------- |
| 文档上传、解析（PDF/Word/Excel/OCR）、分块 | ✅ 沿用 kotaemon 成熟 loader                  |
| 中文向量检索 + 重排 + 引文定位             | ✅ 实测 hit@5 0.85（API embedding + 重排）    |
| 多用户 / 多库隔离、权限                    | ✅ 索引级 + 行级隔离                          |
| 管理控制台（上传、浏览、调试检索）         | ✅ Gradio，直接用                             |
| 本体定义与校验                             | ✅ 业务场景 → OWL 本体（可人工改）→ 校验/导出 |
| 对外接口契约                               | ✅ OpenAPI 3.1 + 本指南                       |

## 2. 两个入口，别搞混（最容易踩的坑）

| 地址                            | 是什么           | 谁用                         |
| ------------------------------- | ---------------- | ---------------------------- |
| `https://grove-console.example` | **控制台**（UI） | 人：上传文档、看引文、调检索 |
| `https://grove-api.example`     | **API**          | 程序                         |

（两个地址都是占位：每客户独立部署，实际值由部署方给，是配置不是常量。）

**两个入口相互独立**：把 `/kbs` 打到**控制台**域名会得到 **404**；它的 `/openapi.json` 返回的是
UI 自己的路径表（几十条 Web 路径，不是 Grove 的 7 条）。**写客户端只认 API 入口。**

## 3. 鉴权

```text
Authorization: Bearer <token>
```

- 目前**每个部署一把 token**（同一部署的接入方共享一把）；**每应用一把是待做**。
- **免 token 端点**：`GET /health`、`GET /openapi.json`、`GET /docs`。
- 缺 token / token 错 / token 已轮换 → **`401 unauthorized`**，放弃并找部署方换 token。
- **越权（不在 token 可见范围）→ `404`，不是 `403`** —— 故意的，防止探测有哪些库。别去猜 id。

## 4. 端点表（契约 7 个 + 2 个便捷）

| 端点                                      | 作用                               | 鉴权  |
| ----------------------------------------- | ---------------------------------- | ----- |
| `GET /health`                             | 存活 + 各依赖状态（部署级信号）    | 免    |
| `GET /kbs`                                | 列出该 token 可见的知识库          | token |
| `GET /kbs/{kb_id}`                        | **描述对象**（坐标 / 状态 / 能力） | token |
| `POST /kbs/{kb_id}/search`                | 检索 → 带 `score` 的片段           | token |
| `POST /kbs/{kb_id}/chat`                  | 检索 + 生成 + 引文                 | token |
| `GET /kbs/{kb_id}/ontology/versions`      | 本体版本列表                       | token |
| `GET /kbs/{kb_id}/ontology/versions/{id}` | 本体定义（`format=turtle` 等）     | token |
| `GET /openapi.json`                       | 契约原文（OpenAPI 3.1）            | 免    |
| `GET /docs`                               | Swagger UI（需浏览器能访问 CDN）   | 免    |

## 5. 快速上手（5 分钟）

跟部署方要 **origin** 和 **bearer token**。走路径 B 还要另拿向量/图存储的**存储凭证**——
另一套密钥，描述对象只告诉你要不要（`access.credential`），不发值。

```bash
# 两个入口不要混：控制台（给人）与 API（给程序）是两个独立入口。
export GROVE_API_BASE=https://grove-api.example   # 部署方给，注意是 API 入口
export GROVE_API_KEY=grove_sk_xxx                 # 部署方给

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

你会用到的描述字段：`state`；`embedding.model`（路径 B 必须照它 embed）；
`vectors.{backend,endpoint,collection,dimension,distance,point_count}`；
`graph.{enabled,backend,endpoint,graph_name,node_label}`；`ontology.{formats,definition_url}`；
`retrieval.{modes,default_top_k,max_top_k,max_query_length,supported_filters}`；
`access.{direct_access_allowed,granted_legs,credential}`。`collection`/`graph_name` 是**物理名，
不能由 `kb_id` 推导**，照抄。

## 6. 检索：带分数，可过滤

```bash
BASE=https://grove-api.example; KEY=<token>
curl -s -X POST "$BASE/kbs/2/search" \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"query":"退货运费由谁承担？","top_k":3}'
```

返回 `results[]`，每条含 `rank / score / file_id / file_name / page_label / text`。

**分数与 `min_score`（做「证据够不够」判据时看这里）**

- 默认 `mode=vector_rerank`（向量召回 → 重排），`score` 是重排分（0~1）。
- 实测区分度：相关查询 top1 **0.99 量级**；无关查询 **≤0.0001**。
- 传 `"min_score": 0.5` → 相关查询返回 1–2 条、无关查询返回 **0 条**（能真正给空）；建议取 ≈0.5。
- ⚠️ **阈值必须在本实例上标定**：换 embedding 模型、换向量后端或开关重排，刻度整体会变。
  实测 `mode=vector`（无重排）下 Qdrant cosine 分数被压缩在很窄的区间（约 0.57–0.69）、
  相关与无关高度重叠 —— **不要在 `mode=vector` 上靠 `min_score` 过滤**。契约原文也注了
  「only use a threshold calibrated against this knowledge base」。
- 想只走向量序：传 `"mode": "vector"`（可用值看描述对象的 `retrieval.modes`）。
- 支持的过滤：`filters.file_ids`（按文件）；`filters.metadata` **未实现**，用了 → `400`。
  `include.vectors=true` 也不支持（服务不回向量）→ `400`。

## 7. 问答

```bash
curl -s -X POST "$BASE/kbs/2/chat" \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"query":"退货运费由谁承担？","top_k":3}'
```

返回 `answer` + `citations`（引到哪个文件哪一段）。`/chat` 超时按 ≥120s 设；超时算
「结果未知」而不是失败（可能已计费，重试要权衡）。该部署未配 `GROVE_CHAT_*` 时回
`503 upstream_unavailable`，`/search` 不受影响。

## 8. 状态、版本与错误处理

### 8.1 `state` —— 用坐标之前先看它

| state               | 含义                                      | 你该做什么                                                                                              |
| ------------------- | ----------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `ready`             | 可用                                      | 正常调用                                                                                                |
| `rebuilding`        | 正在重建；坐标有效但内容在变              | 按 `503 kb_rebuilding` 的 `Retry-After` 重试，也可能回 `409 kb_version_stale`（版本旧了，重拉描述对象） |
| `migration_pending` | 向量出自旧 embedding 模型，**坐标已失效** | 不走 B；检索回 `503 kb_not_ready`，等重建并告警                                                         |
| `degraded`          | 某个腿不可用或为空                        | `point_count>0` 时检索照常（`degraded: true`）；=0 时回 `503 kb_not_ready`                              |

### 8.2 `version` / `ETag` —— 缓存依据

`version` 是计数器，描述内容变了才 +1；`etag` 由它派生。缓存描述对象并分钟级轮询，带
`If-None-Match: <上次 ETag>`：`304` 表示没变，一次往返、无 body。`/search`、`/chat` 响应里的
`kb_version` 与缓存的 `version` 不同时立刻重拉。带 `expected_version` 的请求不符会收到
`409 kb_version_stale`。

### 8.3 `access.direct_access_allowed` —— 路径 B 的总开关

`false` 时只能走 A。`granted_legs` 逐腿授权：`vector`＝可直连向量存储，`graph`＝可直连图存储，
`ontology`＝本体可用 RDF 形式消费。两个条件都满足才连；`endpoint` 填着但没授权也不算。
`access.credential` 是 `none` / `api_key`，只说要不要存储凭证，不给值。

### 8.4 错误信封与 9 个错误码

所有非 2xx 都是同一个信封：`{error:{code,message,request_id,retry_after_seconds,details,...}}`。
**按 `code` 分支，永不解析 `message`**；报障带上 `request_id`。

| code                   | HTTP | 常见成因                                                                     | 正确反应                               |
| ---------------------- | ---- | ---------------------------------------------------------------------------- | -------------------------------------- |
| `invalid_request`      | 400  | 未定义字段、`top_k` 超限、mode 不支持、`filters.metadata`、`include.vectors` | 放弃                                   |
| `unauthorized`         | 401  | 缺 token / token 错 / 已轮换                                                 | 放弃，向部署方换 token                 |
| `not_found`            | 404  | kb_id 不存在、不在作用域、本体版本过期                                       | 放弃；重拉 `GET /kbs`                  |
| `kb_version_stale`     | 409  | 带了 `expected_version` 且与当前不符                                         | 重拉描述对象，重试一次                 |
| `rate_limited`         | 429  | 触发限流                                                                     | 按 `Retry-After` 退避重试              |
| `kb_rebuilding`        | 503  | 正在重建                                                                     | 按 `Retry-After` 重试                  |
| `kb_not_ready`         | 503  | 没有向量，或向量来自旧模型                                                   | 按 `Retry-After` 重试 + 告警           |
| `upstream_unavailable` | 503  | 存储腿/模型网关不可用；`/chat` 未配 `GROVE_CHAT_*`                           | 短暂故障重试；`/chat` 这个是配置问题   |
| `internal`             | 500  | Grove 内部错误                                                               | 退避重试；持续出现带 `request_id` 报障 |

两条硬规矩：**404 不区分「不存在」和「无权限」，这是故意的**，别拿 id 去枚举；**`Retry-After` 与
`retry_after_seconds` 只在 `kb_rebuilding`/`kb_not_ready`/`rate_limited` 有值**，其余码重试无用。

### 8.5 重试示例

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

## 9. 两条接入路径怎么选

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

## 10. 路径 B：用 semantica 实例操作知识库

想在业务服务里直接操作知识库（而不是走 HTTP）时，用 **API 拿到的存储坐标** 自己建 semantica
实例。**坐标全部从描述对象读，不要写死、不要由 `kb_id` 推导。** Grove 不依赖你的环境，你也不需要
Grove 的代码。

### 10.1 用 API 拿 Qdrant / FalkorDB 的实例信息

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

**`vectors` 可能是 `null`**：向量腿没实测到（例如刚换后端、集合还没建）时描述对象不报假腿，
此时路径 B 的向量腿不可用，只能走路径 A。

### 10.2 操作各个隔离的知识空间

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
3. **可见范围由 token 决定**：`GET /kbs` 只返回这个 token 能看到的 kb；范围外的 `kb_id` 返回
   **404 而不是 403**（防探测，别去猜）。
4. 每个 kb 的向量维度以描述对象的 `vectors.dimension` 为准（逐库读），维度对不上就是配错了。

```python
# 接上面的 BASE / H；GraphStore 的安装见 10.3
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

### 10.3 图腿（FalkorDB）：用 semantica `GraphStore` 查 `GroveChunk`

**业务服务端装包**：

```bash
pip install "semantica[graph-falkordb,vectorstore-qdrant]==0.7.0"
```

> 一次装齐两条腿：`graph-falkordb` 带 FalkorDB 客户端、`vectorstore-qdrant` 带 Qdrant 客户端
> —— 都是 semantica 自己的 extra（你不用直接 import 它们）。装完图腿（10.3）与向量腿（10.4）都能用。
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

- **只读**：不要用 `GraphStore` 的 create/delete 方法直接改图 —— 写路径归 Grove，
  绕过去会让图与向量腿、Index 表不一致。
- 图里**只有 `GroveChunk` 节点，没有实体/关系边**（`relationship_count: 0`，本体抽取未接线）。

### 10.4 向量腿（`semantica.vector_store.VectorStore`）：什么时候能直连，怎么连

前提：`state == "ready"`、`access.direct_access_allowed` 为真、`vector` 在 `granted_legs` 里、
`vectors` 非 `null` 且 `vectors.backend == "qdrant"`。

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
- **只读**：写路径归 Grove —— 别用 `VectorStore` 的写方法动这些 collection，
  绕过去会让向量腿与图腿、Index 表不一致。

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

## 11. 现在能做什么 / 不能做什么

**能**：列库、描述对象、检索（含重排）、问答、本体导出、健康检查、Swagger 在线试。

**不能**（别按它设计）：

- **写入类**：API 只读。上传文档走控制台。
- **列文档/上传**：没有 API；`file_id` 从检索结果里拿。
- **本体抽取执行**：能生成/编辑/导出本体；「让新导入文档按本体抽实体」还没接线。
- **图谱/本体推理**：没有查询接口（图腿定位治理/溯源，不做检索增强——实测图扩展召回是负收益）。
- **每应用独立 token**：当前每部署一把；多租户 token/配额是待做。

## 12. 接入前先对齐三件事（避免返工）

1. **你的知识库从哪来**：客户给文档？还是要从业务系统同步？Grove 目前只有控制台上传，
   没有对接你系统的同步通道。
2. **embedding / 重排用什么**：部署方已配好模型；自己部署可自选（本地模型免费但 hit@5 只有
   0.625；API embedding + 重排 0.85）。模型换了刻度就变。
3. **你要「检索」还是「问答」**：两者都可用；注意分数刻度跟模型/重排器绑定，阈值别跨实例搬。

## 13. 参考文档（仓库内）

| #   | 文档                                          | 解决什么问题                                                            | 什么时候看         |
| --- | --------------------------------------------- | ----------------------------------------------------------------------- | ------------------ |
| 1   | **本文**（`docs/INTEGRATION.md`）             | 入门 + 客户端写法：路径选择、5 分钟上手、错误重试、路径 B 完整代码      | 先看               |
| 2   | [`grove-openapi.yaml`](../grove-openapi.yaml) | 契约权威：字段、约束、错误码、示例；在线版是 API 入口的 `/openapi.json` | ✅ 必读            |
| 3   | [`docs/VECTOR_BACKEND.md`](VECTOR_BACKEND.md) | 向量后端**部署级单选**：可选值、切换与重建约束、适配层边界              | 换后端 / 路径 B 前 |
| 4   | [`README.grove.md`](../README.grove.md)       | 自部署/运维总览：外部依赖、配置项、API 服务/镜像与 CI 用法              | 自己部署或运维时   |
| 5   | [`grove.example.env`](../grove.example.env)   | 环境变量清单：自己部署要配什么                                          | 自部署时           |

**两条在线入口**（都在 API 入口上，免 token）：`<API入口>/openapi.json`（契约原文）；
`<API入口>/docs`（Swagger UI，需浏览器能访问 unpkg CDN）。

## 14. 常见误区

- **传了 `format=turtle` 却 406**：不会。`turtle`/`json` 总是可用；406（`code` 仍是 `invalid_request`）属于 `rdfxml`/`json-ld`，它们在可选组件缺失时不可用。选格式前先看 `ontology.formats`，别写死。
- **`include.vectors=true` 被拒（400）**：服务不回向量。要向量就自己 embed（路径 B）。
- **`filters.metadata` 被拒（400）**：只实现 `retrieval.supported_filters` 里的，当前是 `file_ids`。
- **`/chat` 回 503**：这个部署没配 `GROVE_CHAT_*`，`message` 点名缺哪个；`/search` 不受影响。
- **库里有文件却搜不到**：先看 `state`（`migration_pending`、空向量都回 `503 kb_not_ready`），再看是不是 `filters.file_ids` 收窄了范围，或 `min_score` 设太高。
- **传了 `mode=vector_rerank` 却 400**：`retrieval.modes` 没列它（重排不可用），改用 `vector`。
- **把 `/kbs` 打到控制台域名**：404。控制台与 API 是两个独立入口，客户端只认 API 入口。

## 15. 变更与兼容承诺

**稳定**：端点与路径、`KbDescriptor` 及所有响应 schema（`schema_version` 只做加法，未知字段要忽略）、9 个错误码与错误信封、`404` 代替 `403` 的作用域隐藏语义。

**可能变**：坐标值（`vectors.endpoint/collection`、`graph.endpoint/graph_name`）、`version` 数值、`point_count`/`node_count`（会漂移，只用于判断空库/异常缩水）、`message` 文案、本体 `current_version_id`。**怎么感知**：`ETag`+`If-None-Match` 便宜地发现「没变」；`version`；响应里的 `kb_version` 不一致就重拉；带 `expected_version` 的请求会收到 `409 kb_version_stale`。监控用 `GET /health`（免鉴权，逐依赖报 `ok/degraded/error/disabled`），它是部署级存活信号，**不能用它判断某个库能不能用**——那看 `KbDescriptor.state`。
