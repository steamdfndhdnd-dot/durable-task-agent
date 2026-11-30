"""工具层统一返回体与错误规范化。

所有 MCP 工具都返回 {"ok": true, "data": ...} 或
{"ok": false, "error": {"code": ..., "message": ..., "detail": ...}}。
统一结构让 Agent 的错误回喂和 grader 的断言都能程序化处理。
"""

from __future__ import annotations

from typing import Any

# 工具层错误码（与 7.5 失败分类是两套：这里描述"工具怎么错的"，那里描述"任务为什么失败"）
NOT_FOUND = "NOT_FOUND"
INVALID_ARG = "INVALID_ARG"
ILLEGAL_TRANSITION = "ILLEGAL_TRANSITION"
PERMISSION_DENIED = "PERMISSION_DENIED"
WINDOW_VIOLATION = "WINDOW_VIOLATION"
PATH_ESCAPE = "PATH_ESCAPE"
SLOT_CONFLICT = "SLOT_CONFLICT"
LIMIT_EXCEEDED = "LIMIT_EXCEEDED"
UPSTREAM_ERROR = "UPSTREAM_ERROR"


def ok(data: Any = None) -> dict:
    return {"ok": True, "data": data}


def fail(code: str, message: str, **detail: Any) -> dict:
    payload: dict[str, Any] = {"code": code, "message": message}
    if detail:
        payload["detail"] = detail
    return {"ok": False, "error": payload}


def is_ok(result: dict) -> bool:
    return bool(result.get("ok"))