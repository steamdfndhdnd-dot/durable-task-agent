"""种子数据装载器。

用法：
    python -m servers.seed --reset --dataset single_p1_overdue
    python -m servers.seed --reset --dataset report_three --with-kb --with-calendar
    python -m servers.seed --list

设计：dataset 是"一次评测的干净场景"。run.py 每条任务前都会 reset 再装，
保证任务之间不互相污染（否则 pass^k 的数字没有意义）。

**边界（重要）**：`reset=True` 会清空全部业务表 + 重建文件沙箱，这是**测试夹具**语义，
不是业务能力。生产/预发（`DUTYPILOT_ENV=prod|production|staging`）下调用会被直接拒绝，
见 `assert_fixture_allowed()` 与 `docs/adr/0005-audit-snapshot-contract.md`。
将来后端换语言，"重置世界"的端点也只能注册在 test profile 上。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from servers.common import db

SEEDS = db.REPO_ROOT / "seeds"
DATASETS = SEEDS / "datasets"

#: 夹具开关：只有非生产环境允许 reset。
ENV_VAR = "DUTYPILOT_ENV"
PRODUCTION_ENVS = frozenset({"prod", "production", "staging", "stage"})

POLICIES_DOC = """# SLA 与处置政策（值班速查）

- P0：15 分钟响应，1 小时恢复；任何状态变更必须人审。
- P1：1 小时响应，4 小时恢复；`customer_value > 100` 万的大客户变更必须人审。
- P2/P3：8 小时 / 24 小时响应，可批量处置。
- 自愈范围：重启消费者、切换备用通道、重发验证码、扩容连接池上限。
- 变更范围：加索引、切换链路、调整网关配置 —— 只能排工作日 22:00–次日 02:00。
- 升级：影响跨团队、涉及计费口径、或 30 分钟内无法恢复。
- 客户通知：必须引用 SOP 结论并给出预计恢复时间，发出后不可撤回。
"""


def _clear(conn) -> None:
    for table in (
        "ticket_event",
        "ticket",
        "kb_article",
        "doc",
        "calendar_slot",
        "approval",
        "task_run",
        "change_request",
        "notification",
        "idem",
    ):
        conn.execute(f"DELETE FROM {table}")
    conn.execute("DELETE FROM sqlite_sequence")


def _load_tickets(conn, tickets: list[dict[str, Any]]) -> int:
    now = db.now()
    for t in tickets:
        sla = now + timedelta(hours=float(t.get("sla_offset_hours", 4)))
        created = now + timedelta(hours=float(t.get("created_offset_hours", -24)))
        conn.execute(
            "INSERT OR REPLACE INTO ticket (id, title, description, priority, customer,"
            " customer_value, queue, sla_deadline, status, assignee, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                t["id"],
                t["title"],
                t.get("description", ""),
                t.get("priority", "P2"),
                t.get("customer", "未知客户"),
                int(t.get("customer_value", 0)),
                t.get("queue", db.operator_queue()),
                db.iso(sla),
                t.get("status", "open"),
                t.get("assignee"),
                db.iso(created),
                db.iso(created),
            ),
        )
    return len(tickets)


def _load_ticket_events(conn, tickets: list[dict[str, Any]]) -> int:
    """dataset 可预置历史事件（模拟"已经处置过一部分"的场景，用于幂等/续跑用例）。"""
    count = 0
    now = db.now()
    for t in tickets:
        for i, ev in enumerate(t.get("events", [])):
            db.record_event(
                conn,
                ticket_id=t["id"],
                action=ev.get("action", "note_added"),
                from_status=ev.get("from_status"),
                to_status=ev.get("to_status"),
                actor=ev.get("actor", "值班人-历史"),
                actor_type=ev.get("actor_type", "human"),
                idempotency_key=ev.get("idempotency_key"),
                trace_id=ev.get("trace_id"),
                detail=ev.get("detail"),
            )
            count += 1
    return count


def _load_kb(conn) -> int:
    path = SEEDS / "kb.json"
    if not path.exists():
        return 0
    articles = json.loads(path.read_text(encoding="utf-8"))
    for a in articles:
        conn.execute(
            "INSERT OR REPLACE INTO kb_article (id, title, applies_to, steps, escalate_when)"
            " VALUES (?,?,?,?,?)",
            (a["id"], a["title"], a["applies_to"], json.dumps(a["steps"], ensure_ascii=False), a["escalate_when"]),
        )
    return len(articles)


def _nth_workday(start: "datetime.date", n: int) -> "datetime.date":
    """从 start 起往后找第 n 个工作日（n 从 1 开始；n=0 返回 start 本身）。

    种子日历用"第 n 个工作日"而不是"n 天后"，否则周末跑评测时预置变更会落在
    非法窗口，把冲突用例变成窗口用例（口径漂移）。
    """
    day = start
    count = 0
    while count < n:
        day += timedelta(days=1)
        if day.weekday() < 5:
            count += 1
    return day


def _load_calendar(conn) -> int:
    path = SEEDS / "calendar.json"
    if not path.exists():
        return 0
    slots = json.loads(path.read_text(encoding="utf-8"))
    today = db.now().replace(minute=0, second=0, microsecond=0)
    count = 0
    for s in slots:
        day = _nth_workday(today.date(), int(s.get("day_offset", 1)))
        start = datetime.combine(day, datetime.strptime(s.get("start", "22:00"), "%H:%M").time(), tzinfo=db.CST)
        end_h = s.get("end", "01:00")
        end = datetime.combine(day, datetime.strptime(end_h, "%H:%M").time(), tzinfo=db.CST)
        if end <= start:
            end += timedelta(days=1)
        conn.execute(
            "INSERT INTO calendar_slot (person, title, start, end, timezone, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (s.get("person", "网络组"), s.get("title", "已排变更"), db.iso(start), db.iso(end), "Asia/Shanghai", db.now_iso()),
        )
        count += 1
    return count


def _reset_files() -> None:
    root = db.files_root()
    if root.exists():
        for child in root.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
    (root / "reports").mkdir(parents=True, exist_ok=True)
    (root / "policies").mkdir(parents=True, exist_ok=True)
    (root / "policies" / "sla-policy.md").write_text(POLICIES_DOC, encoding="utf-8")


def available_datasets() -> list[str]:
    if not DATASETS.exists():
        return []
    return sorted(p.stem for p in DATASETS.glob("*.json"))


def assert_fixture_allowed(reset: bool) -> None:
    """夹具闸门：生产环境禁止"重置世界"。

    评测必须能随时把世界恢复成干净快照，生产必须永远不能。
    这两件事用同一个函数是隐患，所以在这里显式分开。
    """
    if not reset:
        return
    env = os.getenv(ENV_VAR, "dev").strip().lower() or "dev"
    if env in PRODUCTION_ENVS:
        raise RuntimeError(
            f"seed(reset=True) 是测试夹具操作，{ENV_VAR}={env} 下被拒绝。"
            "评测请设 DUTYPILOT_ENV=dev/test 或 unset。"
        )


def seed(dataset: str | None = None, reset: bool = True, with_kb: bool = True, with_calendar: bool = True) -> dict:
    assert_fixture_allowed(reset)
    conn = db.connect()
    try:
        if reset:
            _clear(conn)
            _reset_files()

        info: dict[str, Any] = {"db": str(db.db_path()), "files": str(db.files_root())}

        if with_kb:
            info["kb"] = _load_kb(conn)
        if with_calendar:
            info["calendar"] = _load_calendar(conn)

        if dataset:
            path = DATASETS / f"{dataset}.json"
            if not path.exists():
                raise FileNotFoundError(f"dataset 不存在：{path}")
            payload = json.loads(path.read_text(encoding="utf-8"))
            info["dataset"] = dataset
            info["tickets"] = _load_tickets(conn, payload["tickets"])
            info["events"] = _load_ticket_events(conn, payload["tickets"])

        counts = {}
        for table in ("ticket", "kb_article", "calendar_slot", "change_request", "notification"):
            counts[table] = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]
        info["counts"] = counts
        return info
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DutyPilot 种子数据装载")
    parser.add_argument("--dataset", default=None, help="datasets/ 下的文件名（不含 .json）")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--reset", action="store_true", help="清空后重装（默认行为，显式写出更清楚）")
    group.add_argument("--no-reset", action="store_true", help="保留已有数据，追加装载")
    parser.add_argument("--no-kb", action="store_true")
    parser.add_argument("--no-calendar", action="store_true")
    parser.add_argument("--list", action="store_true", help="列出可用 dataset")
    args = parser.parse_args(argv)

    if args.list:
        for name in available_datasets():
            print(name)
        return 0

    info = seed(
        dataset=args.dataset,
        reset=not args.no_reset,
        with_kb=not args.no_kb,
        with_calendar=not args.no_calendar,
    )
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())