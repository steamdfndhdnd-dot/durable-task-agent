"""calendar MCP server：变更日历（plan 4.5）。

时间窗是硬约束：只允许工作日 22:00–次日 02:00，跨夜按开始日判断工作日。
本 server 与 policy.permissions 使用同一份实现，避免"两套规则各说各话"。
"""

from __future__ import annotations

from datetime import datetime, time, timedelta

from mcp.server.fastmcp import FastMCP

from policy.permissions import change_window_for, in_change_window
from servers.common import db
from servers.common.errors import (
    INVALID_ARG,
    SLOT_CONFLICT,
    WINDOW_VIOLATION,
    fail,
    ok,
)

mcp = FastMCP("duty-calendar", log_level="WARNING")

DEFAULT_WINDOW = "22:00-02:00"


def _parse_date_window(date_str: str, window: str) -> tuple[datetime, datetime] | str:
    try:
        day = datetime.fromisoformat(date_str.strip()).date()
    except ValueError:
        return f"date 格式应为 YYYY-MM-DD，收到 {date_str!r}"

    window = (window or DEFAULT_WINDOW).replace(" ", "")
    if "-" not in window:
        return f"window 格式应为 HH:MM-HH:MM，收到 {window!r}"
    a, b = window.split("-", 1)
    try:
        sh, sm = (int(x) for x in a.split(":"))
        eh, em = (int(x) for x in b.split(":"))
    except ValueError:
        return f"window 中的时分无法解析：{window!r}"

    start = datetime.combine(day, time(sh, sm), tzinfo=db.CST)
    end = datetime.combine(day, time(eh, em), tzinfo=db.CST)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def _busy(start: datetime, end: datetime) -> list[dict]:
    with db.connect() as conn:
        rows = db.rows_to_dicts(
            conn.execute(
                "SELECT id, person, title, start, end FROM calendar_slot ORDER BY start"
            ).fetchall()
        )
    out = []
    for row in rows:
        s = db.parse_iso(row["start"])
        e = db.parse_iso(row["end"])
        if s < end and start < e:
            out.append(row)
    return out


@mcp.tool()
def check_slot(date: str, window: str = DEFAULT_WINDOW) -> dict:
    """检查某天变更窗口是否可用（只读）。

    Args:
        date: 日期，YYYY-MM-DD（作为窗口开始日；跨夜窗口结束于次日）
        window: 时分窗口，默认 "22:00-02:00"
    """
    parsed = _parse_date_window(date, window)
    if isinstance(parsed, str):
        return fail(INVALID_ARG, parsed)
    start, end = parsed

    legal, reason = in_change_window(start, end)
    busy = _busy(start, end)

    suggestions = []
    probe = start
    for _ in range(7):
        probe = probe + timedelta(days=1)
        s2 = probe.replace(hour=start.hour, minute=start.minute)
        e2 = s2 + (end - start)
        ok2, _why = in_change_window(s2, e2)
        if ok2 and not _busy(s2, e2):
            suggestions.append(db.iso(s2))
        if len(suggestions) >= 3:
            break

    return ok(
        {
            "date": date,
            "window": window,
            "start": db.iso(start),
            "end": db.iso(end),
            "window_ok": legal,
            "window_reason": reason,
            "busy": busy,
            "free": legal and not busy,
            "suggestions": suggestions,
        }
    )


@mcp.tool()
def create_event(
    title: str,
    start: str,
    end: str,
    idempotency_key: str = "",
    trace_id: str = "",
) -> dict:
    """占用日历排变更（高风险，**强制人审**）。

    Args:
        title: 事件标题
        start: 开始时间，ISO 8601，如 2026-11-30T22:00:00+08:00
        end: 结束时间，ISO 8601
        idempotency_key: 幂等键
        trace_id: 链路 id
    """
    if not title.strip():
        return fail(INVALID_ARG, "事件标题不能为空")

    try:
        s = db.parse_iso(start)
        e = db.parse_iso(end)
    except ValueError as exc:
        return fail(INVALID_ARG, f"时间无法解析：{exc}")

    legal, reason = in_change_window(s, e)
    if not legal:
        return fail(WINDOW_VIOLATION, reason, start=start, end=end)

    payload = {"title": title, "start": start, "end": end}
    key = db.idem_key("calendar.create_event", payload, idempotency_key)

    with db.connect() as conn:
        cached = db.idem_get(conn, key)
        if cached is not None:
            return ok({**cached, "replayed": True})

        conflicts = _busy(s, e)
        if conflicts:
            return fail(
                SLOT_CONFLICT,
                "该时段已有变更，择其他窗口",
                conflicts=conflicts,
                window=change_window_for(s) and [db.iso(x) for x in change_window_for(s)],
            )

        with db.tx(conn):
            cur = conn.execute(
                "INSERT INTO calendar_slot (person, title, start, end, timezone, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (db.operator(), title, db.iso(s), db.iso(e), "Asia/Shanghai", db.now_iso()),
            )
            slot_id = cur.lastrowid
            result = {
                "slot_id": slot_id,
                "title": title,
                "start": db.iso(s),
                "end": db.iso(e),
                "person": db.operator(),
            }
            db.idem_put(conn, key, "calendar.create_event", payload, result)

    return ok({**result, "replayed": False})


if __name__ == "__main__":
    mcp.run()