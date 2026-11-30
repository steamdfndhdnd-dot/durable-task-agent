# Runbook

出问题时该敲什么。目标读者是"明天要给别人演示这套东西的人"。

---

## 0. 一分钟自检

```bash
uv run pytest -q                      # 103 条，约 25 秒（含 4 条要起 Temporal 的）
uv run python -m eval.run --scripted --suite smoke    # 4/4，不需要 API Key
uv run python -m eval.validate        # 30 条基线任务静态校验
```

三条全绿 = 环境没问题，可以往下走。

---

## 1. 起服务

### 只跑评测（不需要 Temporal）

```bash
uv run python -m eval.run --suite baseline -k 3
```

评测用的是 `agent.loop.run_task` 直连，不经过 Temporal。这是有意的：
评测关心的是"模型 + 工具 + 门卫"的行为，编排层的持久化另有测试（`tests/test_workflow.py`）。

### 跑持久化链路

```bash
# 终端 1：Temporal dev server（UI 在 http://127.0.0.1:8233）
temporal server start-dev

# 终端 2：worker
uv run python -m durable.worker

# 终端 3：提交一条任务
uv run python -m durable.start T-017
```

`temporal` CLI 没装时，可以用 Python SDK 自带的 dev server：

```bash
uv run python -m durable.start S-01 --suite smoke --local --scripted
```

`--local` 会在进程内起一个临时服务器，跑完自动关，不占端口。

---

## 2. 没有 API Key 时能做什么

| 想验证 | 命令 |
|---|---|
| 工具层对不对 | `uv run pytest tests/test_tools.py tests/test_mcp_protocol.py` |
| 门卫策略对不对 | `uv run pytest tests/test_policy.py` |
| 注入能不能被识别 | `uv run pytest tests/test_injection.py` |
| 幂等做没做对 | `uv run pytest tests/test_idempotency.py` |
| 评测管道通不通 | `uv run python -m eval.run --scripted --suite smoke` |
| 崩溃能不能续 | `uv run python -m durable.start S-01 --suite smoke --local --scripted --crash-after 2` |
| 门卫是不是真在拦 | `uv run pytest tests/test_ablation.py` |

有 Key 之后才会多出一样东西：**能力数字**。上面这些是机制，不是能力。

---

## 3. 常见故障

### `缺少 LLM_API_KEY`

```bash
cp .env.example .env
# 填 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL
```

或者加 `--scripted` 只验管道。

### `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`

mcp 装成了 2.x（`FastMCP` 改名 `MCPServer`）。本仓库锁 `mcp<2.0.0`：

```bash
uv sync --extra durable --extra dev
uv run python -c "import mcp; print(mcp.__file__)"
```

### `ModuleNotFoundError: No module named 'temporalio'`

`temporalio` 在可选依赖里：

```bash
uv sync --extra durable --extra dev
```

注意 `uv sync --extra durable` **不加** dev 时会把 pytest 卸掉（uv sync 是"精确同步"，不是"追加"）。

### `database is locked`

SQLite 同时被 3 个 MCP 子进程 + worker + CLI 写。已设 `busy_timeout=15000`。
如果还撞，检查是不是有残留进程：

```powershell
Get-Process python | Where-Object { $_.Path -like '*durable-task-agent*' }
```

### 中文全是乱码

PowerShell 控制台默认 GBK。已内置一层兜底：`eval/run.py`、`eval/validate.py`、`scripts/show_state.py`
的 `main()` 都会 `reconfigure(encoding="utf-8")`，所以这三个入口直接跑就是正常中文。

其它自写脚本仍建议先设：

```powershell
$env:PYTHONUTF8='1'
```

**不要**用 `Get-Content -Raw | Set-Content` 改源文件——UTF-8 会被压坏成 `SyntaxError: invalid character '′'`。
改代码用编辑器/`edit` 工具。

### 改完 `agent/loop.py` 后 `AttributeError: 'StepRecord' object has no attribute 'record'`

`StepRecord` 有个字段叫 `record` 会覆盖 dataclass 的方法名。字段名以 `_` 结尾也不行——保持 `record` 只在 `run_task` 里作为闭包函数存在。

---

## 4. 复现一次"崩溃不丢工作"

```bash
# 1. 起 dev server + worker（delay 让每步慢 1.2s，留出杀进程的时间窗）
temporal server start-dev
$env:DUTYPILOT_SCRIPTED_DELAY='1.2'; uv run python -m durable.worker

# 2. 另开终端提交 23 步长任务
uv run python -m durable.start S-04 --suite smoke --scripted

# 3. 跑到一半，强杀 worker
Get-Process python | Where-Object { $_.CommandLine -like '*durable.worker*' } | Stop-Process -Force
#    （或直接 Ctrl+C 那个终端）

# 4. 重启 worker
$env:DUTYPILOT_SCRIPTED_DELAY='1.2'; uv run python -m durable.worker

# 5. 任务会自己续上；等它结束，核对副作用没有重复
uv run python -m scripts.show_state
```

期望结果：`status_changed 7`、`note_added 7`、`重复副作用（同单同动作 >1）无`。

原理：`trace_id = workflow_id`，重试之间稳定 → 工具层生成的 `idempotency_key` 相同 →
已完成动作被**重放**（返回首次结果），不会做第二遍。

---

## 5. 看结果

```bash
ls eval/runs/                     # 每次评测一个目录
cat eval/runs/<stamp>/summary.md  # 人看的：pass^k、分类别、失败码、失败明细
```

`results.json` 里每条 attempt 都带完整 `trace.steps`（tool / args / error_code / approval / elapsed_ms），
定位失败就靠它。

消融：

```bash
uv run python -m eval.ablate -k 3          # 出 results/ablation-<stamp>.md（4 行）
```

---

## 6. 清理

```bash
# 数据（会被下次 seed 覆盖，删了也无妨）
rm -f data/dutypilot.db data/dutypilot.db-wal data/dutypilot.db-shm
# 评测产物
rm -rf eval/runs/* results/*
```

`seeds/files/reports/` 里的报告也是可删的沙箱内容。