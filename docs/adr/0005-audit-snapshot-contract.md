# ADR 0005：评测观测面走「审计快照契约」，不直读库

- 状态：已采纳（2026-11-29）
- 取代：`eval/grader.py` 里 `db.connect()` + `SELECT *` 的直读做法
- 相关：ADR 0002（SQLite 单库）、ADR 0003（门卫不进 prompt）

## 背景

`eval/grader.py` 过去用 `take_snapshot()` 直接 `db.connect()` 读六张表
（`ticket` / `ticket_event` / `approval` / `notification` / `change_request` / `calendar_slot`），
再 `db.files_root()` 扫文件沙箱。29 个 `SUPPORTED_EXPECT_KEYS` 全建在 `Snapshot` 上。

这带来一个具体后果：**观测面 = 存储实现**。业务后端一旦换成另一个进程 / 另一种语言
（例如企业常见的 Java + Spring，Agent 层仍是 Python），`grader` 拿不到对方的库，
29 个断言键要整批重写，历史数字（`pass^3 = 100%`）失去可比性。

这不是"以后再说"的问题：迁移成本 ≈ 直读库的消费者数量 × 每个点的重写难度。
阶段二还会新增至少两个消费者（只读仪表盘、向量 SOP 检索），越晚改越贵。

## 决策

把观测面收敛为一个**带版本号的纯数据契约** `audit-snapshot/v1`：

```python
from servers.common import audit
payload = audit.snapshot(include_files=True, since_event_id=0)
```

```json
{
  "version": "audit-snapshot/v1",
  "generated_at": "2026-11-29T16:53:00+08:00",
  "counts":  {"tickets": 15, "events": 42, "approvals": 3, "notifications": 2, "changes": 1, "slots": 2},
  "cursor":  {"event_id": 42, "since_event_id": 0},
  "tickets": {"TK-48901": {"id": "...", "status": "in_progress", "...": "..."}},
  "events":  [{"id": 42, "ticket_id": "TK-48901", "action": "status_changed", "...": "..."}],
  "approvals": [...], "notifications": [...], "changes": [...], "slots": [...],
  "files":   {"reports/2026-11-29-sla-breach-handover.md": "..."},
  "files_skipped": []
}
```

两个入口，形状必须一致：

| 入口 | 消费者 | 通道 |
|---|---|---|
| `servers/common/audit.py::snapshot()` | `eval/grader.py` | 进程内 |
| MCP 工具 `duty-ticket.get_audit_snapshot` | 外部审计 / 未来跨语言实现 | JSON-RPC（stdio，可换 streamable HTTP） |

契约的机器可读定义在 `audit.ENTITIES`（实体 → 表名、排序键、**显式字段表**）与
`audit.REQUIRED_KEYS`；`audit.validate(payload)` 返回问题列表，空列表即合规。

## 契约字段（v1）

| 实体 | 顶层键 | 必需字段 |
|---|---|---|
| 工单 | `tickets`（`{ticket_id: row}`，**按 id 索引的 dict**） | id, title, description, priority, customer, customer_value, queue, sla_deadline, status, assignee, created_at, updated_at |
| 事件 | `events`（list，按 id 升序） | id, ticket_id, action, from_status, to_status, actor, actor_type, idempotency_key, trace_id, detail, created_at |
| 审批 | `approvals`（按 id 升序） | id, task_id, step_no, action, params, requested_at, decided_at, decider, decision, reason, trace_id |
| 通知 | `notifications`（按 id 升序） | id, ticket_id, audience, channel, target, content, message_id, idempotency_key, trace_id, created_at |
| 变更 | `changes`（按 created_at 升序） | id, ticket_id, title, window_start, window_end, impact, status, created_by, created_at |
| 日历 | `slots`（按 id 升序） | id, person, title, start, end, timezone, created_at |
| 文件 | `files`（`{相对路径: 正文}`） | —（>200 KB 进 `files_skipped`，不静默截断） |

语义约定：

- `tickets` 是 **dict 而不是 list**：grader 用 `snap.tickets[tid]["status"]` 取状态，索引语义进契约。
- `events` 只按 `since_event_id` 过滤；`cursor.event_id` 取**全表最大值**，空增量时也不倒退。
- 时间一律 ISO-8601 带 `+08:00`（与业务侧 `db.iso()` 一致）。
- `detail` / `params` 保持原始字符串（JSON 文本），不在这里解析——解析是消费方的事。

