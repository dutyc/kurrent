"""状态库结构：初始化幂等、文件权限、外键级联/解绑语义。"""

import sqlite3

from control_plane.app.core.config import settings
from control_plane.app.storage import db, devices, workers
import pytest
from pathlib import Path



@pytest.fixture(autouse=True)
def fresh_db():
    for path in (settings.db_file, Path(f"{settings.db_file}-wal"), Path(f"{settings.db_file}-shm")):
        path.unlink(missing_ok=True)
    db.initialize()


def test_initialize_is_idempotent_and_0600():
    db.initialize()
    db.initialize()
    assert oct(settings.db_file.stat().st_mode & 0o777) == "0o600"
    conn = sqlite3.connect(settings.db_file)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"workers", "devices", "agents", "credentials", "credential_pushes",
            "sessions", "users", "operations", "kv_settings"} <= tables
    assert "auth_audit" not in tables


def test_worker_delete_unbinds_device_and_cascades_credentials():
    db.initialize()
    workers.upsert("w-1", {"hostname": "w1", "arch": "x86_64", "state": "registered"})
    devices.upsert({"mac": "00:11:22:33:44:55", "state": "bound", "bound_worker_id": "w-1"})
    conn = sqlite3.connect(settings.db_file)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO credentials(worker_id, secret, secret_hash, created_at, updated_at, generation) "
            "VALUES ('w-1', 's', 'h', 't', 't', 0)"
        )
        conn.commit()
        conn.execute("DELETE FROM workers WHERE id='w-1'")
        conn.commit()
    finally:
        conn.close()
    device = devices.get("00:11:22:33:44:55")
    assert device["bound_worker_id"] is None
    conn = sqlite3.connect(settings.db_file)
    try:
        assert conn.execute("SELECT count(*) FROM credentials").fetchone()[0] == 0
    finally:
        conn.close()


def test_master_tag_cascades_with_agent():
    from control_plane.app.storage import agents, masters

    db.initialize()
    agents.upsert("a1b2c3d4e5f6", {"base_url": "http://node:8000"})
    masters.save({"a1b2c3d4e5f6": {"ubuntu": {"os": "ubuntu", "os_version": "24.04"}}})
    agents.delete("a1b2c3d4e5f6")
    assert masters.load().get("a1b2c3d4e5f6", {}) == {}


def test_audit_db_initialized_0600_with_auth_audit():
    from control_plane.app.storage import audit as audit_store

    audit_store.initialize()
    path = Path(settings.audit_db_file)
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    conn = sqlite3.connect(path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert "auth_audit" in tables
