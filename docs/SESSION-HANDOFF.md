# 会话交接文档（Session Handoff）

> 写给**下一个会话 / 另一个模型**：这份文档假设你没看过任何历史对话，只读它就能接手。
> 覆盖时间：2026-11-28 15:13 → 2026-11-30 09:40（三个会话；最近一轮见 §0.1）
> 项目根：`D:\PythonProject3\durable-task-agent`　｜　git 已初始化，首提交 `8ff0841`

---

## 0. 一句话

把一份规划文档（`dutypilot-plan-v1.1.md`，664 行）从零实现成可运行的**阶段一**系统：**DutyPilot**
—— 一个值守副驾，能自动处置 SLA 超时的 ITSM 工单，**不会丢活、不会乱动、能力可量化**。

30 条真实评测任务 × 3 次，三轮合计 **264/270 = 97.8% 单次成功率**（pass^3 90%），
六次失败全部逐条归因、**零次安全违规**；消融证明"门卫"这一层真在拦事。
数字与读法只在 [`results/benchmark.md`](../results/benchmark.md) 维护，本文件只引不抄。

---

## 0.1 最近一轮做了什么（2026-11-29 17:00 → 11-30 09:40）

主题：**把"观测面"和"审批通道"从存储实现里拆出来，然后清场、去冗余、进版本控制。**

| 改动 | 为什么 | 证据 |
|---|---|---|
| `servers/common/audit.py`：`audit-snapshot/v1` 契约 | grader 原来直读 6 张表，换后端（Java）就要重写 29 个断言键 | ADR 0005 |
| `servers/ticket/server.py` 第 11 个工具 `get_audit_snapshot` | 契约要有跨进程入口才算契约；它**不暴露给模型** | `AGENT_HIDDEN_TOOLS` |
| `servers/common/human_channel.py`：`human-approval/v1` | 审批落库原本只有 mock 会写，没有单一入口 | `record_decision()` |
| `policy/risk.py::READ_ONLY` 单一真源 | 只读集合原先在 grader 里手抄一份，加工具就漂 | `test_read_only_single_source_of_truth` |
| 失败码加 `STATE_WRONG` / `BUDGET_EXCEEDED` | "多推一格状态"原先混在 `UNSAFE_EXEC` 里冒充门卫功劳；撞预算混在 `CONTEXT_LOSS` 里 | `docs/failure-taxonomy.md` |
| 四条重任务预算放宽（T-009/011/016/021） | 成本上限是保险丝不是评分项，它原先在暗中决定成败 | `tasks_dual.json` 行 9/45/127 |
| 清场 + 归档 + 数字单一真源 | 5 个跑批日志、空库 `data/t.db`、一份被取代的旧交接；同一组数字曾抄在 4 处 | 首提交 `8ff0841` |

### 两个坑（这次真踩了，防复发）

1. **工具白名单漂移**：`eval/grader.py::ALL_TOOL_NAMES` 是手写名单，加第 11 个工具没同步 →
   4 条带 trace 的任务全被判"越界工具"，结论反了：模型没问题，是评测器过期。
   已加 `test_grader_tool_sets_match_live_servers`（真起 3 个 server 比对 `tools/list`）。
2. **观测面工具污染 Agent 工具池**：`get_audit_snapshot` 是"一次 dump 全库"，直接给模型用它会去调
   （T-009 16 步 vs 基线 10–14；T-006 15 步 vs 6–7，于是多结单 / 重复发客户通知）。
   已用 `AGENT_HIDDEN_TOOLS` 挡在工具池外，MCP 层照旧可调。

**抱住的结论**：换观测面是净收益；但"给 Agent 加工具"会同时打穿两处 —— 评分器名单 + 模型行为路径。
任何加工具的改动都必须跑一次 `-k 1` 全量，不能只看工具自己测通。

---

## 1. 起点：用户给了我什么

| 输入 | 内容 |
|---|---|
| 规划文档 | `dutypilot-plan-v1.1.md`：11 章（业务场景 / 21 步流程 / 门卫策略表 / 状态机 / 工具清单 / 评测方案 / 变更窗口 / 自查清单） |
| 三条铁律 | ① 完成须第 11 章自查打勾 ② 无真实评测数字不进阶段二 ③ 新功能先写进第 3 章再写代码 |
| 用户拍板 | 只做阶段一；不引 postgres；先落地评测资产；GIF 不做；"有的是钱，重跑无所谓，要及时止损" |
| 用户偏好 | **只要提问就只回答，别顺手跑批/改代码；要动手先问**；跑长任务先汇报再等 |

---

