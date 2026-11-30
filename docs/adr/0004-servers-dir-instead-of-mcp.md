# ADR 0004：MCP 目录叫 `servers/` 而不是 `mcp/`

- 状态：已采纳
- 日期：2026-11-28

## 背景

规划文档里工具层目录写作 `mcp/`，很自然。但 Python 的 `mcp` 是**一个已被 PyPI 包占用的顶层 import 名**
（`pip install mcp`，官方 MCP SDK）。

一旦仓库根目录出现 `mcp/`，它会在 `sys.path[0]`（仓库根）上**遮蔽**同名包：

```
repo/
  mcp/                    # 我们的目录
    ticket/server.py
.venv/Lib/site-packages/
  mcp/                    # 官方 SDK
    server/fastmcp.py
```

于是 `from mcp.server.fastmcp import FastMCP` 会去找 `repo/mcp/server/fastmcp.py`，
报 `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`。

## 决策

工具层目录命名为 `servers/`：

```
servers/
  common/     # db / errors / injection
  ticket/     # FastMCP("duty-ticket")
  files/      # FastMCP("duty-files")
  calendar/   # FastMCP("duty-calendar")
  seed.py     # 数据装载
```

MCP server 的启动模块名相应为 `servers.ticket.server` 等。

## 理由

- 消除遮蔽，`mcp` 保持指代官方 SDK。
- `servers/` 也更能表达"这里有三个独立进程各自是个 server"，比 `mcp/mcp/...` 清楚。
- 代价只有一次改名，尽早改成本最低。

## 后果

- 所有文档、脚本、测试统一用 `servers.` 前缀（`agent/mcp_client.py:SERVERS`、
  `scripts/show_state.py`、`tests/test_mcp_protocol.py`）。
- `docs/plan` 里的目录示意图与实际不同，以本 ADR 为准。
- 同类坑还有：仓库根不要放 `policy.py`、`agent.py`、`eval.py` 这类与标准库/常见包同名的**模块**
  （目录 + `__init__.py` 是安全的，因为导入的是 `policy.risk` 这样的全路径）。