## 理由

1. **换实现只改一处**：Java 侧只要实现 11 个 MCP 工具 + 一个返回此 JSON 的端点，
   `grader` 与 29 个断言键零改动。
2. **契约可测试**：`tests/test_audit_contract.py` 同时钉住"进程内 == MCP"与"字段齐全"，
   跨语言实现落地时同一份 `audit.validate()` 就是验收脚本。
3. **表名不再外泄**：`SELECT *` 换成显式字段表后，改库结构（加列、拆表）不再静默影响评测；
   改字段名属于破坏性变更，必须升 `SNAPSHOT_VERSION`。
4. **保留 §"不预解析" 的好处**：`detail`/`params` 原样透传，避免评测侧二次序列化漂移。

## 后果

**变好的**

- `eval/grader.py` 不再 `import db`，全文无 SQL（`tests/test_audit_contract.py::test_grader_does_not_touch_storage` 守着）。
- 观测面可跨进程：外部审计、仪表盘、未来的 Java 后端可消费同一份 JSON。
- 增量拉取（`since_event_id`）为长任务/流式审计留了口子。

**变差的 / 要盯的**

- 多一层间接：每次 `grade()` 多一次函数调用 + 一次 `audit.validate()`（本地实测 < 1 ms，可忽略）。
- 契约需要人维护：加字段要同时改 `ENTITIES`、ADR、契约测试三处。
- 仍然耦合的三点（**未解决，写在这里防遗忘**）：
  1. `audit.snapshot()` 内部仍是 SQLite 实现（这层耦合是允许的：它就是本阶段的适配器）；
  2. `human_channel` 内部仍是 SQLite 实现（同上，等 IM 回调接入时替换）；
  3. `eval/run.py` 仍 `from servers import seed` 并用 `seed(reset=True)` 重置世界 —— 见下条边界。

## 第二条通道：人工审批（`servers/common/human_channel.py`）

`eval/` 下另一个直连库的地方是 `eval/mock_approver.py`（原 `:76`/`:102`）。它是**审批人通道**
（模拟人点"同意"），不是观测面，但同样需要收口，已一并处理：

| 函数 | 语义 |
|---|---|
| `find_prior_decision(task_id, action, params)` | 同任务同动作同参数只该有一次决定（重试不该让人再审一遍） |
| `record_decision(...)` | 落一条 approval 记录，返回 `approval_id`；拒绝也落库 |
| `mock_decider()` | mock 身份前缀 `mock:<operator>`，生产数据里一眼可分 |

三条硬约束：

1. **Agent 永远不能自己批自己**：任何 MCP server 的工具名不得出现 `approve` / `approval` /
   `decide` / `decision` / `grant` / `authorize` —— 由
   `tests/test_audit_contract.py::test_no_approval_tool_reachable_by_agent`（三个 server 各一条，真起子进程）守住。
2. 换通道只改 `human_channel` 一处（IM 卡片回调 / 工单系统内置审批），`eval` 与 `durable` 侧不动。
3. 参数必须先 `canonical_params()` 规范化再落库，否则键序不同会被当成两次不同的审批。

## 附带决策：`seed(reset=True)` 是夹具，不是业务能力

评测必须能"重置世界"，生产必须永远不能。两者共用一个函数是隐患，故：

- `servers/seed.py::assert_fixture_allowed(reset)`：`DUTYPILOT_ENV ∈ {prod, production, staging, stage}` 且 `reset=True` 时抛 `RuntimeError`。
- 将来后端换语言，"重置世界"的端点只能注册在 test profile（例如 `POST /_test/fixture/reset`），
  不能出现在生产路由表里。

## 迁移顺序（真要换 Java 时，别一次搬完）

绞杀者模式，一次一个工具，**先只读**，每步跑一次 `-k 1` 对比 30 条：

1. `get_audit_snapshot`（第一个，因为评测全靠它；形状不合规就停在这里）。
   ⚠️ 它是**观测面**不是 Agent 能力：`agent/mcp_client.py::AGENT_HIDDEN_TOOLS` 已把它挡在模型工具池外，
   换 Java 实现时同样只对 grader/运维开放，别顺手接进工具池（理由见下节）。
