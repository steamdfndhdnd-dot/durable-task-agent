# ADR 0002：阶段一用 SQLite（WAL）单库，不上 Postgres

- 状态：已采纳
- 日期：2026-11-28

## 背景

Temporal 本身需要持久化（dev server 用内存，生产用 Postgres/Cassandra）。业务数据（工单、事件、审计、审批、通知）
也需要落库。容易混淆两件事：

- **编排状态**（谁在等审批、重试几次）→ 归 Temporal；
- **业务事实**（这张单谁改的、发了什么通知）→ 归我们自己的库。

## 决策

业务事实全部放 `data/dutypilot.db`（SQLite），并强制：

```python
PRAGMA journal_mode = WAL
PRAGMA synchronous = NORMAL
PRAGMA busy_timeout = 15000
PRAGMA foreign_keys = ON
```

连接层 `isolation_level=None`（autocommit），事务显式 `BEGIN IMMEDIATE`（`servers/common/db.py:tx`）。

## 理由

- 阶段一是**单机、单任务串行**的评测场景：3 个 MCP 子进程 + 1 个 Worker + 1 个 CLI，
  并发度低，SQLite 完全够，且零运维。
- WAL 让"读（grader 快照）"与"写（工具）"不互相阻塞 —— 评测里每次 grade 都要全表快照，
  这点很关键。
- `busy_timeout=15000` 是为了吸收 MCP 子进程同时写库时的短暂锁竞争，避免偶发 `database is locked` 污染评测。
- 用 `BEGIN IMMEDIATE` 而不是默认的 deferred：写事务一开始就拿写锁，把"检查状态机 → 改状态 → 写事件"
  做成原子，防止两个工具并发时状态机被穿透。

## 后果

- 好处：`uv sync` 之后立刻能跑，评测可复现，不需要额外容器。
- 代价：跨机部署要换 Postgres（把 `db.py` 的连接层换掉即可，SQL 都是标准语法，
  除了 `AUTOINCREMENT` 与 `PRAGMA`）。
- 风险点：**评测里每条任务前会 reset 整个数据集**（`seeder.seed(reset=True)`），
  所以不能把评测和生产数据放同一个库。当前实现用 `DUTYPILOT_DB` 环境变量隔离，
  测试里用 `tmp_path`（`tests/conftest.py::sandbox`）。