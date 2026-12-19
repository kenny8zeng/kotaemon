# 控制台 E2E 烟测（`scripts/smoke_console_flow.py`）

把「控制台建库 → 上传 → 索引 → API 验证 → 清理」这条人工验收路径固化成可复跑的脚本。
脚本只读参数或环境变量，不内置实例地址、密钥或 token；公开仓库里只出现占位地址。

## 跑法

前置：控制台地址、API 地址、API token（`GROVE_API_KEY`，或 `--api-key`）；默认上传
`scripts/sample_docs/01-return-refund-policy.md`。

```bash
export GROVE_API_KEY=...   # 部署方给，勿写进仓库
.venv/bin/python scripts/smoke_console_flow.py \
  --console-url https://grove-console.example \
  --api-url https://grove-api.example
```

常用参数：

| 参数             | 默认 / 环境变量                       | 说明                                           |
| ---------------- | ------------------------------------- | ---------------------------------------------- |
| `--console-url`  | `$GROVE_CONSOLE_URL`                  | Gradio 控制台入口                              |
| `--api-url`      | `$GROVE_API_URL`                      | Grove API 入口（与控制台是两套入口）           |
| `--api-key`      | `$GROVE_API_KEY`                      | API Bearer token                               |
| `--doc`          | `scripts/sample_docs/01-...policy.md` | 上传的样例文档（需 `.md`/`.txt`）              |
| `--query`        | `退货的运费由谁承担？`                | 发给 `POST /kbs/{id}/chat` 的问题              |
| `--kb-name`      | 随机 `smoke-console-<ts>`             | 临时索引名                                     |
| `--kb-id`        | 无                                    | 手动重启后带已有索引 id 继续                   |
| `--restart-cmd`  | 无                                    | 建库后执行的重启命令；缺省则打印 id 并停在该步 |
| `--restart-wait` | `1800`                                | 重启后等待 `/config` 出现新索引的秒数          |
| `--timeout`      | `900`                                 | 控制台调用 / 索引 SSE 的超时秒数               |
| `--keep`         | 关                                    | 保留索引与向量，不执行清理                     |

流程：建库 →（必要时重启并等 `/config` 加载新索引）→ 上传 → 按 fn_index 索引并等 SSE 完成
→ API 验证 `vectors.point_count > 0` 和 `/chat` 有引文答案 → `delete_index` → 复核 `GET /kbs`
与运行前一致。

退出码：`0` 全流程通过；`2` 建库后等待人工重启；`1` 失败。

## 新建集合必须重启控制台

控制台启动时把数据库里的索引加载进内存（`IndexManager.on_application_startup`）。控制台的
`create_index` 只写 SQLite，不会把新索引加到正在运行的 UI / `index_fn` 里；`delete_index`
也要求索引已经在内存里。因此：

- 给 `--restart-cmd`：脚本建库后执行命令，并轮询 `GET /config` 等新索引的 `index_fn` 出现。
  重启是部署动作（Dokploy redeploy、systemd、K8s 等），脚本不绑定具体平台。
- 不给 `--restart-cmd`：脚本建库后打印 `--kb-name`/`--kb-id` 并以退出码 2 停在该步。手动重启后
  带 `--kb-id <id>` 重跑即可继续（`--kb-name` 可省，脚本会从 `list_indices` 反查名字）。

## 上传后为什么走 `/queue/join`

命名端点 `/call/<api_name>` 只能直接调无 State 的函数。`index_fn` 的入参包含 `gr.State`
（`settings_state`、`user_id`），所以必须走队列：

1. 从 `GET /config` 的 `dependencies` 里找 `api_name` 以 `index_fn` 开头的依赖。Gradio 给同名
   函数依次命名 `index_fn`、`index_fn_1`…；脚本不猜后缀，而是按 `layout` 找到名字等于
   `--kb-name` 的 tab，再匹配该 tab 子树里的文件组件（依赖的 `inputs[0]`）。
2. `POST /queue/join`：`data` 为 `[files, "", false, null, null]`（两个 `null` 是 State 占位，
   由服务端按 `session_hash` 注入），带 `fn_index`、随机 `session_hash`、`trigger_id: null`。
3. `GET /queue/data?session_hash=...` 读 SSE 直到 `process_completed`。

建库与删库用 `/call/create_index`、`/call/delete_index`；上传用 `/upload`（multipart 字段
`files`）。

## 验证与清理

- `GET /kbs/{id}`：等 `vectors.point_count > 0`。
- `POST /kbs/{id}/chat`（`include_context: true`）：要求非空 `answer` 与非空 `citations`。
- 清理：`POST /call/delete_index {"data":[id]}`，并复核 `GET /kbs` 回到运行前的列表；`--keep`
  跳过这一步。
- 残余提示：服务端向量后端可能留下空 collection（如 qdrant `kh_index_<id>`）；上传文件留在
  控制台的 `GRADIO_TEMP_DIR`；控制台在下次重启前仍可能显示已删除的 tab。

## 常见坑

- **不重启就用新库**：`/config` 里还没有对应的 `index_fn`，`delete_index` 也会报索引不存在。
- **API token 作用域**：`GROVE_KB_IDS` 不含新库时，`GET /kbs/{id}` 返回 404（不是 403），脚本
  会提示检查作用域；`/chat` 还需要部署方配好 `GROVE_CHAT_*`。
- **两个入口别混**：把 `/kbs` 打到控制台地址会得到 404，控制台与 API 是两个独立入口。
- **文件类型**：临时索引的 `supported_file_types` 是 `.md, .txt`；其他后缀会被脚本提前拒绝。
- **`--restart-cmd` 不过 shell**：参数用 `shlex` 拆分；需要管道或 env 赋值时写
  `--restart-cmd "sh -c '...'"`。
- **`--keep`** 会留下库与向量方便人工看控制台；之后可带 `--kb-id` 再跑脚本清理，或手动调
  `/call/delete_index`。
