"""Worker 凭据（DHHC-1）与 generation 墓碑。"""

from .models import Credential
from .tx import tx


def _row(row) -> Credential:
    return {
        "worker_id": row["worker_id"],
        "secret": row["secret"],
        "secret_hash": row["secret_hash"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "rotated_at": row["rotated_at"],
        "generation": row["generation"],
    }


def load(conn=None) -> dict:
    """返回 {"credentials": {worker_id: {...}}, "generations": {worker_id: int}}。"""
    with tx(conn) as c:
        rows = c.execute("SELECT * FROM credentials").fetchall()
        gens = c.execute("SELECT * FROM credential_generations").fetchall()
    return {
        "credentials": {row["worker_id"]: _row(row) for row in rows},
        "generations": {row["worker_id"]: row["generation"] for row in gens},
    }


def get(worker_id: str, conn=None) -> Credential | None:
    with tx(conn) as c:
        row = c.execute("SELECT * FROM credentials WHERE worker_id=?", (worker_id,)).fetchone()
    return _row(row) if row is not None else None


def generation(worker_id: str, conn=None) -> int | None:
    with tx(conn) as c:
        row = c.execute(
            "SELECT generation FROM credential_generations WHERE worker_id=?", (worker_id,)
        ).fetchone()
    return row["generation"] if row is not None else None


def upsert(worker_id: str, credential: Credential, conn=None) -> None:
    with tx(conn) as c:
        _upsert(c, worker_id, credential)


def _upsert(c, worker_id: str, credential: Credential) -> None:
    c.execute(
        "INSERT INTO credentials(worker_id, secret, secret_hash, created_at, updated_at, rotated_at, generation) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(worker_id) DO UPDATE SET secret=excluded.secret, "
        "secret_hash=excluded.secret_hash, created_at=excluded.created_at, "
        "updated_at=excluded.updated_at, rotated_at=excluded.rotated_at, "
        "generation=excluded.generation",
        (
            worker_id,
            credential["secret"],
            credential["secret_hash"],
            credential["created_at"],
            credential["updated_at"],
            credential.get("rotated_at"),
            int(credential["generation"]),
        ),
    )


def set_generation(worker_id: str, generation: int, conn=None) -> None:
    with tx(conn) as c:
        c.execute(
            "INSERT INTO credential_generations(worker_id, generation) VALUES (?, ?) "
            "ON CONFLICT(worker_id) DO UPDATE SET generation=excluded.generation",
            (worker_id, int(generation)),
        )


def delete(worker_id: str, conn=None) -> None:
    """删除凭据本体；generation 墓碑保留（防迟到 push 复活）。"""
    with tx(conn) as c:
        c.execute("DELETE FROM credentials WHERE worker_id=?", (worker_id,))


def save(data: dict, conn=None) -> None:
    with tx(conn) as c:
        creds = data.get("credentials", {})
        generations = data.get("generations", {})
        for worker_id, credential in creds.items():
            _upsert(c, worker_id, {
                **credential,
                "generation": credential.get("generation") or generations.get(worker_id, 0),
            })
        ids = list(creds)
        if ids:
            placeholders = ",".join("?" for _ in ids)
            c.execute(f"DELETE FROM credentials WHERE worker_id NOT IN ({placeholders})", ids)
        else:
            c.execute("DELETE FROM credentials")
        for worker_id, generation in data.get("generations", {}).items():
            c.execute(
                "INSERT INTO credential_generations(worker_id, generation) VALUES (?, ?) "
                "ON CONFLICT(worker_id) DO UPDATE SET generation=excluded.generation",
                (worker_id, int(generation)),
            )
