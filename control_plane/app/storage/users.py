"""管理用户目录：CN → 组。"""

import json

from .models import User
from .tx import tx


def load(conn=None) -> dict[str, User]:
    with tx(conn) as c:
        rows = c.execute("SELECT * FROM users").fetchall()
    return {row["cn"]: {"groups": json.loads(row["groups"])} for row in rows}


def get(cn: str, conn=None) -> User | None:
    with tx(conn) as c:
        row = c.execute("SELECT * FROM users WHERE cn=?", (cn,)).fetchone()
    return {"groups": json.loads(row["groups"])} if row is not None else None


def find_groups(cn: str, conn=None) -> list[str] | None:
    entry = get(cn, conn=conn)
    return list(entry["groups"]) if entry is not None else None


def upsert(cn: str, groups: list[str], conn=None) -> None:
    with tx(conn) as c:
        c.execute(
            "INSERT INTO users(cn, groups) VALUES (?, ?) "
            "ON CONFLICT(cn) DO UPDATE SET groups=excluded.groups",
            (cn, json.dumps(list(groups))),
        )


def ensure(cn: str, groups: list[str], conn=None) -> None:
    with tx(conn) as c:
        c.execute("INSERT OR IGNORE INTO users(cn, groups) VALUES (?, ?)",
                  (cn, json.dumps(list(groups))))


def delete(cn: str, conn=None) -> bool:
    with tx(conn) as c:
        cursor = c.execute("DELETE FROM users WHERE cn=?", (cn,))
        return cursor.rowcount > 0


def save(data: dict[str, dict], conn=None) -> None:
    with tx(conn) as c:
        for cn, entry in data.items():
            c.execute(
                "INSERT INTO users(cn, groups) VALUES (?, ?) "
                "ON CONFLICT(cn) DO UPDATE SET groups=excluded.groups",
                (cn, json.dumps(list(entry.get("groups") or []))),
            )
        names = list(data)
        if names:
            placeholders = ",".join("?" for _ in names)
            c.execute(f"DELETE FROM users WHERE cn NOT IN ({placeholders})", names)
        else:
            c.execute("DELETE FROM users")
