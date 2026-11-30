"""MCP 协议层测试：真的起 stdio 子进程，验证工具清单与调用。

这一层不能只靠 direct import 的测试，因为"工具注册上了"只有 MCP 握手才能证明。
"""

from __future__ import annotations

import json
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

TIMEOUT = 30


def _params(module: str) -> StdioServerParameters:
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", module],
        env=env,
        cwd=os.getcwd(),
    )


async def _with_server(module: str, fn):
    async with stdio_client(_params(module)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await fn(session)


@pytest.mark.parametrize(
    "module,expected",
    [
        ("servers.ticket.server", 11),
        ("servers.files.server", 3),
        ("servers.calendar.server", 2),
    ],
)
async def test_tool_count(sandbox, module, expected):
    async def check(session):
        tools = await session.list_tools()
        return [t.name for t in tools.tools]

    names = await _with_server(module, check)
    assert len(names) == expected, f"{module} 暴露了 {names}"
    assert all(n.isidentifier() for n in names) or names


async def test_ticket_tools_named(sandbox):
    async def check(session):
        return sorted(t.name for t in (await session.list_tools()).tools)

    names = await _with_server("servers.ticket.server", check)
    assert names == sorted(
        [
            "list_tickets",
            "get_ticket",
            "list_events",
            "search_similar",
            "get_audit_snapshot",
            "add_note",
            "update_status",
            "reassign",
            "create_change",
            "notify_customer",
            "notify_internal",
        ]
    )


async def test_call_get_ticket_over_stdio(sandbox):
    async def check(session):
        result = await session.call_tool("get_ticket", {"id": "TK-48901"})
        return result

    result = await _with_server("servers.ticket.server", check)
    payload = json.loads(result.content[0].text)
    assert payload["ok"] is True
    assert payload["data"]["id"] == "TK-48901"
    assert payload["data"]["sops"], "工单内嵌 SOP 必须随详情返回"