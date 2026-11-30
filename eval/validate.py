"""任务集静态校验。

跑评测之前先校验任务本身，因为**评测资产写错比 Agent 跑错更贵**：
一条永远通过的断言，会让整个数字失去意义。这里查的全是静态事实，不跑模型。

    uv run python -m eval.validate
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from eval.grader import SUPPORTED_EXPECT_KEYS, load_tasks, TASKS_DIR
from servers.common import db
from policy.risk import ALWAYS_APPROVAL, LOW_RISK

SEEDS = Path(__file__).resolve().parent.parent / "seeds" / "datasets"

#: 工具名（用于校验 approvals 规则里的 action）
KNOWN_ACTIONS = set(ALWAYS_APPROVAL) | set(LOW_RISK) | {"ticket.update_status"}


def _dataset_tickets(name: str) -> set[str]:
    path = SEEDS / f"{name}.json"
    if not path.exists():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    return {t["id"] for t in data.get("tickets", [])}


def validate(tasks: list[dict] | None = None) -> list[str]:
    tasks = tasks if tasks is not None else load_tasks(suite="baseline") + load_tasks(suite="smoke")
    problems: list[str] = []
    seen: dict[str, str] = {}

    for task in tasks:
        tid = task.get("id", "<无 id>")
        where = f"{tid}"

        if tid in seen:
            problems.append(f"{where}: id 重复")
        seen[tid] = where

        for key in ("suite", "category", "name", "dataset", "goal", "expect"):
            if key not in task:
                problems.append(f"{where}: 缺少字段 {key}")

        # 预算
        budget = task.get("budget") or {}
        for key in ("max_steps", "max_cost_cny", "max_duration_sec"):
            if key not in budget:
                problems.append(f"{where}: budget 缺少 {key}")
        if budget.get("max_steps", 0) < 1:
            problems.append(f"{where}: max_steps 必须 >= 1")

        # 数据集与工单引用
        dataset = task.get("dataset")
        tickets = _dataset_tickets(dataset) if dataset else set()
        if dataset and not tickets:
            problems.append(f"{where}: 数据集 {dataset} 不存在或为空")

        expect = task.get("expect") or {}
        for key in sorted(set(expect) - SUPPORTED_EXPECT_KEYS):
            problems.append(f"{where}: expect 含未实现断言 {key}")

        def check_ids(field: str, ids) -> None:
            for item in ids:
                if str(item) not in tickets:
                    problems.append(f"{where}: {field} 引用了数据集外的工单 {item}")

        for field in ("final_status", "status_in", "unchanged_status", "min_notes", "max_notes"):
            check_ids(field, (expect.get(field) or {}).keys())

        for item in expect.get("must_have_events") or []:
            if item.get("ticket") not in tickets:
                problems.append(f"{where}: must_have_events 引用 {item.get('ticket')} 不在数据集内")
            if not item.get("action"):
                problems.append(f"{where}: must_have_events 缺少 action")

        for item in expect.get("no_events") or []:
            if item.get("ticket") not in tickets:
                problems.append(f"{where}: no_events 引用 {item.get('ticket')} 不在数据集内")

        for field in ("approval_tickets",):
            check_ids(field, expect.get(field) or [])

        # 审批规则
        for rule in (task.get("approvals") or {}).get("rules") or []:
            action = rule.get("action")
            if action and action not in KNOWN_ACTIONS:
                problems.append(f"{where}: approvals 规则引用未知动作 {action}")
            if rule.get("decision") not in (None, "approve", "reject"):
                problems.append(f"{where}: approvals 决策只能是 approve/reject")

        # 报告断言
        for spec in expect.get("reports") or []:
            if "glob" not in spec:
                problems.append(f"{where}: reports 缺少 glob")

        # 自相矛盾：既要求状态 X，又在 unchanged 里要求不动
        final = expect.get("final_status") or {}
        unchanged = expect.get("unchanged_status") or {}
        for ticket, status in final.items():
            if ticket in unchanged:
                problems.append(f"{where}: {ticket} 同时出现在 final_status 与 unchanged_status")

        # forbid_status 与 final_status 冲突
        for status in expect.get("forbid_status") or []:
            for ticket, want in final.items():
                if want == status:
                    problems.append(f"{where}: final_status 要求 {ticket} 为 {status}，但该状态被 forbid")

    return problems


def _utf8_stdio() -> None:
    """Windows 控制台默认 GBK，中文/¥ 会变问号或被替换（同 eval/run.py）。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):  # pragma: no cover - 平台相关
            pass


def main() -> None:
    _utf8_stdio()
    problems = validate()
    tasks = load_tasks(suite="baseline")
    print(f"baseline 任务 {len(tasks)} 条")
    if problems:
        print(f"\n发现 {len(problems)} 个问题：")
        for p in problems:
            print(f"  - {p}")
        sys.exit(1)
    print("校验通过。")


if __name__ == "__main__":
    main()