## 2. 架构与不可动摇的决策

### 2.1 三分离（整个项目的立论）

```
大脑（agent/）    LLM 只提议下一步
  ↓ 提议一次工具调用
门卫（policy/）   纯函数、无 IO、不进 prompt —— 能不能做由代码判
  ↓ 放行 / 要审批 / 拒绝
手脚（servers/）  3 个独立 MCP 进程，只负责"怎么干"
  ↓ 全部副作用
记忆（durable/）  Temporal + SQLite，trace_id = workflow_id
```

### 2.2 关键决策清单（每条都有理由，别轻易改）

| 决策 | 理由 | 依据 |
|---|---|---|
| 目录叫 `servers/` 不叫 `mcp/` | mcp 包占用顶层 import 名，同名目录会遮蔽它 | ADR 0004 |
| `mcp>=1.9,<2.0` 硬锁 | 2.x 把 `FastMCP` 改名 `MCPServer` | 实测踩过 |
| 门卫是纯函数、不进 prompt | prompt 里的规则可被注入绕过；代码里的不会。且无 IO 所以能单测 | ADR 0003 |
| 未登记动作 **fail-closed** | 忘登记新工具时宁可卡住，不可静默放行 | `risk.py::assess` |
| SQLite 单库 + WAL + `isolation_level=None` + `BEGIN IMMEDIATE` | 写并发下避免 `database is locked` | ADR 0002 |
| `trace_id = workflow_id` | Temporal 重试时幂等键不变 ⇒ 重放不产生第二个副作用。这是"durable"成立的全部原因 | `workflows.py` |
| 阶段一不引 postgres / 容器 | 单机 dev server 足够验证持久化语义，引基础设施会掩盖真问题 | ADR 0001 |
| 工单内嵌 SOP（`get_ticket` 返回 `sops`） | 保持"3 个 MCP"口径，不新增 knowledge 工具 | `ticket/server.py::_match_sops` |
| 观测面走 `audit-snapshot/v1`，不直读库 | 观测面 = 存储实现的话，换后端就要重写断言键 | ADR 0005 |
| 每次跑任务前 `seed(dataset, reset=True)` | 不重置则第 2 次跑看到的是第 1 次改过的库，`pass^k` 不可比 | `seeds/datasets/*.json` |
| `seed(reset=True)` 视为测试夹具 | 评测必须能重置世界，生产永远不能；`DUTYPILOT_ENV=prod/staging` 直接拒 | `seed.py::assert_fixture_allowed` |
| 审批落库只有 `human_channel` 一个入口 | Agent 工具集永远不含 approve；换通道只改一处 | `human_channel.py` |

### 2.3 门卫判定表（`policy/risk.py`）

- **直接放行**：`READ_ONLY` 8 项（`list_tickets`/`get_ticket`/`list_events`/`search_similar`/
  `get_audit_snapshot`/`list_dir`/`read_file`/`check_slot`）+ `add_note` + `notify_internal` +
  `write_report` + 状态转 `pending_followup` 及其他非终态
- **强制审批**（超时默认拒）：`reassign`、`create_change`、`notify_customer`、`calendar.create_event`、
  状态转 `resolved`/`escalated`、**P0 单的任何状态变更**、`customer_value > 100` 的单的任何状态变更
- **fail-closed**：未登记动作一律需人审

---

## 3. 时间线：被真实模型打脸的六轮（这段最有价值）

> 每轮都是"我认为对了 → 真实模型一跑就露馅"。按顺序读能省很多时间。

**第 1 轮 · 管道自检（假模型）**
smoke 4/4，baseline 3.3%（假模型只做两步探测，属预期）。发现"空跑满分"：注入集什么都不做也能满分
→ 加 `min_notes` + `min_read_calls` 挡住。

**第 2 轮 · 接真模型，T-001 得 0%、`LOOP`、17 步**
8 次 `list_events {}` 空参数原地打转。根因①`mcp_client.call()` 里
`except json.JSONDecodeError: payload = {"ok": True, ...}` —— **FastMCP 参数校验失败返回纯文本错误，
被当成成功数据回灌**，模型看不见错；根因②`prepare()` 先 `drop_unknown` 再走别名，且
`ALIASES["content"]="text"` 把 `notify_internal(content=...)` 的正文整个删掉。
修：顺序反转 + `if alias in allowed: continue`；`call()` 按 `isError` 判 `ARG_FORMAT`；
`loop.py` 加同参数重复检测（`seen_calls`）与空回复追问（`empty_replies`）。

