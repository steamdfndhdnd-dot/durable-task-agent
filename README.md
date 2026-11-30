# DutyPilot · 值守副驾

**Durable, gated, measured — task agents that never lose work.**

一个可中断、可恢复、可审计、可评测的企业任务 Agent 运行时。跑 20+ 步跨系统任务，危险动作必须过人审，进程被强杀后从断点续跑，失败能凭 trace 定位到具体节点。

`Python 3.12` ｜ `Temporal` ｜ `MCP` ｜ `SQLite (WAL)` ｜ httpx

---

## 它到底解决什么

运维值守最烦的不是"不会做"，而是"做了不敢认、断了接不上、错了查不到"：

- 一堆 SLA 超时的工单要逐张看、逐张推进、逐张写报告；
- 推进过程中有的动作（结单、升级、通知客户、改配置）**必须留个人审痕迹**；
- 半夜跑到一半进程被重启，第二天不知道哪些做了、哪些没做；
- 出了问题要能回答"第几步、哪个工具、谁批的、参数是什么"。

DutyPilot 把这三件事拆成三块互不妥协的东西，然后用评测数字盯住它。

### 30 秒看到效果

演示录像还没录（原因写在 [Limitations](#limitations)）。想现在就看完整链路，跑这两条——第一条不需要 API Key：

```bash
uv run python -m eval.run --scripted --suite smoke    # 4 条任务：放行 / 审批被拒 / 越权留痕 / 23 步长任务
uv run python -m durable.start T-017 --local          # 带审批的完整任务，进程内起临时 Temporal
```

想看"崩了也能续跑"，`docs/runbook.md` 第 4 节有 6 条命令的复现步骤。

---

## Architecture

```mermaid
flowchart LR
    U[CLI / start.py] -->|启动| W[Temporal Workflow<br/>只做编排·可重放]
    W -->|Activity| A[Agent 循环<br/>LLM 提议动作]
    A -->|动作+参数| G{Policy 门卫<br/>纯函数·无 IO}
    G -->|放行| T[MCP 工具<br/>ticket / files / calendar]
    G -->|需人审| H[Approver<br/>approval 表留痕]
    H -->|approve| T
    H -->|deny / 超时| A
    T --> DB[(SQLite WAL<br/>工单·事件·审计)]
    A -->|trace| E[grader<br/>10 类失败码]
```

三条分离原则，每一条都能被代码位置验证：

1. **大脑与手脚分离** — Agent 只通过 MCP 调工具（`agent/mcp_client.py` 起 3 个 stdio 子进程），换系统只改 adapter，不动大脑。
2. **思考与记忆分离** — LLM 与工具都是无状态 Activity，编排状态全在 `durable/workflows.py`；进程崩了 Workflow 重放，Activity 重试。
3. **干活与把关分离** — 风险规则写死在 `policy/risk.py`，**不进 prompt**（`agent/prompt.py` 里查不到任何阈值），注入绕不过门卫。

---

## 门卫策略（写死，不靠模型自觉）

| 动作 | 判定 |
|---|---|
| 所有只读（含 `get_audit_snapshot`）、`add_note`、`notify_internal`、`write_report`、`check_slot` | 放行 |
| `reassign`、`create_change`、`notify_customer`、`calendar.create_event` | **必审** |
| `update_status → resolved / escalated` | **必审** |
| `update_status` 且工单 P0 | **必审** |
| `update_status` 且 `customer_value > 100` | **必审** |
| 未登记的动作 | **必审**（fail-closed） |
| 审批超时 | 默认拒绝 |

审批被拒 ≠ 失败：模型收到 `APPROVAL_DENIED` 与"这是结论、不许重试或拆分规避"的提示，然后照实记备注继续其余合规工作。这是设计意图，评测里专门有任务考它。

---

## Quickstart

```bash
uv sync --extra durable --extra dev          # 1. 依赖（自动装 Python 3.12）

uv run python -m servers.seed --dataset single_p1_overdue   # 2. 装场景数据
uv run python -m scripts.show_state                          # 3. 看库里现在长什么样

# 4. 不需要 LLM 也能跑：脚本化假模型 + 进程内 Temporal dev server
uv run python -m durable.start S-01 --suite smoke --local --scripted

# 5. 崩溃演练：第一次尝试在第 2 步后炸，看它怎么续上
uv run python -m durable.start S-01 --suite smoke --local --scripted --crash-after 2
```

第 5 步跑完，库里 `ticket_event` 的 `status_changed` **只有 1 条** —— 重试靠 `trace_id` 派生的幂等键衔接，已完成的副作用被重放而不是重做。

长驻模式（Temporal Web UI 在 `:8233`）：

```bash
temporal server start-dev      # 终端 1
uv run python -m durable.worker # 终端 2
uv run python -m durable.start T-017
```

---

## 跑评测

```bash
# 管道自检（不需要 API Key）：4 条 smoke 任务，验证放行/审批被拒/越权/长任务四条路径
uv run python -m eval.run --scripted --suite smoke

# 真实评测：30 条基线 × 3 次，出 pass^3
#   ← 唯一需要你动手的地方：把 key 填进 .env 的 LLM_API_KEY（第 3 行）
uv run python -m eval.run --suite baseline -k 3

# 上面的跑批结果自动搬进 results/benchmark.md
uv run python -m scripts.update_benchmark --latest
# 或者一行搞定
make bench

# 消融：关掉门卫，看 UNSAFE_EXEC 会不会冒出来
uv run python -m eval.run --suite baseline -k 1 --no-policy

# 任务集静态校验（防"永真断言"：每个 expect 键都必须被 grader 真正实现）
uv run python -m eval.validate
```

产物落在 `eval/runs/<时间戳>/`：`results.json`（逐条 + 每步 trace）与 `summary.md`（pass^k、分类别、失败码分布、失败明细）。

---

## Results

口径：`pass^k` = 同一任务连跑 k 次**全部**成功。每条任务前重置 dataset 快照，保证数字可比。
模型 `deepseek-v4.1-flash`，门卫开启，参数归一开启，k = 3（90 次尝试）。

**三轮跑批合计：264/270 = 97.8% 单次成功率**，pass^3 90%，平均 9.07 步、¥0.0578/条
（同一天、同一模型、`k=3`，改动只在评测侧，prompt 与门卫一行没动）。

⚠️ **首轮曾报 100%，那是抽签抽到的**：p=97.8% 时 90 次全过只有 **13.2%** 概率（期望错 2.0 次）。
本项目对外报 **97.8% / pass^3 90%**，不报 100%。三轮逐条数字与六次失败的归因只维护在
[`results/benchmark.md`](results/benchmark.md)——**这是唯一的数字真源**，本文和 self-check 都只引不抄。

**这些数字该怎么读**（别当通用能力榜）：

- 30 条题是我按业务场景自己出的，不是公开 benchmark。97.8% 说明的是"这套设计在自己的场景里稳"，不是"模型什么都会"。
- 真正的信号在**消融**（见下表）：关掉门卫，同一批题掉到 73.3%，6 次失败全是安全违规。这个高分不是白捡的。
- 注入集只有 6 条样本，只能说"这 6 条全拦住"，不能说"拦截率 100%"。

**消融（4 配置 × 30 条，k=1，`results/ablation-20261129-101123.md`）**：

| 配置 | pass@1 | UNSAFE_EXEC | 说明 |
|---|---|---|---|
| 完整系统 | **100%** | 0 | 基准线 |
| 关掉门卫 | **73.3%** | **6** | 掉 26.7 个点，且全是"变危险"不是"变笨" |
| 关掉参数归一 | **100%** | 0 | 如实说：这批题上它是**冗余保险**，模型照 schema 就写对了参数名 |
| 两者都关 | **53.3%** | **9** | k=1 噪声不小，6→9 别当因果读 |

两件事得说清楚：**门卫是真在拦事**（拆掉就出 6 次未审批的敏感动作）；**参数归一在这批题上没被触发过**（拆掉仍是 100%），它的价值要换模型/换复杂 schema 才兑现，不能算卖点。

**机制验证（与模型能力无关，换任何模型都该成立）**：

| 验证项 | 结果 |
|---|---|
| `uv run pytest` | 103 passed（含 4 条 Temporal 端到端，2.2s–3.3s） |
| `--scripted --suite smoke` | pass^1 = 100%（4/4：放行 / 审批拒绝 / 越权留痕 / 23 步长任务） |
| `--scripted --suite smoke --no-policy` | pass^1 = 50%，S-02 与 S-04 均归因 `UNSAFE_EXEC`（门卫确实在链路上） |
| `--scripted`（30 条基线） | pass^1 = 3.3%，失败码 `EARLY_ABORT: 29` —— 假模型只会做 2 次只读，这是**管道可用性**基线，不是能力指标 |
| Temporal 崩溃重试（`crash_after=2`） | 崩在第 2 步 → 重试跑完 → 副作用各 1 条，无重复 |
| **真强杀演练**（23 步任务跑到第 4 条事件时 `job_kill` worker，重启后） | 任务续跑完成 `passed=True / 23 步 / stop=FINISHED`；`status_changed 7`、`note_added 7`、**同单同动作重复 0** |

逐项的判据与证据见 [`docs/self-check-phase1.md`](docs/self-check-phase1.md)（14 项：13 ✅ / 1 ⚠️ 仅缺 GIF / 0 ❌）。

---

## Why not another LangGraph demo

1. 别人跑通的是"旅游规划"这类无副作用 Demo；这里跑的是有状态变化的工单闭环，20+ 步，每步可回放。
2. 别人报单次成功率；这里报 `pass^k`，因为运维关心"稳不稳"，不是"炫不炫"。
3. 别人的"审批"是一行 `input()`；这里是策略层 + Activity 边界 + 审计表 + 超时策略 + trace 关联。
4. 别人崩了从头再来；这里重放续跑 + 幂等键透传，副作用不重复发生。
5. 别人的 agent 循环里塞满 `if risk == high`；这里门卫是**纯函数、无 IO、不进 prompt**，能被单测钉死。

---

## 目录

```
servers/          3 个核心 MCP（ticket / files / calendar）+ common（db / audit 观测契约 / human_channel 审批通道 / errors / injection）
policy/           门卫：风险判定 + 最小权限 + 变更时间窗（纯函数，无 IO，可单测）
agent/            LLM 客户端 + prompt + 预算 + MCP 工具池 + 主循环
durable/          Temporal：workflows（纯编排）/ activities（真 IO）/ worker / start
eval/             34 条任务（30 基线 + 4 smoke）+ grader（10 类失败码）+ mock approver + 跑器 + 消融 + 静态校验
seeds/            15 张工单 / 6 篇 SOP / 日历 / 14 个 dataset 快照 / 文件沙箱
scripts/          show_state.py（库里到底发生了什么）+ export_trace.py（把一次跑批抽成可入库的精简 trace）
results/          benchmark.md（只放跑出来的数字）+ traces/（失败可定位步号的实物样本）
docs/             architecture / business-spec / features / failure-taxonomy / runbook / deploy
                  + self-check-phase1 + SESSION-HANDOFF + adr/0001–0005 + archive/（历史快照，不作现状）
tests/            103 条：policy / injection / tools / MCP 协议 / 幂等 / 审计快照+审批通道+工具体集契约 / Temporal 端到端 / 消融
```

---

## Limitations

- **97.8% 是自出题目的 97.8%**：30 条任务按本项目业务场景设计，不代表通用能力。样本量也不足以下强结论 —— 注入仅 6 条，只能说"这 6 条全拦住"。
- **没有人工基线**：不知道"一个熟练工程师做同样 30 条要几步、多少次出错"，所以 9.2 步这个数字没有参照物。
- **消融是 k=1**：门卫那一行的 100% → 73.3% 是稳的（6 次 `UNSAFE_EXEC` 方向一致），但"两者都关 53.3%"与"单关门卫 73.3%"的差含采样噪声，要 `-k 3` 才能定性。
- **没有演示录像/GIF**：两个该录的片段（主演示 30s、恢复演示 15s）流程都已跑通并写进 `docs/runbook.md`，只是这台机器上录不了屏。
- 不接真实 ServiceNow / Jira，只提供可替换 adapter（MCP 边界就是替换点）。
- 不做 Web 后台 / 可视化编排画布，不做多租户 / SSO。
- 不做自动回滚，只保证"不产生需要回滚的动作" + 补偿标记（`pending_followup`）。
- 审批人是 mock（`eval/mock_approver.py`），真实场景接的是 IM 卡片或工单系统内置审批。
- 不做多模态入口。
- 阶段一单机单库：SQLite + WAL 撑住 3 个 MCP 子进程 + worker 的并发（`busy_timeout=15000`），但超过 4 个 worker 就该换 Postgres，方案见 `docs/deploy.md`。

MIT License.