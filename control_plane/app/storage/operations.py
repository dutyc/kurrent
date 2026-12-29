"""操作审计（运营查询语义）：asc 按 id 升序，desc 取最新一页；过滤先于 limit。"""

import contextvars
import datetime as _dt
import json

from . import retention
from .tx import tx

_CATEGORY_EXPR = """CASE
    WHEN (CASE WHEN json_valid(payload) THEN TRIM(COALESCE(json_extract(payload, '$.worker_id'), '')) ELSE '' END) != '' THEN 'worker'
    WHEN (CASE WHEN json_valid(payload) THEN TRIM(COALESCE(json_extract(payload, '$.agent'), '')) ELSE '' END) != ''
      OR COALESCE(agent_id, '') != '' THEN 'agent'
    ELSE 'other' END"""

# 当前请求身份（认证器链写入）：record 自动附加 actor，无认证上下文记空。
current_actor: contextvars.ContextVar[str] = contextvars.ContextVar("hexchora_actor", default="")


def record(op: str, status: str, conn=None, **extra) -> dict:
    """追加一条操作记录；传入 conn 时并入调用方事务。"""
    actor = extra.pop("actor", None) or current_actor.get() or None
    mac = extra.pop("mac", None)
    operation_id = extra.pop("operation_id", None)
    agent_id = extra.pop("agent_id", None)
    resource_kind = extra.pop("resource_kind", None)
    resource_id = extra.pop("resource_id", None)
    entry = {
        "id": 0,
        "ts": _dt.datetime.now().astimezone().isoformat(),
        "op": op,
        "status": status,
    }
    if actor:
        entry["actor"] = actor
    if mac is not None:
        entry["mac"] = mac
    if operation_id:
        entry["operation_id"] = operation_id
    if agent_id:
        entry["agent_id"] = agent_id
    if resource_kind:
        entry["resource_kind"] = resource_kind
    if resource_id:
        entry["resource_id"] = resource_id
    entry.update(extra)
    with tx(conn) as c:
        cursor = c.execute(
            "INSERT INTO operations(ts, op, status, mac, actor, payload, "
            "operation_id, agent_id, resource_kind, resource_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entry["ts"],
                op,
                status,
                mac,
                actor,
                json.dumps(extra, ensure_ascii=False, sort_keys=True),
                operation_id,
                agent_id,
                resource_kind,
                resource_id,
            ),
        )
        entry["id"] = int(cursor.lastrowid)
    if conn is None:
        retention.note_insert()
    return entry


def _entry(row) -> dict:
    entry = {"id": row["id"], "ts": row["ts"], "op": row["op"], "status": row["status"]}
    if row["actor"]:
        entry["actor"] = row["actor"]
    if row["mac"] is not None:
        entry["mac"] = row["mac"]
    for col in ("operation_id", "agent_id", "resource_kind", "resource_id"):
        if row[col]:
            entry[col] = row[col]
    payload = json.loads(row["payload"]) if row["payload"] else {}
    entry.update(payload)
    return entry


def read(since: int = 0, limit: int = 1000, desc: bool = False,
         mac: str | None = None, op: str | None = None, conn=None,
         operation_id: str | None = None, agent_id: str | None = None,
         resource_kind: str | None = None, resource_id: str | None = None,
         actor: str | None = None, status: str | None = None,
         before: int | None = None, q: str | None = None,
         category: str | None = None) -> dict:
    where = ["id > ?"]
    args: list = [since]
    if before is not None:
        where.append("id < ?")
        args.append(before)
    for col, value in (
        ("mac", mac), ("op", op), ("operation_id", operation_id),
        ("agent_id", agent_id), ("resource_kind", resource_kind),
        ("resource_id", resource_id), ("actor", actor), ("status", status),
    ):
        if value is not None:
            where.append(f"{col} = ?")
            args.append(value)
    if category is not None:
        if category not in {"worker", "agent", "other"}:
            raise ValueError(f"invalid operation category: {category}")
        where.append(f"({_CATEGORY_EXPR}) = ?")
        args.append(category)
    needle = (q or "").strip().lower()
    if needle:
        search_cols = ("op", "status", "mac", "actor", "payload", "operation_id",
                       "agent_id", "resource_kind", "resource_id")
        where.append("(" + " OR ".join(
            f"instr(lower(COALESCE({col}, '')), ?) > 0" for col in search_cols) + ")")
        args.extend([needle] * len(search_cols))
    clause = " AND ".join(where)
    with tx(conn) as c:
        if desc:
            rows = c.execute(
                f"SELECT * FROM operations WHERE {clause} ORDER BY id DESC LIMIT ?",
                (*args, limit),
            ).fetchall()
            entries = [_entry(row) for row in rows]
        else:
            rows = c.execute(
                f"SELECT * FROM operations WHERE {clause} ORDER BY id LIMIT ?",
                (*args, limit),
            ).fetchall()
            entries = [_entry(row) for row in rows]
    if not entries:
        return {"next_cursor": since, "entries": entries}
    return {"next_cursor": entries[0]["id"] if desc else entries[-1]["id"], "entries": entries}