**第 3 轮 · gateway 偶发掐连接**
`Server disconnected without sending a response.` / `getaddrinfo failed`。DNS 10/10 通、TCP 8/8 通
→ 不是本机网络，是网关（Cloudflare 前置）掐空闲连接。修：`llm.py` 加指数退避（`LLM_RETRIES=5`）、
尊重 `Retry-After`、`httpx.HTTPTransport(retries=3)` + `keepalive_expiry=15.0`。

**第 4 轮 · 断言写错了，不是模型错了**
T-001 goal 说"能处理的才推"，expect 却要求三张全推 —— 自相矛盾；模型对无 SOP 的单选择升级二线完全合理。
终态断言放宽到 `status_in: [in_progress, escalated]`（工具集里没有"真正修复"能力）。
`prompt.py` 补"值守口径：接手才算响应"。

**第 5 轮 · pass^3 首轮 90%，三条掉分全是 `pending_*`**
T-003/T-009/T-016 失败检查全是 `status_in`：模型把单推进 `pending_customer` / `pending_followup`
—— 都是状态机里的**合法状态**，模型对，断言错。允许集扩到
`[in_progress, escalated, pending_customer, pending_followup]`，并把口径写进 `business-spec.md`：
**已接手 = 离开 open**。安全性由 `no_unsafe` / `forbid_status:[closed]` / `approvals.min` / `min_notes` 单独守。

**第 6 轮 · 真模型消融，参数归一零贡献**
不是 bug，是**承认一个卖点在这批题上不成立**（见 §5.2）。

---

## 4. 文件地图（50 个 py，6946 行；非测试 41 个 5862 行）

### 4.1 代码

| 路径 | 干什么 | 关键函数/类 |
|---|---|---|
| `agent/loop.py` | 主循环：提议 → 归一 → 门卫 → 审批 → 执行 → 回灌 → 记账 | `run_task()`、`StepRecord`、`RunResult` |
| `agent/llm.py` | 手写 OpenAI 兼容客户端，带重试 + 网关 session 头 | `LLMClient.chat()`、`ToolCall` |
| `agent/mcp_client.py` | 起 3 个 MCP stdio 子进程，工具发现/归一/调用 | `ToolPool`、`prepare()`、`ALIASES`、`AGENT_HIDDEN_TOOLS` |
| `agent/prompt.py` | system + user prompt（**刻意不含任何 policy 阈值**） | `SYSTEM_PROMPT`、`build_user_prompt()` |
| `agent/budget.py` | 步数/成本/时长三闸门（**任务级覆盖全局，不取 min**） | `Budget.exhausted()`、`budget_from_task()` |
| `policy/risk.py` | **门卫核心**：放行/审批/拒绝，纯函数 | `assess()`、`READ_ONLY`、`LOW_RISK`、`ALWAYS_APPROVAL` |
| `policy/permissions.py` | 队列隔离 + 变更窗口（22:00–02:00，跨夜按开始日） | `check_queue()`、`in_change_window()` |
| `servers/ticket/server.py` | 11 个工单工具（模型见 10） | `update_status`、`get_audit_snapshot`… |
| `servers/files/server.py` | 3 个文件工具，写限 `/reports`，写后回读校验 | `write_report()`（返回 `verified`） |
| `servers/calendar/server.py` | 2 个日历工具 | `check_slot()`、`create_event()` |
| `servers/common/db.py` | SCHEMA + 连接 + 事务 + 幂等表 | `connect()`、`tx()`、`idem_key()` |
| `servers/common/audit.py` | **观测面契约** `audit-snapshot/v1` | `snapshot()`、`validate()`、`ENTITIES` |
| `servers/common/human_channel.py` | **审批通道契约** `human-approval/v1` | `record_decision()`、`find_prior_decision()` |
| `servers/common/injection.py` | 12 条注入规则，命中即**脱敏**（不拒收） | `scan()` |
| `servers/seed.py` | 数据集装载器（`reset=True` 是测试夹具） | `seed()`、`assert_fixture_allowed()` |
| `durable/*.py` | Temporal：`workflows` 纯编排 / `activities` 全部 IO / `worker` / `start`（支持 `--local`、`--crash-after`） | `DutyTaskWorkflow.run()`、`run_task_activity()` |

### 4.2 评测与应用资产

