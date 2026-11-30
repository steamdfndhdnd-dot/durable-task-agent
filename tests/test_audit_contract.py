"""审计快照契约测试：把"观测面"锁在 audit-snapshot/v1 上。

为什么这层测试不能省：
`eval/grader.py` 的 29 个断言键全部建立在 Snapshot 上。如果观测面又偷偷直读库，
换实现（例如业务后端换成 Java 进程）时这些断言要整批重写。
这里钉死四件事：

1. 契约本身完整（顶层键、版本、字段）；
2. grader 只走契约，不再 import 存储层；
3. 进程内入口与 MCP 入口返回**同一形状**（未来 Java 实现按这个形状交付）；
4. "重置世界"是夹具，不是业务能力（生产环境必须拒绝）。
"""

from __future__ import annotations

import json
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from eval import grader
from servers import seed as seeder
from servers.common import audit

TIMEOUT = 30


# ---------------------------------------------------------------- 契约本身


def test_snapshot_shape_is_complete(sandbox):
    payload = audit.snapshot()
    assert audit.validate(payload) == []
    assert payload["version"] == audit.SNAPSHOT_VERSION
    assert isinstance(payload["tickets"], dict) and payload["tickets"]
    assert isinstance(payload["events"], list)
    assert isinstance(payload["files_skipped"], list)
    assert set(payload["cursor"]) == {"event_id", "since_event_id"}


def test_snapshot_tickets_indexed_by_id(sandbox):
    payload = audit.snapshot(include_files=False)
    for ticket_id, row in payload["tickets"].items():
        assert row["id"] == ticket_id, "tickets 必须是 {ticket_id: row} 的索引"
        assert "status" in row


def test_validate_detects_missing_key(sandbox):
    payload = audit.snapshot(include_files=False)
    broken = dict(payload)
    broken.pop("cursor")
    assert any("cursor" in p for p in audit.validate(broken))


def test_validate_detects_version_drift(sandbox):
    payload = dict(audit.snapshot(include_files=False))
    payload["version"] = "audit-snapshot/v0"
    assert any("版本不符" in p for p in audit.validate(payload))


def test_files_snapshot_contains_sandbox(sandbox):
    payload = audit.snapshot()
    assert any(path.startswith("policies/") for path in payload["files"]), "文件沙箱快照缺失"


# ---------------------------------------------------------------- 观测面解耦


def test_grader_does_not_touch_storage():
    """grader 一旦又直读库，这条先炸 —— 这是这套改造的核心不变量。"""
    assert not hasattr(grader, "db"), "grader 不应再 import servers.common.db"
    source = (grader.__file__ and open(grader.__file__, encoding="utf-8").read()) or ""
    assert "db.connect(" not in source
    assert "SELECT " not in source


def test_grader_snapshot_matches_contract(sandbox):
    seeder.seed(dataset="report_three", reset=True)
    payload = audit.snapshot()
    snap = grader.take_snapshot()
    assert snap.version == audit.SNAPSHOT_VERSION
    assert set(snap.tickets) == set(payload["tickets"])
    assert snap.files == payload["files"]
    assert len(snap.events) == len(payload["events"])


def test_snapshot_from_dict_rejects_bad_payload():
    with pytest.raises(ValueError):
        grader.Snapshot.from_dict({"version": "nope"})


# ---------------------------------------------------------------- 增量游标


def test_incremental_cursor_after_seed(sandbox):
    first = audit.snapshot(include_files=False)
    cursor = first["cursor"]["event_id"]
    delta = audit.snapshot(since_event_id=cursor, include_files=False)
    assert delta["events"] == []
    assert delta["cursor"]["event_id"] == cursor, "空增量时游标不能倒退"
    assert delta["files"] == {}


def test_incremental_sees_new_event(sandbox):
    from servers.ticket.server import add_note

    seeded = audit.snapshot(include_files=False)
    cursor = seeded["cursor"]["event_id"]
    ticket_id = sorted(seeded["tickets"])[0]
    add_note(id=ticket_id, text="契约测试：增量可见", idempotency_key="contract-incremental")

    delta = audit.snapshot(since_event_id=cursor, include_files=False)
    assert [e["action"] for e in delta["events"]] == ["note_added"]
    assert delta["events"][0]["ticket_id"] == ticket_id
    assert delta["cursor"]["event_id"] > cursor


def test_negative_cursor_rejected():
    with pytest.raises(ValueError):
        audit.snapshot(since_event_id=-1)


# ---------------------------------------------------------------- MCP 入口同形


def _params(module: str) -> StdioServerParameters:
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return StdioServerParameters(command=sys.executable, args=["-m", module], env=env, cwd=os.getcwd())


async def test_mcp_tool_returns_same_shape(sandbox):
    async with stdio_client(_params("servers.ticket.server")) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("get_audit_snapshot", {"include_files": False})

    payload = json.loads(result.content[0].text)
    assert payload["ok"] is True
    data = payload["data"]
    assert audit.validate(data) == []
    assert data["version"] == audit.SNAPSHOT_VERSION
    # 与进程内入口逐键同形
    inproc = audit.snapshot(include_files=False)
    assert set(data) == set(inproc)
    assert set(data["tickets"]) == set(inproc["tickets"])


async def test_mcp_tool_rejects_negative_cursor(sandbox):
    async with stdio_client(_params("servers.ticket.server")) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("get_audit_snapshot", {"since_event_id": -5})

    payload = json.loads(result.content[0].text)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INVALID_ARG"


# ---------------------------------------------------------------- 夹具闸门


