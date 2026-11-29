"""Agent 登记台账（SQLite agents 表）。"""

import json

from .models import Agent
from .tx import tx


def _row(row) -> dict:
    return {
        "base_url": row["base_url"],
        "role": {"disk": bool(row["role_disk"]), "cd": bool(row["role_cd"])},
        "storager_ip": row["storager_ip"],
        "tags": json.loads(row["tags"]),
        "enabled": bool(row["enabled"]),
        "remark": row["remark"],
    }


def load(conn=None) -> dict[str, Agent]:
    with tx(conn) as c:
        rows = c.execute("SELECT * FROM agents").fetchall()
    return {row["id"]: _row(row) for row in rows}


def get(agent_id: str, conn=None) -> Agent | None:
    with tx(conn) as c:
        row = c.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
    return _row(row) if row is not None else None


def upsert(agent_id: str, agent: Agent, conn=None) -> None:
    with tx(conn) as c:
        _upsert(c, agent_id, agent)


def _upsert(c, agent_id: str, agent: Agent) -> None:
    role = agent.get("role") or {}
    c.execute(
        "INSERT INTO agents(id, base_url, role_disk, role_cd, storager_ip, tags, enabled, remark) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET base_url=excluded.base_url, role_disk=excluded.role_disk, "
        "role_cd=excluded.role_cd, storager_ip=excluded.storager_ip, tags=excluded.tags, "
        "enabled=excluded.enabled, remark=excluded.remark",
        (
            agent_id,
            agent.get("base_url", ""),
            1 if role.get("disk") else 0,
            1 if role.get("cd") else 0,
            agent.get("storager_ip", ""),
            json.dumps(agent.get("tags", []), ensure_ascii=False),
            1 if agent.get("enabled", True) else 0,
            agent.get("remark", ""),
        ),
    )


def delete(agent_id: str, conn=None) -> None:
    with tx(conn) as c:
        c.execute("DELETE FROM agents WHERE id=?", (agent_id,))


def save(data: dict[str, dict], conn=None) -> None:
    with tx(conn) as c:
        for agent_id, agent in data.items():
            _upsert(c, agent_id, agent)
        ids = list(data)
        if ids:
            placeholders = ",".join("?" for _ in ids)
            c.execute(f"DELETE FROM agents WHERE id NOT IN ({placeholders})", ids)
        else:
            c.execute("DELETE FROM agents")
