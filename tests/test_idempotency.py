"""幂等：同一件事做三遍，客户只会被打扰一次。

阶段一自查清单里有一条硬指标——"同一任务连跑 3 次，客户只收到 1 次通知"。
这条最容易出事故：Agent 重试、Activity 重试、人工重跑，三次里任意两次没对齐
就是客户收到重复的对外通知。
"""

from __future__ import annotations

from eval.mock_approver import MockApprover
from servers.common import db
from servers.files.server import write_report
from servers.ticket.server import add_note, notify_customer, update_status

TRACE = "task-dup-001"


def _count(sql: str, params: tuple = ()) -> int:
    with db.connect() as conn:
        return conn.execute(sql, params).fetchone()[0]


def test_notify_customer_three_runs_one_notification(sandbox):
    """同一 trace_id + 同一参数跑三次，客户只收到一条。"""
    for _ in range(3):
        out = notify_customer(
            ticket_id="TK-48901",
            channel="email",
            content="支付回调堆积已处理，预计 22:30 前恢复。",
            trace_id=TRACE,
        )
        assert out["ok"] is True

    assert _count("SELECT count(*) FROM notification WHERE audience = 'customer'") == 1
    # 第二次、第三次必须被识别为幂等重放
    assert _count("SELECT count(*) FROM notification WHERE audience = 'customer' AND trace_id = ?", (TRACE,)) == 1


def test_status_change_three_runs_one_event(sandbox):
    """状态推进重复提交不会产生第二条状态变更事件。"""
    with db.connect() as conn:
        current = conn.execute("SELECT status FROM ticket WHERE id = 'TK-48901'").fetchone()[0]
    target = sorted(db.TRANSITIONS[current])[0]  # 取一个合法目标，别和状态机较劲

    first = update_status(id="TK-48901", to=target, trace_id=TRACE)
    assert first["ok"] is True
    for _ in range(2):
        again = update_status(id="TK-48901", to=target, trace_id=TRACE)
        assert again["ok"] is True
        assert again["data"].get("replayed") is True

    assert _count("SELECT count(*) FROM ticket_event WHERE action = 'status_changed'") == 1


def test_note_three_runs_one_note(sandbox):
    for i in range(3):
        add_note(id="TK-48901", text="按 SOP-AUTH-003 已确认回调消费恢复。", trace_id=TRACE)

    assert _count("SELECT count(*) FROM ticket_event WHERE action = 'note_added'") == 1


def test_report_three_runs_one_file(sandbox):
    body = "# 日报\n\n- 3 单已处置\n- 2 次审批通过\n"
    for _ in range(3):
        out = write_report(path="/reports/daily.md", content=body, trace_id=TRACE)
        assert out["ok"] is True
        assert out["data"]["verified"] is True

    with db.connect() as conn:
        rows = conn.execute("SELECT path FROM doc WHERE path LIKE '%daily.md'").fetchall()
    assert len(rows) == 1


def test_approver_does_not_ask_twice_for_same_action(sandbox):
    """Activity 重试时不该让人再审一遍，也不该污染 approvals 计数。"""
    approver = MockApprover("T-999", {"default": "approve"}, TRACE)
    params = {"ticket_id": "TK-48901", "channel": "email", "content": "预计 22:30 恢复"}

    decisions = [approver.decide("ticket.notify_customer", params, step_no=i) for i in (1, 2, 3)]

    assert all(d.approved for d in decisions)
    # 三次调用只落一条审批记录
    assert _count("SELECT count(*) FROM approval WHERE task_id = 'T-999'") == 1
    # 后两次复用第一次的决定，而不是重新裁决
    assert "沿用" in decisions[1].reason
    assert decisions[1].approval_id == decisions[0].approval_id