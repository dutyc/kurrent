"""运行时设置（kv_settings）：key → JSON 值。"""

import json
from typing import Any

from .tx import tx


def get(key: str, default: Any = None, conn=None) -> Any:
    with tx(conn) as c:
        row = c.execute("SELECT value FROM kv_settings WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row is not None else default


def set(key: str, value: Any, conn=None) -> Any:  # noqa: A001
    payload = json.dumps(value, ensure_ascii=False)
    with tx(conn) as c:
        c.execute(
            "INSERT INTO kv_settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, payload),
        )
    return value
