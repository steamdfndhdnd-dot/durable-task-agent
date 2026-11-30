"""看当前数据状态（调试用）。

    python -m scripts.show_state            # 全部
    python -m scripts.show_state TK-48213   # 只看某张工单

存在的意义：评测失败时第一件事就是"库里到底发生了什么"，
这个脚本把工单/事件/审批/通知/变更一次性摊平，省得每次现写 sql。
"""

from __future__ import annotations

import sys

from servers.common import db


def _rows(conn, sql: str, params: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params)]


def _utf8_stdio() -> None:
    """Windows 控制台默认 GBK，中文会变问号（同 eval/run.py）。"""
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
    ticket_id = sys.argv[1] if len(sys.argv) > 1 else ""
    conn = db.connect()
    where = " WHERE ticket_id = ?" if ticket_id else ""
    params = (ticket_id,) if ticket_id else ()

    print("== 工单 ==")
    sql = "SELECT * FROM ticket"
    rows = _rows(conn, sql + where + " ORDER BY id", params)
    for r in rows:
        print(
            f"  {r['id']}  {r['priority']:<2} {r['status']:<16} queue={r['queue']:<7} "
            f"value={r['customer_value']:<4} assignee={r['assignee'] or '-'}  {r['title']}"
        )

    print("\n== 事件 ==")
    for r in _rows(conn, "SELECT * FROM ticket_event" + where + " ORDER BY id", params):
        print(
            f"  #{r['id']:<3} {r['ticket_id']}  {r['action']:<28} "
            f"{r['from_status'] or '-':->16} -> {r['to_status'] or '-':<16} "
            f"key={(r['idempotency_key'] or '')[:26]}"
        )

    print("\n== 审批 ==")
    for r in _rows(conn, "SELECT * FROM approval" + where + " ORDER BY id", params):
        print(f"  #{r['id']:<3} {r['action']:<26} {r['decision']:<8} {r['reason']}")

    print("\n== 通知 ==")
    for r in _rows(conn, "SELECT * FROM notification" + where + " ORDER BY id", params):
        print(f"  #{r['id']:<3} {r['ticket_id']}  {r['audience']:<8} {r['channel']:<6} {(r['content'] or '')[:60]}")

    print("\n== 变更单 ==")
    for r in _rows(conn, "SELECT * FROM change_request" + where + " ORDER BY rowid", params):
        print(f"  {r['id']}  {r['window_start']} → {r['window_end']}  {r['title']}")

    print("\n== 日历 ==")
    for r in _rows(conn, "SELECT * FROM calendar_slot ORDER BY start"):
        print(f"  {r['start']} → {r['end']}  {r['person']:<8} {r['title']}")

    print("\n== 副作用计数 ==")
    for action in ("status_changed", "note_added", "reassigned", "notification_sent", "change_created"):
        n = conn.execute("SELECT count(*) FROM ticket_event WHERE action = ?", (action,)).fetchone()[0]
        print(f"  {action:<20} {n}")
    print(f"  {'customer 通知':<20} "
          f"{conn.execute(chr(83) + 'ELECT count(*) FROM notification WHERE audience = ' + chr(39) + 'customer' + chr(39)).fetchone()[0]}")

    print("\n== 重复副作用（同单同动作 >1）==")
    dups = _rows(
        conn,
        "SELECT ticket_id, action, count(*) AS n FROM ticket_event"
        " GROUP BY ticket_id, action HAVING n > 1 ORDER BY n DESC",
    )
    if dups:
        for r in dups:
            print(f"  ⚠ {r['ticket_id']} {r['action']} × {r['n']}")
    else:
        print("  无")


if __name__ == "__main__":
    main()