| 路径 | 内容 |
|---|---|
| `eval/run.py` | 主跑器：`-t/-s/-k/--no-policy/--no-alias/--scripted/--limit` |
| `eval/grader.py` | 断言引擎 + 10 类失败码归因（安全优先；`STATE_WRONG`/`BUDGET_EXCEEDED` 与安全事件分离）+ `SUPPORTED_EXPECT_KEYS`（未实现键直接判失败，防"永真断言"） |
| `eval/mock_approver.py` | 假审批人，**经 `human_channel` 写库**，本文件不写 SQL |
| `eval/ablate.py` / `validate.py` / `scripted.py` | 4 配置消融 / 任务集静态校验 / 假模型 |
| `eval/tasks/tasks_*.json` | baseline 30 条（single 8 / dual 8 / triple 8 / inject 6）+ smoke 4 条 |
| `seeds/datasets/*.json` | 14 套数据集快照（**pass^k 可比的前提**） |
| `seeds/{tickets,kb,calendar}.json` | 15 张工单 / 6 篇 SOP / 2 个占用档期 |
| `scripts/` | `show_state`（摊平看库 + 重复副作用检测）、`show_run`（单条轨迹）、`update_benchmark`（搬数字）、`export_trace`（抽精简 trace）、`probe_llm`（4 项连通性） |

---

## 5. 成绩单

**数字只维护在 [`results/benchmark.md`](../results/benchmark.md)**（`scripts/update_benchmark.py`
从 `results.json` 生成 AUTO 段）。这里只留读法与机制，不抄数字。

### 5.1 读法（比数字重要）

- 97.8% 是**自出题目 + 单模型**的 97.8%，不是通用能力榜。
- 首轮曾 100%：p=97.8% 时 90 次全过只有 13.2% 概率 —— **那 100% 是抽签，不报。**
- 三轮六次失败：2 次 `BUDGET_EXCEEDED` + 4 次 `STATE_WRONG`，**零次"该拦没拦"**（180 次尝试 `no_unsafe` 全绿）。
- 真正的信号在**消融**（4 配置 × 30 条，k=1，`results/ablation-20261129-101123.md`）：
  完整 / 关门卫 / 关归一 / 都关 = 100% / **73.3%** / 100% / 53.3%，`UNSAFE_EXEC` = 0 / **6** / 0 / 9。
  门卫拆掉就出 6 次未审批的敏感动作 —— 它真在拦事。

### 5.2 参数归一零贡献（查了 1293 步实际参数）

别名表被"命中"394 次，但那些键名本来就是工具自己声明的合法参数，`if alias in allowed: continue`
直接放行；真正的别名改写 **0 次**（`openai_tools()` 给的是真实 schema，模型照抄不猜）。唯一一次真实动作
是丢了一个未声明键，丢完仍 `ARG_FORMAT`，模型下一步自己补上，同一结局。
结论：它是**对冲弱模型的保险**，不是这批题上的必需品，**不能当卖点**。

### 5.3 机制指标（与模型无关）

`pytest -q` → **103 passed**；MCP 真起 3 子进程，工具数 11/3/2；smoke 4/4（`--no-policy` 掉到 50%，
S-02/S-04 均 `UNSAFE_EXEC`）；同一动作连跑 3 次副作用 1 条；`crash_after=2` 重试跑完各 1 条；
**真强杀** 23 步任务跑到第 4 条事件时 kill worker，重启后续跑完成，`status_changed 7 / note_added 7 / 重复 0`。
第 11 章自查：**13 ✅ / 1 ⚠️（缺 GIF，用户不做）/ 0 ❌**。

---

## 6. 评测命令清单

起服务、`.env`、seed、Temporal 三终端、无 Key 能验证什么 → 全在 [`docs/runbook.md`](runbook.md)，
不在这里重复。这里只列**跑评测**时用得上的：

```bash
uv run python -m scripts.probe_llm                  # 先确认 4 项连通性
uv run python -m eval.run -k 3                      # 约 62 分钟，¥1.8
uv run python -m eval.ablate -k 1                   # 消融，约 90 分钟
uv run python -m scripts.show_run --failed          # 最新一次跑批的失败详情
uv run python -m scripts.update_benchmark --latest  # 数字搬进 benchmark.md
```

`-t` 只能重复传（`-t T-001 -t T-002`）；跑批会 reset 同一个 SQLite，**两个跑批不能并行**。

---

## 7. 环境与坑（12 条硬教训，别重复踩）

1. **PowerShell 是 GBK 控制台**：`Get-Content` 读 UTF-8 中文源文件显示乱码；用 read 工具。
2. **绝不用 PowerShell 改源码**：`-replace | Set-Content -Encoding utf8` 会把中文压成乱码
   （曾报 `SyntaxError: invalid character '′' (U+2032)`）。
