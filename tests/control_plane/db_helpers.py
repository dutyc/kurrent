"""测试侧只读辅助：把 SQLite 审计行按旧 jsonl 形态重建成断言用文本。"""

import json
import sqlite3

from control_plane.app.core.config import settings
from control_plane.app.storage import credentials as credentials_repo
from control_plane.app.storage import pushes as pushes_repo


def query(sql: str, *, db_path: str | None = None) -> list[dict]:
    conn = sqlite3.connect(db_path or settings.db_file)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql)]
    finally:
        conn.close()


def audit_query(sql: str) -> list[dict]:
    return query(sql, db_path=str(settings.audit_db_file))


def operations_text() -> str:
    """运营审计按旧 jsonl 行形态重建：id/ts/op/status/mac/actor + payload。"""
    lines: list[str] = []
    for row in query("SELECT * FROM operations ORDER BY id"):
        entry = {"id": row["id"], "ts": row["ts"], "op": row["op"], "status": row["status"]}
        if row["mac"]:
            entry["mac"] = row["mac"]
        if row["actor"]:
            entry["actor"] = row["actor"]
        entry.update(json.loads(row["payload"] or "{}"))
        lines.append(json.dumps(entry, ensure_ascii=False))
    return "\n".join(lines)


def credentials_doc() -> dict:
    return credentials_repo.load()


def credentials_save(doc: dict) -> None:
    credentials_repo.save(doc)


def pushes_doc() -> dict:
    return pushes_repo.load()


def audit_text() -> str:
    """认证审计按旧 jsonl 行形态重建。"""
    lines: list[str] = []
    for row in audit_query("SELECT * FROM auth_audit ORDER BY id"):
        entry = {
            "ts": row["ts"], "event": row["event"],
            "principal_class": row["principal_class"], "principal": row["principal"],
            "issuer": row["issuer"], "serial": row["serial"],
            "fingerprint_sha256": row["fingerprint_sha256"], "route": row["route"],
            "decision": row["decision"], "reason": row["reason"],
            "request_id": row["request_id"], "client_ip": row["client_ip"],
        }
        entry.update(json.loads(row["payload"] or "{}"))
        lines.append(json.dumps(entry, ensure_ascii=False))
    return "\n".join(lines)
