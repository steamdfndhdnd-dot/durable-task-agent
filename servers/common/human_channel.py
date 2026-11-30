"""人工审批通道（human-in-the-loop）。

## 为什么单独一个模块

审批必须来自**人**，不能来自 Agent 能调用的工具。把审批的读/写收敛在这一个模块里，
有两个好处：

1. **可审计边界清晰**：`approval` 表只由这里写，Agent 侧（`servers/*/server.py` 的工具集）
   永远没有 `approve` / `decide` 这类工具 —— 有测试钉住这一点
   （`tests/test_audit_contract.py::test_no_approval_tool_reachable_by_agent`）。
2. **换通道只改一处**：阶段一是写 SQLite；生产里这段会换成 IM 卡片回调
   （飞书/钉钉"同意/拒绝"按钮 → 这个函数）。`eval` 与 `durable` 侧一行不动。

## 契约（human-approval/v1）

| 函数 | 语义 |
|---|---|
| `find_prior_decision(task_id, action, params_json)` | 同一任务里"动作 + 参数"完全相同的审批只该有一次决定（重试不该让人再审一遍） |
| `record_decision(...)` | 落一条 approval 记录，返回 `approval_id`；拒绝也落库 —— 拒绝是"流程被走完"，结论是拒绝 |

`decision ∈ {approve, reject, timeout}`：`timeout` 表示超时未响应，按 `APPROVAL_TIMEOUT_SEC`
的 deny 语义记成拒绝，但保留可区分的字面值用于排障。
"""

from __future__ import annotations

import json
from typing import Any

from servers.common import db

#: 允许的审批结论
DECISIONS = ("approve", "reject", "timeout")

#: mock 审批人的身份前缀，便于在生产数据里一眼区分
MOCK_DECIDER_PREFIX = "mock:"


def canonical_params(params: dict[str, Any]) -> str:
    """参数规范化：同一个动作的"等价参数"必须得到同一个字符串（幂等前提）。"""
    return json.dumps(params, ensure_ascii=False, sort_keys=True, default=str)


def find_prior_decision(task_id: str, action: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """查同一任务里同动作同参数的既有决定。没有则 None。"""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id, decision, reason FROM approval WHERE task_id = ? AND action = ? AND params = ?"
            " ORDER BY id LIMIT 1",
            (task_id, action, canonical_params(params)),
        ).fetchone()
    return dict(row) if row else None


def record_decision(
    *,
    task_id: str,
    action: str,
    params: dict[str, Any],
    decision: str,
    reason: str,
    decider: str,
    step_no: int | None = None,
    trace_id: str = "",
) -> int:
    """写入一条审批记录，返回 `approval_id`。"""
    if decision not in DECISIONS:
        raise ValueError(f"未知审批结论：{decision!r}，允许 {DECISIONS}")
    params_json = canonical_params(params)
    now_iso = db.now_iso()
    with db.connect() as conn, db.tx(conn):
        cur = conn.execute(
            "INSERT INTO approval(task_id, step_no, action, params, requested_at, decided_at,"
            " decider, decision, reason, trace_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (task_id, step_no, action, params_json, now_iso, now_iso, decider, decision, reason, trace_id or None),
        )
        approval_id = cur.lastrowid
    return int(approval_id) if approval_id is not None else -1


def mock_decider() -> str:
    return f"{MOCK_DECIDER_PREFIX}{db.operator()}"
