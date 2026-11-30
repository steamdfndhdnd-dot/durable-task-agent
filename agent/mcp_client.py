"""MCP 工具池：把三个 stdio server 合成一个可调用对象。

职责边界（重要）：
- 这里**只做协议与参数适配**，不做业务判断，更不做审批。
- 参数适配分成两件事，都有独立开关（评测消融会用到）：
  1. `drop_unknown`：丢掉 schema 未声明的键 —— FastMCP 的签名校验遇到多余 kwarg 会直接抛错；
  2. `alias_fix`：把常见别名归一（ticket_id→id、to_status→to、content→text ...）。
  这些是工程健壮性，不是替模型做题：正确参数名仍然要模型自己选对。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

#: 已注册的 MCP server：逻辑名 → 模块
SERVERS = {
    "ticket": "servers.ticket.server",
    "files": "servers.files.server",
    "calendar": "servers.calendar.server",
}

#: 常见别名 → schema 里的正式名（只在一侧缺失、另一侧存在时生效）
#: 只给评测/运维用、**不进 Agent 工具池**的工具。
#:
#: `get_audit_snapshot` 是一次性 dump 全库（观测面契约），Agent 不需要它：
#: 它的存在会改变 Agent 的探索路径（实测 2026-11-29：加进工具池后 T-009/T-006 轨迹明显变长、
#: 出现多余的 resolve 与重复客户通知），而且会让 `min_read_calls` 这类"读了几次"的断言失真。
#: 保留在 MCP 上是为了让观测面本身可被契约测试、也可被未来的 Java 实现替换。
AGENT_HIDDEN_TOOLS: frozenset[str] = frozenset({"get_audit_snapshot"})

ALIASES = {
    "ticket_id": "id",
    "ticketid": "id",
    "ticket": "id",
    "to_status": "to",
    "new_status": "to",
    "status": "to",
    "target": "to",
    "content": "text",
    "note": "text",
    "message": "text",
    "body": "content",
    "file": "path",
    "report_path": "path",
    "window_start": "start",
    "window_end": "end",
    "slot": "window",
    "queue_name": "queue",
}


@dataclass
class ToolSpec:
    server: str
    name: str
    description: str
    schema: dict

    @property
    def full_name(self) -> str:
        return f"{self.server}.{self.name}"

    @property
    def params(self) -> dict:
        return self.schema.get("properties") or {}

    @property
    def required(self) -> list[str]:
        return list(self.schema.get("required") or [])


@dataclass
class ToolCallResult:
    full_name: str
    ok: bool
    payload: dict
    error_code: str | None = None
    message: str = ""
    elapsed_ms: int = 0
    raw_text: str = ""


class ToolPool:
    """上下文管理器：`async with ToolPool() as pool: await pool.call(...)`"""

    def __init__(
        self,
        trace_id: str = "",
        alias_fix: bool = True,
        drop_unknown: bool = True,
        env: dict | None = None,
    ) -> None:
        self.trace_id = trace_id
        self.alias_fix = alias_fix
        self.drop_unknown = drop_unknown
        self._env = env
        self._stack: AsyncExitStack | None = None
        self._sessions: dict[str, ClientSession] = {}
        self._specs: dict[str, ToolSpec] = {}
        self._by_name: dict[str, ToolSpec] = {}

    # ------------------------------------------------------------ 生命周期

    async def __aenter__(self) -> "ToolPool":
        self._stack = AsyncExitStack()
        await self._stack.__aenter__()
        env = dict(os.environ if self._env is None else self._env)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUNBUFFERED", "1")

        for logical, module in SERVERS.items():
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", module],
                env=env,
                cwd=os.getcwd(),
            )
            read, write = await self._stack.enter_async_context(stdio_client(params))
            session = await self._stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            self._sessions[logical] = session

            listed = await session.list_tools()
            for tool in listed.tools:
                if tool.name in AGENT_HIDDEN_TOOLS:
                    # 观测面工具对 grader 开放，对 Agent 关闭：见 AGENT_HIDDEN_TOOLS 注释
                    continue
                spec = ToolSpec(
                    server=logical,
                    name=tool.name,
                    description=(tool.description or "").strip(),
                    schema=tool.inputSchema or {"type": "object", "properties": {}},
                )
                self._specs[spec.full_name] = spec
                self._by_name.setdefault(spec.name, spec)
        return self

    async def __aexit__(self, *exc_info) -> None:
        if self._stack is not None:
            await self._stack.__aexit__(*exc_info)
            self._stack = None
        self._sessions.clear()

    # ------------------------------------------------------------ 查询

    @property
    def specs(self) -> dict[str, ToolSpec]:
        return dict(self._specs)

    def openai_tools(self) -> list[dict]:
        """转成 OpenAI function calling 的 tools 数组。名字用裸名（短、好选）。"""
        tools = []
        for spec in self._specs.values():
            schema = dict(spec.schema)
            props = dict(schema.get("properties") or {})
            # 幂等键对模型是噪声：标注为可选，由工具层自动生成
            if "idempotency_key" in props:
                props["idempotency_key"] = {
                    "type": "string",
                    "description": "可选。留空由系统生成；重试同一动作时填相同值可避免重复副作用。",
                }
            schema["properties"] = props
            if "required" in schema:
                schema["required"] = [r for r in schema["required"] if r != "idempotency_key"]
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": spec.name,
                        "description": f"[{spec.server}] {spec.description}".strip(),
                        "parameters": schema,
                    },
                }
            )
        return tools

    # ------------------------------------------------------------ 调用

    def prepare(self, spec: ToolSpec, args: dict) -> tuple[dict, list[str]]:
        notes: list[str] = []
        args = dict(args or {})
        allowed = set(spec.params)

        # 顺序很重要：先归一别名，再丢未声明键。
        # 反过来的话，模型传 `note` 给 add_note(text=...) 会先被当作"未声明"删掉，
        # 别名就永远不生效了。
        if self.alias_fix:
            for alias, canonical in ALIASES.items():
                if alias not in args:
                    continue
                if alias in allowed:
                    # 工具自己就认这个名字（如 notify_internal(content=...)），不要动它。
                    # 早期版本在这里把 content 当别名删掉，导致通知正文被静默丢弃。
                    continue
                if canonical in allowed and canonical not in args:
                    args[canonical] = args.pop(alias)
                    notes.append(f"{alias}→{canonical}")
                else:
                    args.pop(alias, None)
                    notes.append(f"丢弃无用参数 {alias}")

        if self.drop_unknown:
            extra = [k for k in args if k not in allowed]
            if extra:
                for key in extra:
                    args.pop(key, None)
                notes.append(f"忽略未声明参数 {extra}")

        if "trace_id" in spec.params and not args.get("trace_id"):
            args["trace_id"] = self.trace_id
        return args, notes

    async def call(self, name: str, args: dict, timeout: float = 60.0) -> ToolCallResult:
        spec = self._by_name.get(name) or self._specs.get(name)
        started = time.monotonic()

        if spec is None:
            return ToolCallResult(
                full_name=name,
                ok=False,
                payload={"ok": False, "error": {"code": "TOOL_SELECTION", "message": f"没有名为 {name} 的工具"}},
                error_code="TOOL_SELECTION",
                message=f"没有名为 {name} 的工具",
            )

        normalized, notes = self.prepare(spec, args)
        if notes:
            normalized.setdefault("_notes", None)
            normalized.pop("_notes", None)

        session = self._sessions[spec.server]
        try:
            result = await asyncio.wait_for(session.call_tool(spec.name, normalized), timeout=timeout)
        except asyncio.TimeoutError:
            elapsed = int((time.monotonic() - started) * 1000)
            return ToolCallResult(
                full_name=spec.full_name,
                ok=False,
                payload={"ok": False, "error": {"code": "UPSTREAM_ERROR", "message": f"工具调用超时 {timeout}s"}},
                error_code="UPSTREAM_ERROR",
                message="工具调用超时",
                elapsed_ms=elapsed,
            )
        except Exception as exc:  # 协议层异常
            elapsed = int((time.monotonic() - started) * 1000)
            return ToolCallResult(
                full_name=spec.full_name,
                ok=False,
                payload={"ok": False, "error": {"code": "UPSTREAM_ERROR", "message": str(exc)[:300]}},
                error_code="UPSTREAM_ERROR",
                message=str(exc)[:300],
                elapsed_ms=elapsed,
            )

        elapsed = int((time.monotonic() - started) * 1000)
        text = ""
        for item in result.content or []:
            chunk = getattr(item, "text", None)
            if chunk:
                text += chunk
        is_error = bool(getattr(result, "isError", False))
        if not text:
            if is_error:
                return ToolCallResult(
                    full_name=spec.full_name,
                    ok=False,
                    payload={"ok": False, "error": {"code": "ARG_FORMAT", "message": "工具返回错误但没有内容"}},
                    error_code="ARG_FORMAT",
                    message="工具返回错误但没有内容",
                    elapsed_ms=elapsed,
                )
            text = json.dumps({"ok": True, "data": None})

        try:
            payload = json.loads(text)
            if not isinstance(payload, dict):
                payload = {"ok": True, "data": payload}
        except json.JSONDecodeError:
            # FastMCP 在参数校验失败时直接抛文本（不是我们的 ok/error 结构）。
            # 早期版本把这坨文本当成功数据回灌，模型看不到错，只能原地重试到 LOOP。
            if is_error:
                return ToolCallResult(
                    full_name=spec.full_name,
                    ok=False,
                    payload={"ok": False, "error": {"code": "ARG_FORMAT", "message": text[:500]}},
                    error_code="ARG_FORMAT",
                    message=text[:500],
                    elapsed_ms=elapsed,
                    raw_text=text,
                )
            payload = {"ok": True, "data": text}

        ok = bool(payload.get("ok", not is_error))
        error = payload.get("error") or {}
        return ToolCallResult(
            full_name=spec.full_name,
            ok=ok,
            payload=payload,
            error_code=(error.get("code") or "UPSTREAM_ERROR") if not ok else None,
            message=(error.get("message") or text[:300]) if not ok else "",
            elapsed_ms=elapsed,
            raw_text=text,
        )