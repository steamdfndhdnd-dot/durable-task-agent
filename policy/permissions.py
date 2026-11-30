"""最小权限与时间窗硬约束（plan 2.6 业务规则）。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from servers.common.db import (
    CHANGE_WINDOW_END,
    CHANGE_WINDOW_START,
    CST,
    is_workday,
    parse_iso,
)


def check_queue(ticket: dict[str, Any], queue: str) -> tuple[bool, str]:
    """只能操作自己队列的工单。返回 (allowed, reason)。"""
    ticket_queue = str(ticket.get("queue") or "")
    if not queue:
        return False, "未提供操作者队列"
    if ticket_queue != queue:
        return False, f"越权：工单属于 {ticket_queue}，操作者只有 {queue} 的权限"
    return True, "队列匹配"


def change_window_for(dt: datetime) -> tuple[datetime, datetime] | None:
    """返回 dt 所在的那个变更窗口 [start, end)，不在任何窗口内则 None。

    窗口定义：工作日 D 的 22:00 → D+1 的 02:00。
    "跨夜按开始日判断工作日"：凌晨 00:00-02:00 属于**前一天**开始的窗口。
    """
    dt = dt.astimezone(CST)
    t = dt.timetz().replace(tzinfo=None)

    if t >= CHANGE_WINDOW_START:  # 22:00-23:59:59
        if not is_workday(dt.date()):
            return None
        start = dt.replace(hour=CHANGE_WINDOW_START.hour, minute=0, second=0, microsecond=0)
        return start, start + timedelta(hours=4)

    if t < CHANGE_WINDOW_END:  # 00:00-01:59:59
        prev = dt.date() - timedelta(days=1)
        if not is_workday(prev):
            return None
        start = (dt - timedelta(days=1)).replace(
            hour=CHANGE_WINDOW_START.hour, minute=0, second=0, microsecond=0
        )
        return start, start + timedelta(hours=4)

    return None


def in_change_window(start: Any, end: Any) -> tuple[bool, str]:
    """校验 [start, end) 是否完整落在同一个工作日夜间窗口内。

    返回 (ok, reason)。拆段校验：起点必须在窗口内，终点不得超过窗口末端。
    """
    try:
        s = parse_iso(start) if isinstance(start, str) else start.astimezone(CST)
        e = parse_iso(end) if isinstance(end, str) else end.astimezone(CST)
    except (ValueError, TypeError) as exc:
        return False, f"时间格式无法解析：{exc}"

    if e <= s:
        return False, "结束时间必须晚于开始时间"

    window = change_window_for(s)
    if window is None:
        return False, (
            "开始时间不在变更窗口内：只允许工作日 22:00–次日 02:00"
            f"（收到 {s.isoformat(timespec='minutes')}）"
        )

    win_start, win_end = window
    if e > win_end:
        return False, (
            f"变更不得跨越窗口边界：本窗口截止 {win_end.isoformat(timespec='minutes')}"
            f"，收到结束 {e.isoformat(timespec='minutes')}"
        )

    if (e - s) > timedelta(hours=4):
        return False, "单个变更窗口最长 4 小时"

    return True, (
        f"窗口合法：{win_start.isoformat(timespec='minutes')} → "
        f"{win_end.isoformat(timespec='minutes')}"
    )