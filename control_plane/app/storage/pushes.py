"""凭据推送状态台账：期望（credentials）与观测（本表）对账。"""

from .models import CredentialPush
from .tx import tx


def _row(row) -> CredentialPush:
    return {
        "worker_id": row["worker_id"],
        "agent_id": row["agent_id"],
        "secret_hash": row["secret_hash"],
        "generation": row["generation"],
        "result": row["result"],
        "updated_at": row["updated_at"],
        "error": row["error"],
    }


def load(conn=None) -> dict:
    """返回 {"pushes": {"<worker_id>/<agent_id>": {...}}}。"""
    with tx(conn) as c:
        rows = c.execute("SELECT * FROM credential_pushes").fetchall()
    return {"pushes": {f"{row['worker_id']}/{row['agent_id']}": _row(row) for row in rows}}


def get(worker_id: str, agent_id: str, conn=None) -> CredentialPush | None:
    with tx(conn) as c:
        row = c.execute(
            "SELECT * FROM credential_pushes WHERE worker_id=? AND agent_id=?",
            (worker_id, agent_id),
        ).fetchone()
    return _row(row) if row is not None else None


def record(worker_id: str, agent_id: str, push: CredentialPush, conn=None) -> None:
    """按 generation 单调更新（迟到的小 generation 不覆盖）。"""
    with tx(conn) as c:
        _record(c, worker_id, agent_id, push)


def _record(c, worker_id: str, agent_id: str, push: CredentialPush) -> None:
    c.execute(
        "INSERT INTO credential_pushes(worker_id, agent_id, secret_hash, generation, result, updated_at, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(worker_id, agent_id) DO UPDATE SET secret_hash=excluded.secret_hash, "
        "generation=excluded.generation, result=excluded.result, updated_at=excluded.updated_at, "
        "error=excluded.error WHERE excluded.generation >= credential_pushes.generation",
        (
            worker_id,
            agent_id,
            push.get("secret_hash", ""),
            int(push["generation"]),
            push["result"],
            push["updated_at"],
            push.get("error", ""),
        ),
    )


def delete_worker(worker_id: str, conn=None) -> None:
    with tx(conn) as c:
        c.execute("DELETE FROM credential_pushes WHERE worker_id=?", (worker_id,))


def delete_pair(worker_id: str, agent_id: str, conn=None) -> None:
    with tx(conn) as c:
        c.execute(
            "DELETE FROM credential_pushes WHERE worker_id=? AND agent_id=?",
            (worker_id, agent_id),
        )


def save(data: dict, conn=None) -> None:
    with tx(conn) as c:
        pushes = data.get("pushes", {})
        for key, push in pushes.items():
            worker_id, agent_id = key.split("/", 1)
            _record(c, worker_id, agent_id, push)
        keys = list(pushes)
        if keys:
            c.execute("DELETE FROM credential_pushes WHERE (worker_id || '/' || agent_id) NOT IN (%s)"
                      % ",".join("?" for _ in keys), keys)
        else:
            c.execute("DELETE FROM credential_pushes")
