# 部署

## 现在能用的（阶段一，单机，无容器）

**启动步骤不在这里重复**，只有一份：[`docs/runbook.md` §1「起服务」](runbook.md)。
那里覆盖 `uv sync` → `.env` → `seed` → `pytest` → 三种跑任务的方式（含 Temporal 三终端）。

这份文件只回答 runbook 不回答的问题：**部署形态是什么、环境变量有哪些、上容器该怎么改**。

部署形态：**一个 worker 进程 + 一个 Temporal dev server + 一个 SQLite 文件**。
三个 MCP server 是 worker 按需拉起的 stdio 子进程，不需要单独部署。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | DashScope compatible-mode | OpenAI 兼容端点 |
| `LLM_API_KEY` | 空 | 空则只能跑 `--scripted` |
| `LLM_MODEL` | `qwen-plus` | |
| `TEMPORAL_HOST` | `localhost:7233` | |
| `DUTYPILOT_TASK_QUEUE` | `dutypilot` | Temporal task queue |
| `DUTYPILOT_DB` | `data/dutypilot.db` | 单库，WAL |
| `DUTYPILOT_FILES_ROOT` | `seeds/files` | 沙箱文件根 |
| `DUTYPILOT_OPERATOR` | `duty.supervisor` | 值班人 |
| `DUTYPILOT_OPERATOR_QUEUE` | `SVC-L1` | 值班人所在队列 |
| `MAX_STEPS` / `MAX_COST_CNY` / `MAX_DURATION_SEC` | 25 / 0.15 / 480 | 预算默认值 |
| `APPROVAL_TIMEOUT_SEC` | 600 | 审批超时（超时即拒） |
| `LLM_PRICE_INPUT_PER_M` / `LLM_PRICE_OUTPUT_PER_M` | 0.8 / 2.0 | 成本估算单价（元/百万 token） |
| `DUTYPILOT_SCRIPTED_DELAY` | 0 | 假模型每步延迟秒数，演练用 |

**没有硬编码的密钥与绝对路径**：数据库路径、文件根、审批人全部来自环境变量并有仓库内默认值；
`servers/common/db.py:REPO_ROOT` 由 `__file__` 推导。

## 阶段二：容器化（未实现，方案在此）

目标：`docker compose up -d` 之后，Temporal UI、Jaeger、三个 MCP 全部可达，
评测能在干净环境复现。下面是落地时按顺序做即可的方案，不是承诺。

### 服务清单

| 服务 | 镜像 | 端口 | 备注 |
|---|---|---|---|
| `temporal` | `temporalio/auto-setup:1.24` | 7233 | 需要 `postgres` |
| `postgres` | `postgres:16-alpine` | 5432 | Temporal 自己的库，**不是**业务库 |
| `temporal-ui` | `temporalio/ui:2.26` | 8080 → 8233 | |
| `jaeger` | `jaegertracing/all-in-one:1.57` | 16686 / 4317 | OTLP gRPC 收 trace |
| `mcp-ticket` | 本项目 | 8001 | `MCP_TRANSPORT=streamable-http` |
| `mcp-files` | 本项目 | 8002 | 挂 `reports` volume |
| `mcp-calendar` | 本项目 | 8003 | |
| `worker` | 本项目 | — | `python -m durable.worker`，连上面三个的 HTTP 端点 |
| `runner` | 本项目（一次性） | — | `python -m eval.run -k 3` |

### 需要改的代码点

1. **MCP 传输**：三个 `server.py` 现在只有 stdio。
   加一层入口判断——`MCP_TRANSPORT=streamable-http` 时用 `mcp.run(transport="streamable-http", port=...)`，
   同时 `agent/mcp_client.py:ToolPool` 要支持"按 server 分别用 stdio 或 HTTP"，
   由 `DUTYPILOT_MCP_TICKET_URL` 之类的变量决定。
2. **业务库**：现在 SQLite 的 `connect()` 到处都是，换 Postgres 要抽 `servers/common/db.py` 的连接工厂。
   注意 `BEGIN IMMEDIATE` 与 WAL 的语义在 PG 上不存在，事务边界要重写。
3. **追踪**：`activity` 里给 `LLMClient.chat` 与 `ToolPool.call` 各包一个 span，
   `trace_id` 直接用作 OTel trace id，这样 Temporal UI 与 Jaeger 能对上。
4. **健康检查**：每个 MCP 容器加一个 `GET /healthz`，worker 起不来要能看出是哪个 server 没就绪。

### 阶段的验收（对应第 11 章阶段二）

- `docker compose up -d` 全绿，`docker compose ps` 无 unhealthy
- `curl localhost:8001/mcp` 能 `tools/list`
- Temporal UI 里能看到一个真实的 `DutyTaskWorkflow`，含 activity 重试历史
- Jaeger 里一个任务一条 trace，包含 LLM 调用与每次工具调用
- 50 条全量评测跑通，`results/benchmark.md` 更新
- 在没装 Python 的干净机器上按 `docs/deploy.md` 能跑起来

## 运维要点

### 崩溃恢复

不需要人工介入。worker 挂了 Temporal 会把 activity 排到别的 worker（或重启后的 worker）。
因为 `trace_id = workflow_id`，重放的工具调用会命中幂等键，副作用不会重复。
复现步骤见 `docs/runbook.md` 第 4 节。

### 数据备份

一个文件：`data/dutypilot.db`。备份前先 `PRAGMA wal_checkpoint(TRUNCATE)`，
或者连 `-wal` / `-shm` 一起拷。审计表（`ticket_event`、`approval`、`notification`）只追加，是还原依据。

### 扩缩容

worker 可以多开（Temporal 自己分配 activity），但**同一个 workflow 的 activity 不会并行**，
所以扩 worker 提升的是吞吐不是单任务速度。
MCP server 是每个 worker 拉一份子进程，多开 worker 就是多份子进程——SQLite 那边靠 `busy_timeout` 扛，
超过 4 个 worker 就该上 Postgres 了。

### 成本

预算在 `agent/budget.py` 硬卡：步数、金额、时长任一耗尽即停。
金额按累计 token 重算，不要用增量累加（浮点漂移会让实际花超预算 3–5%）。
`MAX_COST_CNY=0.15` 是按 `qwen-plus` 单价（输入 0.8 / 输出 2.0 元每百万 token）算的，
换模型要同步改 `LLM_PRICE_*`，否则预算形同虚设。