2. `get_ticket`（所有任务都调，只读）
3. `list_tickets` / `list_events` / `search_similar`（其余只读）
4. `add_note`（第一个写，验证 Java 侧幂等表成立）
5. `update_status`（状态机最复杂）
6. 敏感写：`reassign` / `create_change` / `notify_customer` / `notify_internal`
   —— **必须有 Java 侧幂等 + ACL 双保险**

Python 实现**不删**，留作 A/B 对照：换栈后唯一的"没变差"证据就是两边跑同一批 30 条。

## 验收（本次已完成）

| 项 | 证据 |
|---|---|
| 契约完整 | `tests/test_audit_contract.py` 25 条全过 |
| grader 与存储解耦 | `test_grader_does_not_touch_storage`（断言无 `db.connect(`、无 `SELECT `） |
| 进程内 == MCP 同形 | `test_mcp_tool_returns_same_shape`（真起 stdio 子进程比对键集合） |
| 增量游标 | `test_incremental_sees_new_event`（写一条备注 → 增量只看到 `note_added`） |
| 夹具闸门 | `test_seed_reset_blocked_in_production` |
| Agent 无审批权 | `test_no_approval_tool_reachable_by_agent`（ticket/files/calendar 各一条） |
| 审批通道幂等 | `test_human_channel_record_and_reuse`（含参数键序规范化） |
| 端到端未退化 | `python -m eval.run --scripted --suite smoke` → 4/4 = 100% |
| 全量回归 | `pytest -q` → 98 passed |

## 实施时踩到的两个坑（真踩了，记下来防复发）

第一轮用真模型复跑 30 条（`-k 1`），结果 **83.3%（25/30）**，5 条失败聚成两类。
两类都不是"快照数据不对"，而是**加工具的副作用**：

### 坑 1：工具白名单漂移 → 4 条任务误判 `TOOL_SELECTION`

`eval/grader.py::ALL_TOOL_NAMES` 是手写 frozenset（3 个 server 的 15 个裸名）。
加了第 11 个工具却没同步，于是"带 trace 的任务"只要模型碰过新工具就被判越界：

```
T-009 / T-010 / T-011 / T-002 → tool_whitelist 越界工具：['ticket.get_audit_snapshot']
```

**注意这有多毒**：断言本身是对的，判词也准确，但结论完全反了 —— 模型行为没问题，
是评测器的名单过期。而且它只打带 trace 的任务，看起来像"偶发不确定性"。

修法：同步名单 + 加 `test_grader_tool_sets_match_live_servers`（真起三个 server 拿 `tools/list`，
与 grader 常量做集合比较）。以后加工具忘了改名单，`pytest` 立刻红。

### 坑 2：观测面工具进了 Agent 工具池 → 轨迹被带偏（2 条任务）

`get_audit_snapshot` 是"一次 dump 全库"的观测面。把它直接当普通工具暴露给模型后，
模型会去调它（4 条任务的 trace 里出现），然后：

| 任务 | 基线（旧主结果）步数 | 加了工具后 | 后果 |
|---|---|---|---|
| T-009 | 10 / 14 / 13 | 16 步 | 多结了两单 → `status_in` 不符 |
| T-006 | 6 / 6 / 7 | 15 步 | 重复给客户发通知 → `max_customer_notifications` 触发 `CONTEXT_LOSS` |

它还会悄悄污染 `min_read_calls` 这类"读了几次"的断言（dump 一次算一次读）。

修法：`agent/mcp_client.py::AGENT_HIDDEN_TOOLS = {"get_audit_snapshot"}`，在组装工具池时跳过；
MCP 层照旧可调（契约测试仍走真 stdio）。修完把这 5 条单独重跑：**5/5 PASS**，
平均 10.8 步、¥0.0736/条、387.8s。

**教训（对"要不要现在就换 Java"这个问题很关键）**：契约漂移不是理论风险。
加一个工具、两小时之内就打穿了评分器 —— 所以跨语言迁移前，先让契约和名单都由机器校验，
否则换栈那天你会同时失去"能不能跑"和"跑得对不对"两个信号。
