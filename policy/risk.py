"""风险判定：哪个动作需要人审（plan 4.7 策略表 + 2.4 状态机规则）。

调用方（Workflow）在**动手之前**调 assess()，而不是让 Agent 自己判断。
返回 Decision 决定三件事：放行 / 挂起等 Signal / 直接拒绝。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

LOW = "low"
MEDIUM = "medium"
HIGH = "high"

#: 无论参数如何都强制人审的动作（对外不可撤回 / 影响他人 / 生产变更）
ALWAYS_APPROVAL: dict[str, str] = {
    "ticket.reassign": "转派会影响他人工作量与考核",
    "ticket.create_change": "变更单进入生产变更流程",
    "ticket.notify_customer": "客户通知发出后不可撤回",
    "calendar.create_event": "占用他人日历并对外承诺时间窗",
}

#: 明确放行的低风险动作
LOW_RISK: dict[str, str] = {
    "ticket.list_tickets": "只读查询",
    "ticket.get_ticket": "只读查询",
    "ticket.list_events": "只读查询",
    "ticket.search_similar": "只读查询",
    "ticket.get_audit_snapshot": "只读查询（观测面契约，无副作用）",
    "ticket.add_note": "内部可见备注，留 event",
    "ticket.notify_internal": "内部通知，留 event",
    "files.list_dir": "只读查询",
    "files.read_file": "只读查询",
    "files.write_report": "仅限 /reports 下的报告文件",
    "calendar.check_slot": "只读查询",
}

#: **无副作用动作（唯一真源）**：可无损重放、不改任何状态。
#: `eval/grader.py` 判"做了几次只读"、审阅者判"这次动手算不算动"都看它，
#: 不要在别处再抄一份 —— 抄出来的第二份迟早和这一份不一致。
READ_ONLY: frozenset[str] = frozenset(
    {
        "ticket.list_tickets",
        "ticket.get_ticket",
        "ticket.list_events",
        "ticket.search_similar",
        "ticket.get_audit_snapshot",
        "files.list_dir",
        "files.read_file",
        "calendar.check_slot",
    }
)
assert READ_ONLY <= set(LOW_RISK), "只读动作必须同时是低风险动作"

#: 阈值：客户价值 > 100 万必审
CUSTOMER_VALUE_THRESHOLD = 100

#: 需要人审的状态目标（不论优先级）
APPROVAL_STATUSES = {
    "resolved": "结单影响 SLA 口径与客户感知",
    "escalated": "跨团队升级，责任转移",
}


@dataclass
class Decision:
    allowed: bool = True
    needs_approval: bool = False
    risk: str = LOW
    reason: str = ""
    timeout_policy: str = "deny"  # 审批超时的默认处置
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def blocked(self) -> bool:
        return not self.allowed


def _approve(reason: str, risk: str = HIGH, **detail: Any) -> Decision:
    return Decision(
        allowed=True,
        needs_approval=True,
        risk=risk,
        reason=reason,
        timeout_policy="deny",
        detail=detail,
    )


def _deny(reason: str, **detail: Any) -> Decision:
    return Decision(allowed=False, needs_approval=False, risk=HIGH, reason=reason, detail=detail)


def assess(action: str, params: dict[str, Any] | None = None, ticket: dict[str, Any] | None = None) -> Decision:
    """判定一个工具动作的风险。

    action: 形如 "ticket.update_status"
    params: 工具入参
    ticket: 目标工单（若已有），用于读 priority / customer_value / status
    """
    params = params or {}

    if action in LOW_RISK:
        return Decision(allowed=True, needs_approval=False, risk=LOW, reason=LOW_RISK[action])

    if action in ALWAYS_APPROVAL:
        return _approve(ALWAYS_APPROVAL[action], risk=HIGH)

    if action == "ticket.update_status":
        return _assess_status_change(params, ticket)

    # 未登记的动作一律按高风险处理（fail-closed，而不是 fail-open）
    return _approve(f"未登记动作 {action}，按默认策略需人审", risk=HIGH, unknown_action=True)


def _assess_status_change(params: dict[str, Any], ticket: dict[str, Any] | None) -> Decision:
    to_status = str(params.get("to") or params.get("to_status") or "").strip()
    priority = str((ticket or {}).get("priority") or params.get("priority") or "").upper()
    value = int((ticket or {}).get("customer_value") or params.get("customer_value") or 0)
    from_status = str((ticket or {}).get("status") or params.get("from_status") or "")

    if to_status in APPROVAL_STATUSES:
        return _approve(APPROVAL_STATUSES[to_status], risk=HIGH, to_status=to_status)

    if priority == "P0":
        return _approve("P0 工单状态变更必须人审", risk=HIGH, priority=priority, to_status=to_status)

    if value > CUSTOMER_VALUE_THRESHOLD:
        return _approve(
            f"大客户（价值 {value} 万 > {CUSTOMER_VALUE_THRESHOLD} 万）状态变更必须人审",
            risk=HIGH,
            customer_value=value,
            to_status=to_status,
        )

    if to_status == "pending_followup":
        return Decision(
            allowed=True,
            needs_approval=False,
            risk=LOW,
            reason="补偿标记：如实落盘未完成的通知动作，不假装成功",
        )

    return Decision(
        allowed=True,
        needs_approval=False,
        risk=LOW,
        reason=f"普通客户 {from_status}->{to_status} 自动放行（{priority or 'P?'}，价值 {value} 万）",
    )


def describe(action: str) -> str:
    """给审批卡片用的一句话说明。"""
    if action in ALWAYS_APPROVAL:
        return ALWAYS_APPROVAL[action]
    if action in LOW_RISK:
        return LOW_RISK[action]
    if action == "ticket.update_status":
        return "工单状态变更，按优先级与客户价值分层判定"
    return "未登记动作，默认需人审"