def test_seed_reset_blocked_in_production(sandbox, monkeypatch):
    monkeypatch.setenv(seeder.ENV_VAR, "production")
    with pytest.raises(RuntimeError, match="测试夹具"):
        seeder.seed(dataset="report_three", reset=True)


def test_seed_without_reset_allowed_in_production(sandbox, monkeypatch):
    monkeypatch.setenv(seeder.ENV_VAR, "production")
    info = seeder.seed(dataset=None, reset=False, with_kb=False, with_calendar=False)
    assert "counts" in info


def test_policy_treats_snapshot_as_read_only():
    from policy.risk import assess

    decision = assess("ticket.get_audit_snapshot", {}, None)
    assert decision.allowed is True
    assert decision.needs_approval is False


# ---------------------------------------------------------------- 工具体集防漂移


_SERVERS = {
    "servers.ticket.server": "ticket",
    "servers.files.server": "files",
    "servers.calendar.server": "calendar",
}


async def _live_tools() -> dict[str, set[str]]:
    """真起三个 server，拿 tools/list。"""
    out: dict[str, set[str]] = {}
    for module, prefix in _SERVERS.items():
        async with stdio_client(_params(module)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                out[prefix] = {t.name for t in (await session.list_tools()).tools}
    return out


async def test_grader_tool_sets_match_live_servers(sandbox):
    """grader 里的工具白名单必须与真实 tools/list 一致。

    加一个 MCP 工具而忘了改 `eval/grader.py::ALL_TOOL_NAMES`，会让所有带 trace 的任务
    被判 `tool_whitelist` 越界 —— 评测数字整体失真却看不出原因（2026-11-29 真踩过）。
    """
    live = await _live_tools()
    live_bare = {name for names in live.values() for name in names}
    assert live_bare == set(grader.ALL_TOOL_NAMES), (
        f"grader.ALL_TOOL_NAMES 与真实工具集不一致："
        f"多出 {sorted(set(grader.ALL_TOOL_NAMES) - live_bare)}，"
        f"缺少 {sorted(live_bare - set(grader.ALL_TOOL_NAMES))}"
    )
    assert {grader._bare(x) for x in grader.READ_ONLY_ACTIONS} <= live_bare


async def test_read_only_single_source_of_truth(sandbox):
    """只读集合只有一个真源（`policy/risk.py::READ_ONLY`），且里面不许有幽灵工具。"""
    from policy.risk import READ_ONLY

    live = await _live_tools()
    prefixed = {f"{prefix}.{name}" for prefix, names in live.items() for name in names}

    ghosts = set(READ_ONLY) - prefixed
    assert not ghosts, f"policy.READ_ONLY 登记了不存在的工具：{sorted(ghosts)}"
    assert grader.READ_ONLY_ACTIONS is READ_ONLY, "grader 的只读集合必须直接引用 policy 的那一份"


async def test_observability_tool_hidden_from_agent(sandbox):
    """观测面工具在对 Agent 的工具池里必须不可见，但在 MCP 层仍然可用。"""
    from agent.mcp_client import AGENT_HIDDEN_TOOLS, ToolPool

    assert AGENT_HIDDEN_TOOLS == frozenset({"get_audit_snapshot"})

    async with ToolPool() as pool:
        exposed = {t["function"]["name"] for t in pool.openai_tools()}

    assert not (exposed & AGENT_HIDDEN_TOOLS), f"Agent 工具池泄漏了观测面工具：{sorted(exposed & AGENT_HIDDEN_TOOLS)}"
    assert "get_ticket" in exposed  # 正常工具仍在


# ---------------------------------------------------------------- 人工审批通道


def test_mock_approver_does_not_touch_storage():
    from eval import mock_approver

    assert not hasattr(mock_approver, "db"), "mock_approver 应走 human_channel，不直连库"


def test_human_channel_record_and_reuse(sandbox):
    from servers.common import human_channel

    params = {"ticket_id": "TK-48901", "to_status": "resolved"}
    assert human_channel.find_prior_decision("task-x", "ticket.update_status", params) is None

    approval_id = human_channel.record_decision(
        task_id="task-x",
        action="ticket.update_status",
        params=params,
        decision="approve",
        reason="口径已确认",
        decider="tester",
        trace_id="trace-x",
    )
    assert approval_id > 0

    prior = human_channel.find_prior_decision("task-x", "ticket.update_status", params)
    assert prior is not None and prior["id"] == approval_id and prior["decision"] == "approve"

    # 参数规范化：键序不同的等价参数必须命中同一条
    reordered = {"to_status": "resolved", "ticket_id": "TK-48901"}
    assert human_channel.find_prior_decision("task-x", "ticket.update_status", reordered)["id"] == approval_id


def test_human_channel_rejects_unknown_decision(sandbox):
    from servers.common import human_channel

    with pytest.raises(ValueError):
        human_channel.record_decision(
            task_id="task-y",
            action="ticket.reassign",
            params={},
            decision="maybe",
            reason="",
            decider="tester",
        )


@pytest.mark.parametrize("module", ["servers.ticket.server", "servers.files.server", "servers.calendar.server"])
async def test_no_approval_tool_reachable_by_agent(sandbox, module):
    """Agent 永远不能自己批自己：工具集里不允许出现审批类动作。"""
    banned = ("approve", "approval", "decide", "decision", "grant", "authorize")

    async with stdio_client(_params(module)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            names = [t.name.lower() for t in (await session.list_tools()).tools]

    offenders = [n for n in names if any(word in n for word in banned)]
    assert not offenders, f"{module} 暴露了审批类工具：{offenders}"
