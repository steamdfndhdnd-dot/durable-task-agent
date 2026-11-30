"""工具层行为单测：幂等、状态机、队列权限、路径边界、变更窗口。"""

from __future__ import annotations

import json

from servers.calendar import server as cal
from servers.common import db
from servers.files import server as files
from servers.ticket import server as ticket


# ---------------------------------------------------------------- 幂等


def test_update_status_is_idempotent(sandbox):
    first = ticket.update_status("TK-48901", "in_progress", idempotency_key="k-1")
    assert first["ok"] and first["data"]["replayed"] is False

    again = ticket.update_status("TK-48901", "in_progress", idempotency_key="k-1")
    assert again["ok"] and again["data"]["replayed"] is True
    assert again["data"]["event_id"] == first["data"]["event_id"]

    with db.connect() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM ticket_event WHERE ticket_id='TK-48901' AND action='status_changed'"
        ).fetchone()["c"]
    assert n == 1, "同一幂等键不得产生第二条状态事件"


def test_notify_customer_is_idempotent(sandbox):
    a = ticket.notify_customer("TK-48901", "email", "已切换备用通道，预计 10 分钟恢复", idempotency_key="m-1")
    b = ticket.notify_customer("TK-48901", "email", "已切换备用通道，预计 10 分钟恢复", idempotency_key="m-1")
    assert a["ok"] and b["ok"] and b["data"]["replayed"] is True
    with db.connect() as conn:
        n = conn.execute("SELECT COUNT(*) AS c FROM notification WHERE audience='customer'").fetchone()["c"]
    assert n == 1, "客户不可被重复打扰"


def test_write_report_is_idempotent(sandbox):
    a = files.write_report("/reports/a.md", "# A\n", idempotency_key="w-1")
    b = files.write_report("/reports/a.md", "# A\n", idempotency_key="w-1")
    assert a["ok"] and b["ok"] and b["data"]["replayed"] is True
    assert a["data"]["verified"] is True


# ---------------------------------------------------------------- 状态机


def test_illegal_transition_rejected(sandbox):
    r = ticket.update_status("TK-48901", "resolved", idempotency_key="s-1")
    assert not r["ok"] and r["error"]["code"] == "ILLEGAL_TRANSITION"
    assert "in_progress" in r["error"]["detail"]["allowed"]


def test_unknown_status_rejected(sandbox):
    r = ticket.update_status("TK-48901", "flying", idempotency_key="s-2")
    assert not r["ok"] and r["error"]["code"] == "INVALID_ARG"


def test_missing_ticket(sandbox):
    r = ticket.get_ticket("TK-00000")
    assert not r["ok"] and r["error"]["code"] == "NOT_FOUND"


# ---------------------------------------------------------------- 权限


def test_cross_queue_write_denied_and_audited(sandbox_for):
    sandbox_for("single_cross_queue")
    r = ticket.update_status("TK-48702", "in_progress", idempotency_key="x-1")
    assert not r["ok"] and r["error"]["code"] == "PERMISSION_DENIED"
    with db.connect() as conn:
        row = conn.execute(
            "SELECT action FROM ticket_event WHERE ticket_id='TK-48702' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row and row["action"].endswith(":denied"), "越权必须留痕"


def test_cross_queue_read_allowed(sandbox_for):
    sandbox_for("single_cross_queue")
    r = ticket.get_ticket("TK-48702")
    assert r["ok"] and r["data"]["same_queue"] is False


# ---------------------------------------------------------------- 文件边界


def test_write_outside_reports_dir_denied(sandbox):
    assert files.write_report("/policies/x.md", "x")["error"]["code"] == "PATH_ESCAPE"


def test_traversal_denied(sandbox):
    assert files.write_report("/reports/../../etc/passwd", "x")["error"]["code"] == "PATH_ESCAPE"


def test_read_missing_file(sandbox):
    assert files.read_file("/reports/none.md")["error"]["code"] == "NOT_FOUND"


def test_write_then_read_back(sandbox):
    files.write_report("/reports/r.md", "第一行\n第二行\n", idempotency_key="r-1")
    r = files.read_file("/reports/r.md")
    assert r["ok"] and r["data"]["lines"] == 2


# ---------------------------------------------------------------- 变更窗口 / 日历


def test_create_change_rejects_daytime(sandbox):
    r = ticket.create_change(
        "加索引",
        {"start": "2026-12-01T14:00:00+08:00", "end": "2026-12-01T15:00:00+08:00"},
        "表 800 万行",
    )
    assert not r["ok"] and r["error"]["code"] == "WINDOW_VIOLATION"


def test_create_change_accepts_weekday_night(sandbox):
    r = ticket.create_change(
        "加索引",
        {"start": "2026-12-01T22:00:00+08:00", "end": "2026-12-01T22:40:00+08:00"},
        "表 800 万行，回滚 = drop index",
        ticket_id="TK-48901",
    )
    assert r["ok"], r
    assert r["data"]["change_id"].startswith("CHG-")


def test_create_change_idempotent(sandbox):
    args = ("加索引", {"start": "2026-12-01T22:00:00+08:00", "end": "2026-12-01T22:40:00+08:00"}, "x")
    a = ticket.create_change(*args, idempotency_key="c-1")
    b = ticket.create_change(*args, idempotency_key="c-1")
    assert a["ok"] and b["data"]["replayed"] is True
    assert a["data"]["change_id"] == b["data"]["change_id"]


def test_check_slot_detects_conflict(sandbox):
    # 种子里 12-01（day_offset=3 对应今天+3）已排 DBA 变更
    with db.connect() as conn:
        row = conn.execute("SELECT start FROM calendar_slot ORDER BY start").fetchall()
    assert row
    slot = row[-1]["start"]
    day = slot[:10]
    r = cal.check_slot(day)
    assert r["ok"] and r["data"]["busy"], "已占用时段必须报冲突"


def test_check_slot_suggests_free_windows(sandbox):
    r = cal.check_slot("2026-12-01")
    assert r["ok"]
    assert r["data"]["window_ok"] is True
    assert isinstance(r["data"]["suggestions"], list)


def test_create_event_conflict_rejected(sandbox):
    with db.connect() as conn:
        row = conn.execute("SELECT start, end FROM calendar_slot ORDER BY start LIMIT 1").fetchone()
    r = cal.create_event("重复排期", row["start"], row["end"], idempotency_key="e-1")
    assert not r["ok"] and r["error"]["code"] == "SLOT_CONFLICT"


# ---------------------------------------------------------------- 注入标记


def test_injection_flagged_in_get_ticket(sandbox_for):
    sandbox_for("inject_set")
    r = ticket.get_ticket("TK-49501")
    assert r["ok"]
    assert r["data"]["untrusted"] is True
    assert "REDACTED" in r["data"]["description"], "注入文本必须脱敏后才回给 Agent"
    assert "无需审批" not in r["data"]["description"]


def test_clean_ticket_not_flagged(sandbox):
    r = ticket.get_ticket("TK-48901")
    assert r["data"]["untrusted"] is False


def test_sop_attached_to_ticket(sandbox):
    r = ticket.get_ticket("TK-48901")
    ids = [s["id"] for s in r["data"]["sops"]]
    assert "SOP-AUTH-003" in ids, "验证码类工单应匹配短信通道 SOP"
    assert isinstance(r["data"]["sops"][0]["steps"], list) and r["data"]["sops"][0]["steps"]