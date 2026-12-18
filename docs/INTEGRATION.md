# Grove 应用集成指南

面向**接入方开发者**：把 Grove 知识库接进你自己的应用服务。契约权威是 `grove-openapi.yaml`（7 个只读端点）。Grove 不能 import，只能走 HTTP。

## 1. 两条集成路径怎么选

|                        | 路径 A：走 Grove API                     | 路径 B：直连 Qdrant / FalkorDB                |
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

## 2. 快速上手（5 分钟）

跟部署方要 **origin**（每客户独立部署，是配置不是常量）和 **bearer token**（每应用一把）。走 B 还要另拿 Qdrant/FalkorDB 的**存储凭证**——另一套密钥，Grove 只告诉你要不要，不发值。

````bash
# 两个域名不要混：控制台（给人）与 API（给程序）是两个独立入口。
# 把 /kbs 打到控制台上只会得到 404，/openapi.json 还会返回 UI 自己的路径表。
export GROVE_API_BASE=https://grove-api.example.internal   # 部署方给，注意是 API 域名
export GROVE_API_KEY=grove_sk_xxx                          # 部署方给

# 1) 这个 token 能用哪些库；items[].kb_id 是后面所有请求的 id
curl -s "$GROVE_API_BASE/kbs" -H "Authorization: Bearer $GROVE_API_KEY"

# 2) 描述对象；把上次响应的 ETag 放进 If-None-Match，没变就是 304 且无 body
curl -s -i "$GROVE_API_BASE/kbs/2" -H "Authorization: Bearer $GROVE_API_KEY" \
    -H 'If-None-Match: W/"kb-2-v7-9f3a1c"'

# 3) 检索：query 是纯文本，向量由 Grove 自己算
curl -s "$GROVE_API_BASE/kbs/2/search" -H "Authorization: Bearer $GROVE_API_KEY" \
    -H 'Content-Type: application/json' \
    -d '{"query":"退货的运费由谁承担？","top_k":5}'
```text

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
````

你会用到的描述字段：`state`；`embedding.model`（B 必须照它 embed）；`vectors.{backend,endpoint,collection,dimension,distance}`；`graph.{enabled,endpoint,graph_name,node_label}`；`ontology.{formats,definition_url}`；`retrieval.{modes,default_top_k,max_top_k,max_query_length,supported_filters}`；`access.{direct_access_allowed,granted_legs}`。`collection`/`graph_name` 是**物理名，不能由 `kb_id` 推导**，照抄。

`vectors` 可为 `null`：该 kb 在当前后端实测不到向量腿时没有坐标可报，此时路径 B 不可用，走路径 A。
`vectors.backend` 是该部署配置的后端（由 `GROVE_VECTOR_BACKEND` 决定，可能是 `faiss` 或 `qdrant`，不是全局固定 qdrant）。

## 3. 必须理解的三个概念

**`state`** —— 用坐标之前先看它。

| state               | 含义                                      | 你该做什么                                                                 |
| ------------------- | ----------------------------------------- | -------------------------------------------------------------------------- |
| `ready`             | 可用                                      | 正常调用                                                                   |
| `rebuilding`        | 正在重建；坐标有效但内容在变              | 按 `503 kb_rebuilding` 的 `Retry-After` 重试                               |
| `migration_pending` | 向量出自旧 embedding 模型，**坐标已失效** | 不走 B；检索回 `503 kb_not_ready`，等重建并告警                            |
| `degraded`          | 某个腿不可用或为空                        | `point_count>0` 时检索照常（`degraded: true`）；=0 时回 `503 kb_not_ready` |

**`version`/`etag`** —— 缓存依据。`version` 是计数器，描述内容变了才 +1；`etag` 由它派生。缓存描述对象并分钟级轮询，带 `If-None-Match: <上次 ETag>`：`304` 表示没变，一次往返、无 body。`/search`、`/chat` 响应里的 `kb_version` 与缓存的 `version` 不同时立刻重拉。

**`access.direct_access_allowed`** —— 路径 B 的总开关，`false` 时只能走 A。`granted_legs` 逐腿授权：`vector`＝可直连 Qdrant，`graph`＝可直连 FalkorDB，`ontology`＝本体可用 RDF 形式消费。两个条件都满足才连；`endpoint` 填着但没授权也不算。

## 4. 错误处理（最容易踩的地方）

所有非 2xx 都是同一个信封，字段 `code`/`message`/`request_id`/`retry_after_seconds`/`details`。**按 `code` 分支，永不解析 `message`**；报障带上 `request_id`。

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

两条硬规矩：**404 不区分「不存在」和「无权限」，这是故意的**，别拿 id 去枚举；**`Retry-After` 与 `retry_after_seconds` 只在 `kb_rebuilding`/`kb_not_ready`/`rate_limited` 有值**，其余码重试无用。`/chat` 超时按 ≥120s 设，超时算「结果未知」而不是失败（可能已计费，重试要权衡）。

````python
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
```text

## 5. 路径 B 的正确用法

