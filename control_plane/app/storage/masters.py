"""母盘标签台账：agent_id → 母盘名 → {os, os_version, remark}。"""

from .models import MasterTag
from .tx import tx


def load(conn=None) -> dict[str, dict[str, MasterTag]]:
    with tx(conn) as c:
        rows = c.execute("SELECT * FROM masters ORDER BY agent_id, name").fetchall()
    data: dict[str, dict[str, dict]] = {}
    for row in rows:
        data.setdefault(row["agent_id"], {})[row["name"]] = {
            "os": row["os"],
            "os_version": row["os_version"],
            "remark": row["remark"],
        }
    return data


def set_tags(agent_id: str, tags: dict[str, dict], conn=None) -> None:
    """整组替换某 Agent 的母盘标签。"""
    with tx(conn) as c:
        c.execute("DELETE FROM masters WHERE agent_id=?", (agent_id,))
        for name, tag in tags.items():
            c.execute(
                "INSERT INTO masters(agent_id, name, os, os_version, remark) VALUES (?, ?, ?, ?, ?)",
                (agent_id, name, tag.get("os", ""), tag.get("os_version", ""),
                 tag.get("remark", "")),
            )


def delete_agent(agent_id: str, conn=None) -> None:
    with tx(conn) as c:
        c.execute("DELETE FROM masters WHERE agent_id=?", (agent_id,))


def save(data: dict[str, dict[str, dict]], conn=None) -> None:
    with tx(conn) as c:
        c.execute("DELETE FROM masters")
        for agent_id, tags in data.items():
            for name, tag in tags.items():
                c.execute(
                    "INSERT INTO masters(agent_id, name, os, os_version, remark) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (agent_id, name, tag.get("os", ""), tag.get("os_version", ""),
                     tag.get("remark", "")),
                )
