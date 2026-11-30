"""DutyPilot MCP servers（ticket / files / calendar）与共享组件。

注：plan 文档里的目录名是 `mcp/`，此处实现改为 `servers/`。
原因：PyPI 的 mcp 包本身占用了顶层 import 名 `mcp`，仓库根下的同名目录会
在 sys.path 上把它遮住，导致 `from mcp.server.fastmcp import FastMCP` 解析到本地目录而失败。
详见 docs/adr/0004-servers-dir-instead-of-mcp.md。
"""