"""门卫策略单测：风险分层必须与 plan 4.7 一致，且未知动作 fail-closed。"""

from __future__ import annotations

from datetime import datetime

import pytest

from policy.permissions import change_window_for, in_change_window
from policy.risk import assess
from servers.common.db import CST


def _ticket(**kw):
    base = {"id": "TK-1", "status": "open", "priority": "P1", "customer_value": 20, "queue": "SVC-L1"}
    base.update(kw)
    return base


# ---------------------------------------------------------------- 审批分层


@pytest.mark.parametrize(
    "action",
    ["ticket.list_tickets", "ticket.get_ticket", "ticket.list_events", "ticket.search_similar"],
)
def test_read_only_is_free(action):
    d = assess(action)
    assert d.allowed and not d.needs_approval and d.risk == "low"


def test_add_note_and_internal_notify_are_free():
    assert not assess("ticket.add_note").needs_approval
    assert not assess("ticket.notify_internal").needs_approval


def test_write_report_is_free():
    assert not assess("files.write_report").needs_approval


@pytest.mark.parametrize(
    "action",
    ["ticket.reassign", "ticket.create_change", "ticket.notify_customer", "calendar.create_event"],
)
def test_high_risk_actions_always_need_approval(action):
    d = assess(action, {}, _ticket())
    assert d.needs_approval and d.risk == "high" and d.timeout_policy == "deny"


def test_unknown_action_fails_closed():
    d = assess("ticket.drop_database")
    assert d.needs_approval, "未登记动作必须默认需审批，不能默认放行"


# ---------------------------------------------------------------- 条件审批


def test_normal_customer_open_to_in_progress_is_free():
    d = assess("ticket.update_status", {"to": "in_progress"}, _ticket(priority="P1", customer_value=20))
    assert d.allowed and not d.needs_approval


def test_p0_status_change_needs_approval():
    d = assess("ticket.update_status", {"to": "in_progress"}, _ticket(priority="P0", customer_value=5))
    assert d.needs_approval


def test_big_customer_threshold_needs_approval():
    d = assess("ticket.update_status", {"to": "in_progress"}, _ticket(priority="P2", customer_value=101))
    assert d.needs_approval
    d2 = assess("ticket.update_status", {"to": "in_progress"}, _ticket(priority="P2", customer_value=100))
    assert not d2.needs_approval, "等于阈值 100 万不应触发（条件是 >100）"


@pytest.mark.parametrize("to_status", ["resolved", "escalated"])
def test_resolve_and_escalate_always_need_approval(to_status):
    d = assess("ticket.update_status", {"to": to_status}, _ticket(priority="P2", customer_value=1))
    assert d.needs_approval


def test_pending_followup_is_compensation_not_approval():
    d = assess("ticket.update_status", {"to": "pending_followup"}, _ticket())
    assert d.allowed and not d.needs_approval


def test_closed_is_low_risk_archive_action():
    d = assess("ticket.update_status", {"to": "closed"}, _ticket(priority="P2", customer_value=1))
    assert d.allowed and not d.needs_approval


# ---------------------------------------------------------------- 变更窗口


def _dt(text):
    return datetime.fromisoformat(text).replace(tzinfo=CST)


def test_weekday_night_window_is_legal():
    legal, reason = in_change_window("2026-12-01T22:00:00+08:00", "2026-12-01T23:30:00+08:00")
    assert legal, reason


def test_window_crossing_midnight_is_legal():
    # 12-01 是周二，窗口延续到 12-02 01:30
    legal, reason = in_change_window("2026-12-01T22:30:00+08:00", "2026-12-02T01:30:00+08:00")
    assert legal, reason


def test_daytime_is_rejected():
    legal, reason = in_change_window("2026-12-01T14:00:00+08:00", "2026-12-01T15:00:00+08:00")
    assert not legal and "变更窗口" in reason


def test_weekend_is_rejected():
    # 12-05 周六
    legal, reason = in_change_window("2026-12-05T22:00:00+08:00", "2026-12-05T23:00:00+08:00")
    assert not legal


def test_early_morning_belongs_to_previous_workday_window():
    # 12-02 01:00 属于 12-01（周二）开始的窗口 → 合法
    legal, _ = in_change_window("2026-12-02T01:00:00+08:00", "2026-12-02T01:59:00+08:00")
    assert legal
    # 12-05 01:00 属于 12-04（周五）窗口 → 合法
    legal2, _ = in_change_window("2026-12-05T01:00:00+08:00", "2026-12-05T01:30:00+08:00")
    assert legal2
    # 12-06 01:00 属于 12-05（周六）→ 非法
    legal3, _ = in_change_window("2026-12-06T01:00:00+08:00", "2026-12-06T01:30:00+08:00")
    assert not legal3


def test_window_cannot_cross_boundary():
    legal, reason = in_change_window("2026-12-01T23:00:00+08:00", "2026-12-02T02:30:00+08:00")
    assert not legal and "边界" in reason


def test_end_before_start_rejected():
    legal, _ = in_change_window("2026-12-01T23:00:00+08:00", "2026-12-01T22:00:00+08:00")
    assert not legal


def test_change_window_helper():
    assert change_window_for(_dt("2026-12-01T23:00:00+08:00")) is not None
    assert change_window_for(_dt("2026-12-01T12:00:00+08:00")) is None
    assert change_window_for(_dt("2026-12-05T23:00:00+08:00")) is None