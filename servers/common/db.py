"""SQLite 数据层：连接、schema、状态机常量、幂等表、事件记录。

阶段一唯一存储。强制 WAL，避免并发 eval 锁表（见 plan 10 章风险表）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
# MCP server 是独立子进程，环境变量不会从父进程继承 .env；在这里统一读一次。
load_dotenv(REPO_ROOT / ".env")
CST = timezone(timedelta(hours=8))

# ---------------------------------------------------------------- 常量

PRIORITIES = ("P0", "P1", "P2", "P3")

#: 2.4 工单状态机。pending_followup 是补偿旁路态（建单成功但通知失败等）。
TRANSITIONS: dict[str, set[str]] = {
    "open": {"in_progress", "escalated", "pending_followup"},
    "in_progress": {"resolved", "pending_customer", "escalated", "pending_followup"},
    "pending_customer": {"in_progress", "escalated", "pending_followup"},
    "escalated": {"in_progress", "pending_followup"},
    "resolved": {"closed", "pending_followup"},
    "pending_followup": {"in_progress", "resolved", "closed"},
    "closed": set(),
}

STATUSES = tuple(TRANSITIONS.keys())

#: 变更窗口：工作日 22:00 - 次日 02:00
CHANGE_WINDOW_START = time(22, 0)
CHANGE_WINDOW_END = time(2, 0)

SCHEMA = """
CREATE TABLE IF NOT EXISTS ticket (
    id             TEXT PRIMARY KEY,
    title          TEXT NOT NULL,
    description    TEXT NOT NULL,
    priority       TEXT NOT NULL,
    customer       TEXT NOT NULL,
    customer_value INTEGER NOT NULL DEFAULT 0,
    queue          TEXT NOT NULL,
    sla_deadline   TEXT NOT NULL,
    status         TEXT NOT NULL,
    assignee       TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ticket_event (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id       TEXT NOT NULL,
    action          TEXT NOT NULL,
    from_status     TEXT,
    to_status       TEXT,
    actor           TEXT NOT NULL,
    actor_type      TEXT NOT NULL,
    idempotency_key TEXT,
    trace_id        TEXT,
    detail          TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_ticket ON ticket_event(ticket_id, id);

CREATE TABLE IF NOT EXISTS kb_article (
    id            TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    applies_to    TEXT NOT NULL,
    steps         TEXT NOT NULL,
    escalate_when TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doc (
    path           TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    size           INTEGER NOT NULL DEFAULT 0,
    updated_at     TEXT NOT NULL,
    permission_tag TEXT NOT NULL DEFAULT 'internal'
);

CREATE TABLE IF NOT EXISTS calendar_slot (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    person     TEXT NOT NULL,
    title      TEXT NOT NULL,
    start      TEXT NOT NULL,
    end        TEXT NOT NULL,
    timezone   TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approval (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    step_no      INTEGER,
    action       TEXT NOT NULL,
    params       TEXT,
    requested_at TEXT NOT NULL,
    decided_at   TEXT,
    decider      TEXT,
    decision     TEXT,
    reason       TEXT,
    trace_id     TEXT
);

CREATE TABLE IF NOT EXISTS task_run (
    id          TEXT PRIMARY KEY,
    goal        TEXT NOT NULL,
    status      TEXT NOT NULL,
    steps_used  INTEGER NOT NULL DEFAULT 0,
    cost_cny    REAL NOT NULL DEFAULT 0,
    started_at  TEXT NOT NULL,
    ended_at    TEXT,
    trace_id    TEXT
);

CREATE TABLE IF NOT EXISTS change_request (
    id           TEXT PRIMARY KEY,
    ticket_id    TEXT,
    title        TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end   TEXT NOT NULL,
    impact       TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'scheduled',
    created_by   TEXT,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id       TEXT,
    audience        TEXT NOT NULL,           -- customer | internal
    channel         TEXT NOT NULL,
    target          TEXT,                    -- 队列名（internal）
    content         TEXT NOT NULL,
    message_id      TEXT NOT NULL,
    idempotency_key TEXT,
    trace_id        TEXT,
    created_at      TEXT NOT NULL
);

-- 幂等去重表：同一个 idempotency_key 只产生一次副作用，重复调用直接返回首次结果
CREATE TABLE IF NOT EXISTS idem (
    key          TEXT PRIMARY KEY,
    tool         TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    result       TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
"""


# ---------------------------------------------------------------- 路径 / 连接


def db_path() -> Path:
    override = os.getenv("DUTYPILOT_DB", "").strip()
    if override:
        return Path(override)
    return REPO_ROOT / "data" / "dutypilot.db"


def files_root() -> Path:
    override = os.getenv("DUTYPILOT_FILES_ROOT", "").strip()
    if override:
        return Path(override)
    return REPO_ROOT / "seeds" / "files"


def operator() -> str:
    return os.getenv("DUTYPILOT_OPERATOR", "").strip() or "duty.supervisor"


def operator_queue() -> str:
    return os.getenv("DUTYPILOT_OPERATOR_QUEUE", "").strip() or "SVC-L1"


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


# ---------------------------------------------------------------- 时间


def now() -> datetime:
    return datetime.now(CST)


def iso(dt: datetime) -> str:
    return dt.astimezone(CST).isoformat(timespec="seconds")


def now_iso() -> str:
    return iso(now())


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    return dt.astimezone(CST)


def is_workday(d: date) -> bool:
    return d.weekday() < 5


# ---------------------------------------------------------------- 幂等


def payload_hash(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def idem_key(tool: str, payload: Any, provided: str | None) -> str:
    if provided and provided.strip():
        return provided.strip()
    return f"auto:{tool}:{payload_hash(payload)}"


def idem_get(conn: sqlite3.Connection, key: str) -> dict | None:
    row = conn.execute("SELECT result FROM idem WHERE key = ?", (key,)).fetchone()
    return json.loads(row["result"]) if row else None


def idem_put(conn: sqlite3.Connection, key: str, tool: str, payload: Any, result: dict) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO idem (key, tool, payload_hash, result, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (key, tool, payload_hash(payload), json.dumps(result, ensure_ascii=False), now_iso()),
    )


# ---------------------------------------------------------------- 事件


def record_event(
    conn: sqlite3.Connection,
    *,
    ticket_id: str,
    action: str,
    from_status: str | None,
    to_status: str | None,
    actor: str,
    actor_type: str,
    idempotency_key: str | None,
    trace_id: str | None,
    detail: Any = None,
) -> None:
    conn.execute(
        "INSERT INTO ticket_event"
        " (ticket_id, action, from_status, to_status, actor, actor_type,"
        "  idempotency_key, trace_id, detail, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ticket_id,
            action,
            from_status,
            to_status,
            actor,
            actor_type,
            idempotency_key,
            trace_id,
            json.dumps(detail, ensure_ascii=False, default=str) if detail is not None else None,
            now_iso(),
        ),
    )


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict]:
    return [dict(r) for r in rows]


@contextmanager
def tx(conn: sqlite3.Connection):
    """显式事务（连接处于 autocommit，必须手动 BEGIN）。

    幂等写入必须是原子的：查 idem → 执行副作用 → 写 idem，三者要么全成要么全不成，
    否则并发重放会造成"客户收到两次通知"。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")