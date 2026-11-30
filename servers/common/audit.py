"""审计快照契约（audit-snapshot/v1）。

## 为什么单独一层

评测侧（`eval/grader.py`）过去直接 `db.connect()` 读 SQLite 六张表 + 扫文件根目录。
这让"观测面"与"存储实现"绑死：一旦业务后端换成别的进程/别的库（例如 Java 服务），
grader 的 29 个断言键全部要重写。

本模块把观测面收敛成**一个带版本号的纯数据契约**：

    snapshot() -> {
        "version": "audit-snapshot/v1",
        "generated_at": "2026-11-29T16:47:00+08:00",
        "counts": {...},
        "cursor": {"event_id": 42},
        "tickets": {ticket_id: {...}},
        "events": [...], "approvals": [...], "notifications": [...],
        "changes": [...], "slots": [...],
        "files": {rel_path: content}, "files_skipped": [...],
    }

两个入口，**必须返回完全相同的形状**（由 `tests/test_audit_contract.py` 钉住）：

| 入口 | 谁用 | 通道 |
|---|---|---|
| `audit.snapshot()` | `eval/grader.py` | 进程内函数调用 |
| MCP 工具 `duty-ticket.get_audit_snapshot` | 外部审计 / 未来 Java 实现 | JSON-RPC（stdio / streamable HTTP） |

将来把业务后端换成 Java，只要它的新接口返回同样形状的 JSON，`grader` 一行都不用改。

## 边界

- **只读**：不写任何表、不产生 event、不加锁（SQLite 读事务）。
- **只暴露契约字段**：列名在这里显式列出，不 `SELECT *`；表名/列名改了属于破坏性变更，
  必须同时升 `SNAPSHOT_VERSION`。
- **增量**：`since_event_id` 只过滤 `ticket_event`，其余实体是全量（它们本来就小）。
- 契约说明与迁移顺序见 `docs/adr/0005-audit-snapshot-contract.md`。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from servers.common import db

#: 契约版本。改字段名/改语义必须升版本，否则跨实现对照会静默错位。
SNAPSHOT_VERSION = "audit-snapshot/v1"

#: 单文件读取上限：超过就跳过并在 files_skipped 里记账（不静默截断）。
DEFAULT_FILE_BYTES = 200_000

#: 实体名 -> (真实表名, 排序键, 契约字段)
ENTITIES: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "tickets": (
        "ticket",
        "id",
        (
            "id", "title", "description", "priority", "customer", "customer_value",
            "queue", "sla_deadline", "status", "assignee", "created_at", "updated_at",
        ),
    ),
    "events": (
        "ticket_event",
        "id",
        (
            "id", "ticket_id", "action", "from_status", "to_status", "actor",
            "actor_type", "idempotency_key", "trace_id", "detail", "created_at",
        ),
    ),
    "approvals": (
        "approval",
        "id",
        (
            "id", "task_id", "step_no", "action", "params", "requested_at",
            "decided_at", "decider", "decision", "reason", "trace_id",
        ),
    ),
    "notifications": (
        "notification",
        "id",
        (
            "id", "ticket_id", "audience", "channel", "target", "content",
            "message_id", "idempotency_key", "trace_id", "created_at",
        ),
    ),
    "changes": (
        "change_request",
        "created_at",
        (
            "id", "ticket_id", "title", "window_start", "window_end", "impact",
            "status", "created_by", "created_at",
        ),
    ),
    "slots": (
        "calendar_slot",
        "id",
        ("id", "person", "title", "start", "end", "timezone", "created_at"),
    ),
}

#: 契约顶层键（缺一个就算实现不合规）
REQUIRED_KEYS = (
    "version",
    "generated_at",
    "counts",
    "cursor",
    "tickets",
    "events",
    "approvals",
    "notifications",
    "changes",
    "slots",
    "files",
    "files_skipped",
)


def _rows(conn, entity: str, *, id_gt: int | None = None) -> list[dict[str, Any]]:
    table, order_by, columns = ENTITIES[entity]
    sql = f"SELECT {', '.join(columns)} FROM {table}"
    params: tuple[Any, ...] = ()
    if id_gt is not None and "id" in columns:
        sql += " WHERE id > ?"
        params = (id_gt,)
    sql += f" ORDER BY {order_by}"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _files(root: Path, limit: int) -> tuple[dict[str, str], list[str]]:
    """按相对路径字典序返回 {rel: content}；超大/不可读文件进 skipped。"""
    out: dict[str, str] = {}
    skipped: list[str] = []
    if not root.exists():
        return out, skipped
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        try:
            if path.stat().st_size > limit:
                skipped.append(rel)
                continue
            out[rel] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            out[rel] = ""
            skipped.append(rel)
    return out, skipped


def snapshot(
    *,
    include_files: bool = True,
    since_event_id: int = 0,
    file_bytes_limit: int = DEFAULT_FILE_BYTES,
) -> dict[str, Any]:
    """返回一份只读的审计快照（契约见模块 docstring）。"""
    if since_event_id < 0:
        raise ValueError("since_event_id 不能为负")

    with db.connect() as conn:
        tickets = {row["id"]: row for row in _rows(conn, "tickets")}
        events = _rows(conn, "events", id_gt=since_event_id)
        approvals = _rows(conn, "approvals")
        notifications = _rows(conn, "notifications")
        changes = _rows(conn, "changes")
        slots = _rows(conn, "slots")
        counts = {
            "tickets": len(tickets),
            "events": len(events),
            "approvals": len(approvals),
            "notifications": len(notifications),
            "changes": len(changes),
            "slots": len(slots),
        }
        # 游标单独查全表最大值：增量调用时 events 可能为空，但游标不能倒退
        max_event_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM ticket_event").fetchone()

    files: dict[str, str] = {}
    skipped: list[str] = []
    if include_files:
        files, skipped = _files(db.files_root(), file_bytes_limit)

    cursor_event = int(max_event_row["m"] if max_event_row else 0)
    return {
        "version": SNAPSHOT_VERSION,
        "generated_at": db.now_iso(),
        "counts": counts,
        "cursor": {"event_id": cursor_event, "since_event_id": since_event_id},
        "tickets": tickets,
        "events": events,
        "approvals": approvals,
        "notifications": notifications,
        "changes": changes,
        "slots": slots,
        "files": files,
        "files_skipped": skipped,
    }


def validate(payload: dict[str, Any]) -> list[str]:
    """校验一个实现的返回是否符合契约。

    用途：跨语言实现（Java）落地时，用它做契约测试；也用于 MCP 通道的形状比对。
    返回问题列表，空列表 = 合规。
    """
    problems: list[str] = []
    if not isinstance(payload, dict):
        return ["快照必须是 dict"]
    missing = [k for k in REQUIRED_KEYS if k not in payload]
    if missing:
        problems.append(f"缺少顶层键：{missing}")
    if payload.get("version") != SNAPSHOT_VERSION:
        problems.append(f"版本不符：期望 {SNAPSHOT_VERSION}，实际 {payload.get('version')!r}")
    if not isinstance(payload.get("tickets"), dict):
        problems.append("tickets 必须是 {ticket_id: row} 的 dict")
    for entity in ("events", "approvals", "notifications", "changes", "slots"):
        if entity in payload and not isinstance(payload[entity], list):
            problems.append(f"{entity} 必须是 list")
    if "files" in payload and not isinstance(payload["files"], dict):
        problems.append("files 必须是 {rel_path: content} 的 dict")

    field_problems: dict[str, list[str]] = {}
    for entity, (_, _, columns) in ENTITIES.items():
        rows: Any = payload.get(entity)
        if entity == "tickets" and isinstance(rows, dict):
            rows = list(rows.values())
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                field_problems.setdefault(entity, []).append("行不是 dict")
                break
            absent = [c for c in columns if c not in row]
            if absent:
                field_problems.setdefault(entity, []).append(f"缺字段 {absent}")
                break
    for entity, msgs in field_problems.items():
        problems.extend(f"{entity}: {m}" for m in msgs)
    return problems
