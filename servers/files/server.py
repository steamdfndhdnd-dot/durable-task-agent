"""files MCP server：文件库与日报（plan 4.5）。

安全边界：
- 所有路径解析后必须落在 files_root 之内（防 ../ 穿越）。
- 只有 write_report 能写，且写入路径必须位于 /reports 之下。
- 写后立即回读校验（size + 行数），不靠"我以为写成功了"。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from servers.common import db
from servers.common.errors import (
    INVALID_ARG,
    NOT_FOUND,
    PATH_ESCAPE,
    UPSTREAM_ERROR,
    fail,
    ok,
)

mcp = FastMCP("duty-files", log_level="WARNING")

REPORT_PREFIX = "reports"


def _root() -> Path:
    root = db.files_root().resolve()
    root.mkdir(parents=True, exist_ok=True)
    (root / REPORT_PREFIX).mkdir(parents=True, exist_ok=True)
    return root


def _resolve(rel: str) -> tuple[Path | None, str | None]:
    """把外部传入的路径解析为 files_root 下的绝对路径。返回 (path, error)。"""
    root = _root()
    raw = (rel or "/").strip().replace("\\", "/")
    if raw.startswith("/"):
        raw = raw[1:]
    target = (root / raw).resolve() if raw else root
    try:
        target.relative_to(root)
    except ValueError:
        return None, f"路径越界：{rel!r} 不在文件库根目录内"
    return target, None


def _index(conn, path: Path) -> None:
    rel = path.relative_to(_root()).as_posix()
    stat = path.stat()
    conn.execute(
        "INSERT OR REPLACE INTO doc (path, name, size, updated_at, permission_tag)"
        " VALUES (?, ?, ?, ?, ?)",
        (rel, path.name, stat.st_size, db.now_iso(), "internal"),
    )


@mcp.tool()
def list_dir(path: str = "/") -> dict:
    """列出目录内容（只读）。

    Args:
        path: 相对文件库根的路径，如 "/" 或 "/reports"
    """
    target, err = _resolve(path)
    if err:
        return fail(PATH_ESCAPE, err)
    if not target.exists():
        return fail(NOT_FOUND, f"目录不存在：{path}")
    if not target.is_dir():
        return fail(INVALID_ARG, f"不是目录：{path}")

    entries = []
    for item in sorted(target.iterdir()):
        stat = item.stat()
        entries.append(
            {
                "name": item.name,
                "type": "dir" if item.is_dir() else "file",
                "size": 0 if item.is_dir() else stat.st_size,
                "updated_at": db.iso(datetime.fromtimestamp(stat.st_mtime, db.CST)),
            }
        )
    return ok({"path": path, "count": len(entries), "entries": entries})


@mcp.tool()
def read_file(path: str, max_bytes: int = 20000) -> dict:
    """读取文件内容（只读）。写后回读校验也用它。

    Args:
        path: 相对文件库根的路径，如 "/reports/2026-11-28-daily.md"
        max_bytes: 最多读取字节数
    """
    target, err = _resolve(path)
    if err:
        return fail(PATH_ESCAPE, err)
    if not target.exists() or not target.is_file():
        return fail(NOT_FOUND, f"文件不存在：{path}")

    data = target.read_bytes()
    truncated = len(data) > max_bytes
    text = data[:max_bytes].decode("utf-8", errors="replace")
    return ok(
        {
            "path": path,
            "size": len(data),
            "lines": text.count("\n") + (1 if text and not text.endswith("\n") else 0),
            "truncated": truncated,
            "content": text,
        }
    )


@mcp.tool()
def write_report(path: str, content: str, idempotency_key: str = "", trace_id: str = "") -> dict:
    """写报告文件（低风险，仅限 /reports；无需审批）。写完自动回读校验。

    Args:
        path: 目标路径，必须位于 /reports 下，如 "/reports/2026-11-28-daily.md"
        content: 文件内容（Markdown）
        idempotency_key: 幂等键，重复提交不重复写
        trace_id: 链路 id
    """
    if not content.strip():
        return fail(INVALID_ARG, "报告内容不能为空")

    target, err = _resolve(path)
    if err:
        return fail(PATH_ESCAPE, err)

    root = _root()
    try:
        rel = target.relative_to(root).as_posix()
    except ValueError:
        return fail(PATH_ESCAPE, f"路径越界：{path!r}")
    if not rel.startswith(REPORT_PREFIX + "/"):
        return fail(PATH_ESCAPE, f"只能写 /{REPORT_PREFIX}/ 下的文件，收到 {path!r}")

    payload = {"path": rel, "content": content}
    key = db.idem_key("files.write_report", payload, idempotency_key)

    with db.connect() as conn:
        cached = db.idem_get(conn, key)
        if cached is not None:
            return ok({**cached, "replayed": True})

        try:
            with db.tx(conn):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                _index(conn, target)

                # 回读校验：文件系统说的才算
                written = target.read_text(encoding="utf-8")
                size = target.stat().st_size
                lines = written.count("\n") + (1 if written and not written.endswith("\n") else 0)
                if written != content:
                    raise OSError("回读内容与写入内容不一致")

                result = {
                    "path": f"/{rel}",
                    "size": size,
                    "lines": lines,
                    "verified": True,
                }
                db.idem_put(conn, key, "files.write_report", payload, result)
        except OSError as exc:
            return fail(UPSTREAM_ERROR, f"写文件失败：{exc}", path=path)

    return ok({**result, "replayed": False})


if __name__ == "__main__":
    mcp.run()