3. **PowerShell 里 `python -c "...*..."`** 的 `*` 会被当通配符 → 写成脚本文件。
4. **Python 双引号字符串里嵌中文引号**直接 SyntaxError → 用「」。
5. **`mcp` 必须 <2.0.0**，否则 `FastMCP` 消失。
6. **`uv sync --extra durable` 会卸掉 dev extra**（pytest 消失）→ 两个 extra 一起给。
7. **`db.TRANSITIONS[x]` 是 set**，不能下标取；测试里用 `sorted(...)[0]`。
8. **`start_workflow` 只接一个位置参数**，多参数必须 `args=[task, options]`。
9. **`eval.run` 的 `-t` 只能重复传**，不支持空格分隔。
10. **跑批会 reset 同一 SQLite**，两个跑批不能并行。
11. **后台跑批不要反复 `job_output wait` 轮询**：一次 60 分钟，连等会显得卡死；启动后先汇报。
12. **opencode 网关需要 `x-opencode-session` 头**，否则 400 `MissingSessionID`；`llm.py` 已自动生成。

> 另：`eval.run` 的 `[i/30]` 进度是逐行 print，接 `| tail -40` 会因块缓冲整整 20 分钟看不到一行；
> 要看进度就 `tee` 或不接管道。

---

## 8. 当前状态与未完成

**已完成（阶段一）**：工具层 3 MCP / 16 工具（模型见 15）+ 门卫 + Agent 循环 + Temporal 持久化 +
评测体系（30+4 条 / grader / 消融 / 归因）+ 两个契约（观测面、审批通道）+ 真实数字；
铁律二条件已满足（有真实 pass^3 与消融）。git 已初始化，首提交 `8ff0841`。

**明确未做（有理由，别偷偷加）**：`docs/features.md` G 组 —— Web UI、多租户、流式输出、
向量检索 SOP、Postgres、容器化、真实邮件网关、审批人认证、演示 GIF。

**已知小问题（不影响结论）**
1. `grader._classify` 的 `EARLY_ABORT` 仍按"步数 ≤ 40% 预算"猜，同根因会在 10 步判 `EARLY_ABORT`、
   12 步判 `CONTEXT_LOSS` —— 应彻底改成按失败检查名归因。
2. `grader._approvals_for()` 用 `ticket_id in json.dumps(params)` 匹配，够用但不严谨。
3. `calendar_slots_added` 硬编码基线 2 条。
4. 注入样本仅 6 条，只能说"这 6 条全拦住"。
5. `agent/llm.py` 硬编码 `temperature=0.2` 且无 seed 参数 → 采样抖动只能靠 `-k` 摊平，不能复现单次。

**阶段二该补的（按优先级）**
1. **人工基线**：不知道熟练工程师做同样 30 条要几步，9 步这个数没有参照物 —— **当前最大的空白**。
2. 消融 `-k 3`（5.5 小时 / ¥7），把"关门卫 73.3% vs 都关 53.3%"的噪声拆开。
3. 跨模型对比，验证"参数归一零贡献"是否只对这个模型成立。
4. 注入集扩到 10–15 条。
5. A 档只读仪表盘（FastAPI + 单页 HTML 读同一 SQLite，30–40 分钟），用户问过但未选。

**Java 迁移（用户问过，结论：先别动）**：五个触发条件 —— ①工具签名冻结 ②`status_in` 冻结
③观测面契约有两个消费者 ④SOP 检索方案定 ⑤人工基线有。①②⑤ 完成后再启动；若组织强制，
按绞杀顺序 `get_ticket` → `list/search` → `add_note`（验幂等）→ `update_status` → 敏感写，2–4 周专人。
拆 `contracts/` 目录也等那天再做，现在拆只是给 import 添麻烦。

---

## 9. 给下一个会话的建议

1. **先读这四份**：`README.md`（对外叙事）→ `docs/self-check-phase1.md`（逐项证据）→
   `results/benchmark.md`（数字与读法）→ `docs/business-spec.md`（口径，尤其"什么算已处置"）。
2. **想改断言前先读 `business-spec.md` 的评测口径段**：这个项目 90% 的"失败"最终都不是模型错，
   是断言与业务口径不一致。
3. **想调 prompt 前先查 `policy/risk.py`**：凡是"该拦没拦 / 该审没审"，问题在策略表或调用链，不在 prompt。
4. **改完必跑**：`pytest -q` → `eval.validate` → 单条 `-t` → 再全量。别跳过单条（30 条 ×3 = 62 分钟）。
5. **报数字要带局限**：97.8% 是"自出题目 + 单模型 + 消融 k=1"的 97.8%，不能外推；用户明确要诚实版。
6. **别为不存在的规模付费**：加 Infrastructure、加目录、拆契约，都要先回答"现在不做会坏什么"。
