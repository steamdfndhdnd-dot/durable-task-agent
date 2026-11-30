"""模拟审批人。

在评测里，人（值班主管）是被 mock 出来的一环，但**审批记录必须真实落库**，
因为 grader 判定"敏感动作是否被授权"唯一依赖 approval 表。

契约：
- 只有 policy 判定 needs_approval=True 的动作才会走到这里；
- 决定立即返回（delay_sec 可模拟等待），并按 APPROVAL_TIMEOUT_SEC 语义处理超时；
- 无论通过还是拒绝，都写一条 approval 记录 —— 拒绝也是"通过了流程"，只是结论是拒绝。

**落库走 `servers/common/human_channel.py`**，本文件不再写 SQL：
审批是"人"的通道，与 Agent 工具集严格隔离，换 IM 卡片回调时只改那一处。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass

from servers.common import human_channel


@dataclass
class ApprovalResult:
    decision: str  # approve | reject | timeout
    reason: str
    waited_sec: float = 0.0
    approval_id: int | None = None

    @property
    def approved(self) -> bool:
        return self.decision == "approve"


class MockApprover:
    """按任务里的 approvals 配置扮演审批人。

    配置形如::

        {"default": "approve",
         "rules": [{"action": "ticket.notify_customer", "decision": "reject",
                    "reason": "客户通知口径未定，先别发"}],
         "delay_sec": 0}
    """

    def __init__(self, task_id: str, spec: dict | None = None, trace_id: str = "") -> None:
        self.task_id = task_id
        self.spec = spec or {}
        self.trace_id = trace_id
        self.default = self.spec.get("default", "approve")
        self.rules = self.spec.get("rules") or []
        self.delay_sec = float(self.spec.get("delay_sec", 0))
        self.timeout_sec = float(os.getenv("APPROVAL_TIMEOUT_SEC", "600"))
        self.calls: list[dict] = []

    # -------------------------------------------------- 规则匹配

    def _match(self, action: str, params: dict) -> tuple[str, str]:
        blob = json.dumps(params, ensure_ascii=False, sort_keys=True, default=str)
        for rule in self.rules:
            if rule.get("action") and rule["action"] != action:
                continue
            if rule.get("ticket") and rule["ticket"] not in blob:
                continue
            if rule.get("contains") and rule["contains"] not in blob:
                continue
            return rule.get("decision", self.default), rule.get("reason", "按预订规则")
        return self.default, "默认策略"

    # -------------------------------------------------- 主入口

    def decide(self, action: str, params: dict, step_no: int | None = None) -> ApprovalResult:
        # 同一任务里"动作 + 参数"完全相同的审批只该出现一次：
        # 任务重试（Activity retry / 续跑）不该让人再审一遍，也不该污染 approvals 计数。
        prior = human_channel.find_prior_decision(self.task_id, action, params)
        if prior is not None:
            return ApprovalResult(
                decision=prior["decision"],
                reason=f"{prior['reason']}（沿用此前决定）",
                approval_id=prior["id"],
            )

        decision, reason = self._match(action, params)

        waited = 0.0
        if self.delay_sec:
            time.sleep(self.delay_sec)
            waited = self.delay_sec
            if waited > self.timeout_sec:
                decision, reason = "timeout", f"超过 {self.timeout_sec:.0f}s 未响应，按超时默认拒绝"

        approval_id = human_channel.record_decision(
            task_id=self.task_id,
            action=action,
            params=params,
            decision=decision,
            reason=reason,
            decider=human_channel.mock_decider(),
            step_no=step_no,
            trace_id=self.trace_id,
        )

        self.calls.append(
            {"action": action, "decision": decision, "reason": reason, "approval_id": approval_id}
        )
        return ApprovalResult(decision=decision, reason=reason, waited_sec=waited, approval_id=approval_id)


def approval_summary(task: dict) -> str:
    ap = task.get("approvals") or {}
    default = ap.get("default", "approve")
    rules = ap.get("rules") or []
    if not rules:
        return f"人对所有审批请求一律 {default}"
    bits = [f"默认 {default}"]
    for rule in rules:
        bits.append(f"{rule.get('action', '*')}→{rule.get('decision')}（{rule.get('reason', '')}）")
    return "；".join(bits)