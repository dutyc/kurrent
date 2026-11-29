"""Worker 台账。"""

import json

from .models import Worker
from .tx import tx


def _row(row) -> dict:
    return {
        "hostname": row["hostname"],
        "arch": row["arch"],
        "state": row["state"],
        "cd": row["cd"],
        "disks": json.loads(row["disks"]),
        "boot": json.loads(row["boot"]),
        "default_disk": row["default_disk"],
        "menu_default": row["menu_default"],
    }


def load(conn=None) -> dict[str, Worker]:
    with tx(conn) as c:
        rows = c.execute("SELECT * FROM workers").fetchall()
    return {row["id"]: _row(row) for row in rows}


def get(worker_id: str, conn=None) -> Worker | None:
    with tx(conn) as c:
        row = c.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
    return _row(row) if row is not None else None


def upsert(worker_id: str, worker: Worker, conn=None) -> None:
    with tx(conn) as c:
        _upsert(c, worker_id, worker)


def _upsert(c, worker_id: str, worker: Worker) -> None:
    c.execute(
        "INSERT INTO workers(id, hostname, arch, state, cd, disks, boot, default_disk, menu_default) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET hostname=excluded.hostname, arch=excluded.arch, "
        "state=excluded.state, cd=excluded.cd, disks=excluded.disks, boot=excluded.boot, "
        "default_disk=excluded.default_disk, menu_default=excluded.menu_default",
        (
            worker_id,
            worker.get("hostname", ""),
            worker.get("arch", ""),
            worker.get("state", ""),
            worker.get("cd", ""),
            json.dumps(worker.get("disks", []), ensure_ascii=False),
            json.dumps(worker.get("boot", {}), ensure_ascii=False),
            worker.get("default_disk"),
            worker.get("menu_default"),
        ),
    )


def delete(worker_id: str, conn=None) -> None:
    with tx(conn) as c:
        c.execute("DELETE FROM workers WHERE id=?", (worker_id,))


def save(data: dict[str, dict], conn=None) -> None:
    """整本同步（旧调用点的批量更新）：upsert 全部并删除缺失行。"""
    with tx(conn) as c:
        for worker_id, worker in data.items():
            _upsert(c, worker_id, worker)
        ids = list(data)
        if ids:
            placeholders = ",".join("?" for _ in ids)
            c.execute(f"DELETE FROM workers WHERE id NOT IN ({placeholders})", ids)
        else:
            c.execute("DELETE FROM workers")
