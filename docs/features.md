# 功能清单

**这份文件是目录页，不是证据。** 每条的验证命令、输出、trace 在
[`docs/self-check-phase1.md`](self-check-phase1.md) 对应章节（§1–§14），本文件不再重复抄结论。

## A. 工具层（3 个 MCP server，16 个工具；模型可见 15 个）

| 服务 | 工具数 | 内容 |
|---|---|---|
| `servers/ticket/server.py` | 11（模型可见 10） | `list_tickets` / `get_ticket` / `list_events` / `search_similar` / `add_note` / `update_status` / `reassign` / `create_change` / `notify_customer` / `notify_internal` / `get_audit_snapshot`（观测面，不暴露给模型） |
| `servers/files/server.py` | 3 | `list_dir` / `read_file` / `write_report`（沙箱内，越界拦截） |
| `servers/calendar/server.py` | 2 | `check_slot` / `create_event` |

每个工具都有 JSON Schema 参数与统一错误码（`INVALID_ARG` / `PERMISSION_DENIED` / `NOT_FOUND` /
`ILLEGAL_TRANSITION` / `WINDOW_VIOLATION` / `PATH_ESCAPE` / `UPSTREAM_ERROR`）。
岗位语义与状态机见 [`business-spec.md`](business-spec.md)。证据：self-check §2。

## B. 门卫层（`policy/`，纯函数、无 IO）

- 风险分级：`READ_ONLY`（8 项，无副作用，唯一真源）⊂ `LOW_RISK`（11 项）⊂ 其余一律高危
- 恒审 4 个动作（`ALWAYS_APPROVAL`）：`reassign` / `create_change` / `notify_customer` / `calendar.create_event`
- 状态变更分级（`_assess_status_change`）：`resolved`/`escalated` 恒审 → P0 恒审 → 客户价值 >100 万恒审
  → `pending_followup` 作为"补偿标记"自动放行 → 其余自动放行
- **未登记的动作 fail-closed**：不在任何名单里 = 按高危送审，不是放行
- 变更窗口硬约束（`policy/permissions.py`）：仅 22:00–02:00 可执行，白天写入返回 `WINDOW_VIOLATION`
- 策略写死在代码里，**不在 prompt 里**，模型改不动自己（ADR 0003）

证据：self-check §4 / §9；口径：`business-spec.md` §6。

## C. Agent 层（`agent/`）

`loop.py`（353 行主循环，每步 policy → 工具 → 记账）/ `llm.py`（205 行 OpenAI 兼容客户端，
含网关级重试）/ `mcp_client.py`（工具池 + 别名归一 + `AGENT_HIDDEN_TOOLS`）/ `prompt.py`
（system + 每步 user prompt，不含任何阈值）/ `budget.py`（步数/成本/时长三闸门，**任务级覆盖全局**）。

## D. 持久化层（`durable/`，可选）

Temporal：`workflows.py` 纯编排（`trace_id = workflow_id`）/ `activities.py` 真 IO /
`worker.py` / `start.py`。崩溃重投不重复副作用，证据：self-check §6（含真强杀演练）。

## E. 评测体系（`eval/`）

30 条基线（single 8 / dual 8 / triple 8 / inject 6）+ 4 条 smoke；`grader.py` 10 类失败码归因；
`mock_approver.py`（经审批通道契约写库）；`ablate.py` 4 配置消融；`validate.py` 静态校验
（`expect` 键必须有实现，防"永真断言"）；`scripted.py` 假模型（无 API Key 也能跑通管道）。

数字只维护在 [`results/benchmark.md`](../results/benchmark.md)。

## F. 文档与交付

`README` / `architecture` / `business-spec` / `failure-taxonomy` / `runbook` / `deploy` /
`self-check-phase1` / `SESSION-HANDOFF` / `adr/0001–0005`。

## G. 明确不做（阶段一）

| 不做 | 为什么 |
|---|---|
| Web UI / 管理台 | 演示走终端；UI 会让人把注意力放到"好不好看"而不是"门卫有没有生效" |
| 多租户 | 数据模型无租户维度；加了就必须回答"策略按租户覆盖"，那是另一个项目 |
| 流式输出 | 与评测无关；token 按整轮记账 |
| 向量检索式 SOP 匹配 | 关键词匹配够用（6 篇 SOP）；换向量会让"为什么挂这条 SOP"不可解释 |
| Postgres | 阶段一单机；SQLite + WAL 在 3 个 MCP 子进程 + worker 并发下已验证不锁 |
| 容器化 / Jaeger / streamable HTTP MCP | 阶段二，方案见 [`deploy.md`](deploy.md) |
| 真实邮件/短信网关 | `notify_customer` 只落库；外发不可回滚，演示不需要 |
| 审批人身份认证 | 经 `human_channel.record_decision()` 写 `decider`，换通道只改这一处；接 SSO 是集成工作 |
