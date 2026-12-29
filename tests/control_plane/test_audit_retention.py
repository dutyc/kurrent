"""审计表滚动窗口：行数/时间裁剪有界、裁剪失败不影响写入主路径、两表共用策略。"""

import datetime as dt

import pytest

from control_plane.app.core.config import settings
from control_plane.app.storage import audit as audit_store
from control_plane.app.storage import db as state_db
from control_plane.app.storage import operations as operations_store
from control_plane.app.storage import retention
from control_plane.app.storage.tx import tx
from db_helpers import audit_query, query


@pytest.fixture(autouse=True)
def reset_retention(monkeypatch):
    monkeypatch.setattr(retention, "_pending", 0)


def _count(table: str) -> int:
    rows = audit_query(f"SELECT COUNT(*) AS n FROM {table}") if table == "auth_audit" else         query(f"SELECT COUNT(*) AS n FROM {table}")
    return rows[0]["n"]


def _emit_events(count: int) -> None:
    for i in range(count):
        audit_store.emit("authn", route=f"GET /probe/{i}", decision="allow")


def test_row_cap_keeps_newest_and_bounds_both_tables(client, monkeypatch):
    monkeypatch.setenv("HEXCHORA_CP_AUDIT_MAX_ROWS", "5")
    monkeypatch.setattr(retention, "PRUNE_EVERY", 4)
    monkeypatch.setattr(retention, "DELETE_CHUNK", 2)
    _emit_events(12)
    for i in range(10):
        operations_store.record("probe", "ok", seq=i)
    # 摊销触发下两次裁剪之间最多再涨 PRUNE_EVERY-1 行
    assert _count("auth_audit") <= 5 + 3
    assert _count("operations") <= 5 + 3
    retention.prune_rows()
    assert _count("auth_audit") <= 5
    assert _count("operations") <= 5
    newest = audit_query("SELECT route FROM auth_audit ORDER BY id DESC LIMIT 1")[0]["route"]
    assert newest == "GET /probe/11"
    # 管理面在裁剪后仍可用
    assert client.get("/whoami").status_code == 200


def test_age_window_uses_absolute_time_across_timezones(client, monkeypatch):
    monkeypatch.setenv("HEXCHORA_CP_AUDIT_RETENTION_DAYS", "30")
    monkeypatch.setattr(retention, "DELETE_CHUNK", 1)
    now = dt.datetime(2026, 12, 2, 12, 0, 0, tzinfo=dt.timezone.utc)
    old_utc = "2026-10-01T00:00:00.123456+00:00"
    new_utc = "2026-12-01T00:00:00.123456+00:00"
    old_local = "2026-10-01T08:00:00.123456+08:00"
    new_local = "2026-12-01T08:00:00.123456+08:00"
    with state_db.transaction(settings.audit_db_file) as c:
        for ts in (old_utc, new_utc):
            c.execute(
                "INSERT INTO auth_audit(ts, event, decision) VALUES (?, 'authn', 'allow')",
                (ts,),
            )
    with tx() as c:
        for ts in (old_local, new_local):
            c.execute(
                "INSERT INTO operations(ts, op, status, payload) VALUES (?, 'probe', 'ok', '{}')",
                (ts,),
            )
    removed = retention.prune_age(now=now)
    assert removed == {"auth_audit": 1, "operations": 1}
    audit_ts = [row["ts"] for row in audit_query("SELECT ts FROM auth_audit ORDER BY ts")]
    op_ts = [row["ts"] for row in query("SELECT ts FROM operations ORDER BY ts")]
    assert sorted(audit_ts + op_ts) == sorted([new_utc, new_local])
    assert audit_ts == [new_utc] and op_ts == [new_local]


def test_prune_failure_does_not_break_audit_write(client, monkeypatch):
    monkeypatch.setattr(retention, "PRUNE_EVERY", 1)

    def _broken():
        raise OSError("disk full")

    monkeypatch.setattr(retention, "prune_rows", _broken)
    audit_store.emit("authn", route="GET /probe/0")
    assert _count("auth_audit") == 1


def test_flood_then_prune_keeps_management_available(client, monkeypatch):
    """未认证请求洪水只受写入速度限制；裁剪后行数有界，管理面仍可用。"""
    monkeypatch.setenv("HEXCHORA_CP_AUDIT_MAX_ROWS", "10")
    for _ in range(200):
        assert client.get("/whoami").status_code == 200
    removed = retention.prune_rows()
    assert removed["auth_audit"] > 0
    assert _count("auth_audit") <= 10
    assert client.get("/whoami").status_code == 200


def test_maintenance_prune_alarms_on_failure(monkeypatch):
    """维护线程入口：成功推进时间戳；失败告警且不抛出，下个周期重试。"""
    from control_plane.app.core import maintenance

    calls = []
    monkeypatch.setattr(retention, "prune_all", lambda: calls.append(1) or {})
    monkeypatch.setattr(maintenance, "_last_retention", 0.0)
    maintenance.prune_audit_retention()
    assert calls and maintenance._last_retention > 0

    alarms = []
    monkeypatch.setattr(maintenance.audit, "alarm",
                        lambda name, **kwargs: alarms.append(name))

    def _broken():
        raise OSError("disk full")

    monkeypatch.setattr(retention, "prune_all", _broken)
    monkeypatch.setattr(maintenance, "_last_retention", 0.0)
    maintenance.prune_audit_retention()
    assert alarms == ["audit_retention_failed"]
    assert maintenance._last_retention == 0.0
