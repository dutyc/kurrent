"""存储节点 NVMe-oF 资源仓储（SQLite）。

资源以 (agent_id, kind, resource_id) 为主键；spec 为 JSON，owner 分 operator 与
system:<worker_id>；deleted=1 为删除墓碑，待节点确认实际消失后由协调器清理。
"""

import datetime as _dt
import json
from typing import Any, TypedDict

from .tx import tx


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


class StorageResource(TypedDict):
    agent_id: str
    kind: str
    resource_id: str
    spec: dict
    owner_kind: str
    owner_ref: str
    generation: int
    deleted: bool
    created_at: str
    updated_at: str


def _row(row) -> StorageResource:
    return {
        "agent_id": row["agent_id"],
        "kind": row["kind"],
        "resource_id": row["resource_id"],
        "spec": json.loads(row["spec"]) if row["spec"] else {},
        "owner_kind": row["owner_kind"],
        "owner_ref": row["owner_ref"],
        "generation": int(row["generation"]),
        "deleted": bool(row["deleted"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_resources(agent_id: str | None = None, kind: str | None = None,
                   include_deleted: bool = True, conn=None) -> list[StorageResource]:
    where, args = [], []
    if agent_id is not None:
        where.append("agent_id = ?")
        args.append(agent_id)
    if kind is not None:
        where.append("kind = ?")
        args.append(kind)
    if not include_deleted:
        where.append("deleted = 0")
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    with tx(conn) as c:
        rows = c.execute(
            f"SELECT * FROM storage_resources {clause} "
            "ORDER BY agent_id, kind, resource_id", args).fetchall()
    return [_row(r) for r in rows]


def get_resource(agent_id: str, kind: str, resource_id: str, conn=None) -> StorageResource | None:
    with tx(conn) as c:
        row = c.execute(
            "SELECT * FROM storage_resources WHERE agent_id=? AND kind=? AND resource_id=?",
            (agent_id, kind, resource_id)).fetchone()
    return _row(row) if row else None


def upsert_resource(agent_id: str, kind: str, resource_id: str, spec: dict,
                    owner_kind: str = "operator", owner_ref: str = "",
                    deleted: bool = False, conn=None) -> StorageResource:
    now = _now()
    with tx(conn) as c:
        existing = c.execute(
            "SELECT * FROM storage_resources WHERE agent_id=? AND kind=? AND resource_id=?",
            (agent_id, kind, resource_id)).fetchone()
        if existing:
            gen = int(existing["generation"]) + 1
            c.execute(
                "UPDATE storage_resources SET spec=?, owner_kind=?, owner_ref=?, "
                "generation=?, deleted=?, updated_at=? "
                "WHERE agent_id=? AND kind=? AND resource_id=?",
                (json.dumps(spec, ensure_ascii=False, sort_keys=True), owner_kind,
                 owner_ref, gen, int(deleted), now, agent_id, kind, resource_id))
        else:
            gen = 1
            c.execute(
                "INSERT INTO storage_resources(agent_id, kind, resource_id, spec, "
                "owner_kind, owner_ref, generation, deleted, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (agent_id, kind, resource_id,
                 json.dumps(spec, ensure_ascii=False, sort_keys=True),
                 owner_kind, owner_ref, gen, int(deleted), now, now))
        row = c.execute(
            "SELECT * FROM storage_resources WHERE agent_id=? AND kind=? AND resource_id=?",
            (agent_id, kind, resource_id)).fetchone()
    return _row(row)


def set_deleted(agent_id: str, kind: str, resource_id: str, conn=None) -> None:
    now = _now()
    with tx(conn) as c:
        c.execute(
            "UPDATE storage_resources SET deleted=1, generation=generation+1, updated_at=? "
            "WHERE agent_id=? AND kind=? AND resource_id=?",
            (now, agent_id, kind, resource_id))


def delete_resource(agent_id: str, kind: str, resource_id: str, conn=None) -> None:
    with tx(conn) as c:
        c.execute(
            "DELETE FROM storage_resources WHERE agent_id=? AND kind=? AND resource_id=?",
            (agent_id, kind, resource_id))

def delete_resource_if_tombstone(agent_id: str, kind: str, resource_id: str,
                                 generation: int, *, delete_host_credential: bool = False,
                                 conn=None) -> bool:
    """仅当行仍处于同一代墓碑状态时删除；并发复活后条件不满足返回 False。"""
    with tx(conn) as c:
        row = c.execute(
            "SELECT generation, deleted, spec FROM storage_resources "
            "WHERE agent_id=? AND kind=? AND resource_id=?",
            (agent_id, kind, resource_id)).fetchone()
        if not row or not row["deleted"] or int(row["generation"]) != int(generation):
            return False
        cur = c.execute(
            "DELETE FROM storage_resources WHERE agent_id=? AND kind=? AND resource_id=? "
            "AND deleted=1 AND generation=?",
            (agent_id, kind, resource_id, int(generation)))
        if cur.rowcount != 1:
            return False
        if delete_host_credential:
            try:
                spec = json.loads(row["spec"] or "{}")
            except ValueError:
                spec = {}
            if isinstance(spec, dict) and spec.get("credential_source", "local") == "local":
                c.execute(
                    "DELETE FROM storage_host_credentials WHERE agent_id=? AND hostnqn=?",
                    (agent_id, resource_id))
        return True




def bump_desired_revision(agent_id: str, conn=None) -> int:
    now = _now()
    with tx(conn) as c:
        row = c.execute(
            "SELECT desired_revision FROM storage_node_state WHERE agent_id=?",
            (agent_id,)).fetchone()
        rev = int(row["desired_revision"]) + 1 if row else 1
        if row:
            c.execute(
                "UPDATE storage_node_state SET desired_revision=?, updated_at=? WHERE agent_id=?",
                (rev, now, agent_id))
        else:
            c.execute(
                "INSERT INTO storage_node_state(agent_id, desired_revision, updated_at) "
                "VALUES (?, ?, ?)", (agent_id, rev, now))
    return rev


def get_node_state(agent_id: str | None = None, conn=None) -> dict | list[dict]:
    with tx(conn) as c:
        if agent_id is not None:
            row = c.execute(
                "SELECT * FROM storage_node_state WHERE agent_id=?", (agent_id,)).fetchone()
            return _node_row(row) if row else {}
        rows = c.execute("SELECT * FROM storage_node_state ORDER BY agent_id").fetchall()
    return [_node_row(r) for r in rows]


def _node_row(row) -> dict:
    return {
        "agent_id": row["agent_id"],
        "desired_revision": int(row["desired_revision"]),
        "observed_revision": int(row["observed_revision"]),
        "observed": json.loads(row["observed"]) if row["observed"] else {},
        "observed_at": row["observed_at"],
        "last_sync_at": row["last_sync_at"],
        "next_retry_at": row["next_retry_at"],
        "retry_count": int(row["retry_count"]),
        "last_error": row["last_error"],
        "last_operation_id": row["last_operation_id"],
        "reachable": bool(row["reachable"]),
        "updated_at": row["updated_at"],
    }


def upsert_node_state(agent_id: str, conn=None, **fields) -> dict:
    allowed = {
        "desired_revision", "observed_revision", "observed", "observed_at",
        "last_sync_at", "next_retry_at", "retry_count", "last_error",
        "last_operation_id", "reachable",
    }
    values: dict[str, Any] = {}
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "observed":
            v = json.dumps(v or {}, ensure_ascii=False, sort_keys=True)
        elif k == "reachable":
            v = int(bool(v))
        values[k] = v
    values["updated_at"] = _now()
    with tx(conn) as c:
        exists = c.execute(
            "SELECT 1 FROM storage_node_state WHERE agent_id=?", (agent_id,)).fetchone()
        if exists:
            sets = ", ".join(f"{k}=?" for k in values)
            c.execute(f"UPDATE storage_node_state SET {sets} WHERE agent_id=?",
                      (*values.values(), agent_id))
        else:
            cols = ", ".join(["agent_id", *values.keys()])
            marks = ", ".join(["?"] * (len(values) + 1))
            c.execute(f"INSERT INTO storage_node_state({cols}) VALUES ({marks})",
                      (agent_id, *values.values()))
        row = c.execute(
            "SELECT * FROM storage_node_state WHERE agent_id=?", (agent_id,)).fetchone()
    return _node_row(row)


def get_host_credential(agent_id: str, hostnqn: str, conn=None) -> dict | None:
    with tx(conn) as c:
        row = c.execute(
            "SELECT * FROM storage_host_credentials WHERE agent_id=? AND hostnqn=?",
            (agent_id, hostnqn)).fetchone()
    return dict(row) if row else None


def upsert_host_credential(agent_id: str, hostnqn: str, secret: str, *,
                           conn=None) -> dict:
    now = _now()
    with tx(conn) as c:
        row = c.execute(
            "SELECT generation FROM storage_host_credentials WHERE agent_id=? AND hostnqn=?",
            (agent_id, hostnqn)).fetchone()
        gen = int(row["generation"]) + 1 if row else 1
        if row:
            c.execute(
                "UPDATE storage_host_credentials SET secret=?, secret_hash=?, "
                "generation=?, updated_at=? WHERE agent_id=? AND hostnqn=?",
                (secret, _hash(secret), gen, now, agent_id, hostnqn))
        else:
            c.execute(
                "INSERT INTO storage_host_credentials(agent_id, hostnqn, secret, "
                "secret_hash, generation, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (agent_id, hostnqn, secret, _hash(secret), gen, now, now))
        row2 = c.execute(
            "SELECT * FROM storage_host_credentials WHERE agent_id=? AND hostnqn=?",
            (agent_id, hostnqn)).fetchone()
    return dict(row2)


def delete_host_credential(agent_id: str, hostnqn: str, conn=None) -> None:
    with tx(conn) as c:
        c.execute(
            "DELETE FROM storage_host_credentials WHERE agent_id=? AND hostnqn=?",
            (agent_id, hostnqn))


def _hash(secret: str) -> str:
    import hashlib
    return "sha256:" + hashlib.sha256(secret.encode("utf-8")).hexdigest()