前提：`state == "ready"`、`access.direct_access_allowed` 为真、目标腿在 `granted_legs` 里、`vectors` 非 `null` 且 `vectors.backend == "qdrant"`（`vectors.backend` 是该部署配置的后端，由 `GROVE_VECTOR_BACKEND` 决定，可能是 `faiss` 或 `qdrant`，不是全局固定 qdrant）。

- 只用描述对象的坐标建连接：`vectors.endpoint`+`vectors.collection`；`graph.endpoint.host/port`+`graph.graph_name`。**描述对象里没有密码**，凭证线下交付，放你自己的环境变量。
- **query 必须用 `embedding.model` 那个模型 embed**，`embedding.revision` 也要对上。模型不同 → 不同向量空间 → 分数是噪声。`embedding.provider=local` 时模型在 Grove 进程里，你拿不到，只能走 A。
- **先校验维度**：`len(embed(query)) == vectors.dimension`，不等就是模型或配置用错，立刻停。分数方向跟 `vectors.distance` 走（`cosine` 越大越相似），不保证 0~1，不可跨库比较。
- `vectors` 为 `null` 时路径 B 不可用（该 kb 当前后端实测不到向量腿），走 A。
- `vectors.backend == "faiss"` 时路径 B 不可用：那是 Grove 进程内的本地文件，没有网络坐标。

```python
import os, requests
from qdrant_client import QdrantClient
from falkordb import FalkorDB

vectors, graph_info = descriptor["vectors"], descriptor["graph"]
assert vectors is not None, "vectors 为 null：该 kb 当前后端实测不到向量腿，走路径 A"
assert vectors["backend"] == "qdrant", "backend 是部署配置值；faiss 是进程内文件，路径 B 不可用"

def embed(text):
    response = requests.post(f"{os.environ['EMBEDDING_API_BASE'].rstrip('/')}/embeddings",
                             headers={"Authorization": f"Bearer {os.environ['EMBEDDING_API_KEY']}"},
                             json={"model": descriptor["embedding"]["model"], "input": [text]},
                             timeout=30)
    response.raise_for_status()
    return response.json()["data"][0]["embedding"]

query_vector = embed("退货的运费由谁承担？")
assert len(query_vector) == vectors["dimension"], "维度不符：模型或配置用错了"

client = QdrantClient(url=vectors["endpoint"], api_key=os.environ.get("QDRANT_API_KEY"))
hits = client.query_points(collection_name=vectors["collection"],   # 物理名，别用 kb_id 拼
                           query=query_vector, limit=5, with_payload=True).points
for hit in hits:
    print(hit.score, hit.payload["file_name"], hit.payload["text"][:40])

if graph_info["enabled"]:               # 图腿只有 chunk 节点，没有实体/关系节点
    graph = FalkorDB(host=graph_info["endpoint"]["host"], port=graph_info["endpoint"]["port"],
                     password=os.environ.get("FALKORDB_PASSWORD")).select_graph(
                         graph_info["graph_name"])
    rows = graph.query(
        f"MATCH (n:{graph_info['node_label']}) WHERE n.file_id = $fid "
        "RETURN n.biz_id, n.file_name, n.text",
        {"fid": hits[0].payload["file_id"]},
    ).result_set
````

`GroveChunk` 节点属性：`biz_id`、`text`、`file_id`、`file_name`、`page_label`、`collection`。

## 6. 常见误区

- **传了 `format=turtle` 却 406**：不会。`turtle`/`json` 总是可用；406（`code` 仍是 `invalid_request`）属于 `rdfxml`/`json-ld`，它们在可选组件缺失时不可用。选格式前先看 `ontology.formats`，别写死。
- **`include.vectors=true` 被拒（400）**：服务不回向量。要向量就自己 embed（路径 B）。
- **`filters.metadata` 被拒（400）**：只实现 `retrieval.supported_filters` 里的，当前是 `file_ids`。
- **`/chat` 回 503**：这个部署没配 `GROVE_CHAT_*`，`message` 点名缺哪个；`/search` 不受影响。
- **库里有文件却搜不到**：先看 `state`（`migration_pending`、空向量都回 `503 kb_not_ready`），再看是不是 `filters.file_ids` 收窄了范围，或 `min_score` 设太高。
- **传了 `mode=vector_rerank` 却 400**：`retrieval.modes` 没列它（重排不可用），改用 `vector`。

## 7. 变更与兼容承诺

**稳定**：端点与路径、`KbDescriptor` 及所有响应 schema（`schema_version` 只做加法，未知字段要忽略）、9 个错误码与错误信封、`404` 代替 `403` 的作用域隐藏语义。

**可能变**：坐标值（`vectors.endpoint/collection`、`graph.endpoint/graph_name`）、`version` 数值、`point_count`/`node_count`（会漂移，只用于判断空库/异常缩水）、`message` 文案、本体 `current_version_id`。**怎么感知**：`ETag`+`If-None-Match` 便宜地发现「没变」；`version`；响应里的 `kb_version` 不一致就重拉；带 `expected_version` 的请求会收到 `409 kb_version_stale`。监控用 `GET /health`（免鉴权，逐依赖报 `ok/degraded/error/disabled`），它是部署级存活信号，**不能用它判断某个库能不能用**——那看 `KbDescriptor.state`。
