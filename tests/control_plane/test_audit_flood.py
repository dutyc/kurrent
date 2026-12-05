"""匿名请求不得按请求数无限写审计：/enroll 限速 + 匿名失败请求按来源采样。"""

import sqlite3

from control_plane.app.core.config import settings

ENROLL_BODY = {"agent_id": "001122334455", "component": "agent",
               "csr_client": "not-a-csr", "csr_serving": "not-a-csr"}


def _audit_rows():
    conn = sqlite3.connect(settings.db_file)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(
            "SELECT event, route, reason FROM auth_audit")]
    finally:
        conn.close()


class TestEnrollRateLimit:
    def test_over_limit_returns_429_without_audit_rows(self, client, monkeypatch):
        monkeypatch.setenv("KURRENT_CP_RATE_LIMIT_ENROLL", "2")
        monkeypatch.setenv("KURRENT_CP_RATE_LIMIT_ENROLL_ALARM", "1")
        statuses = [client.post("/enroll", json=ENROLL_BODY).status_code
                    for _ in range(8)]
        assert statuses[:2] == [400, 400] or statuses[:2] == [401, 401]
        assert statuses[2:] == [429] * 6
        rows = _audit_rows()
        # 放行的 2 次各 1 条 handler 事件 + 1 条中间件事件；限速只留 1 条告警
        assert len([r for r in rows if r["route"] == "POST /enroll"]) == 5
        assert len([r for r in rows if r["reason"] == "enroll_rate_limited"]) == 1

    def test_retry_after_header_present(self, client, monkeypatch):
        monkeypatch.setenv("KURRENT_CP_RATE_LIMIT_ENROLL", "1")
        client.post("/enroll", json=ENROLL_BODY)
        res = client.post("/enroll", json=ENROLL_BODY)
        assert res.status_code == 429
        assert int(res.headers["retry-after"]) >= 1


class TestAnonymousDenialSampling:
    def test_unauthenticated_failures_are_sampled_per_source(self, client, monkeypatch):
        monkeypatch.setenv("KURRENT_CP_RATE_LIMIT_AUDIT_DENY", "3")
        monkeypatch.setenv("KURRENT_CP_RATE_LIMIT_AUDIT_DENY_ALARM", "1")
        path = "/definitely-not-a-route"
        for _ in range(12):
            assert client.get(path).status_code == 404
        rows = [r for r in _audit_rows()
                if r["route"] in {f"GET {path}", path}]
        assert len(rows) == 4
        assert len([r for r in rows if r["reason"] == "auth_deny_suppressed"]) == 1
        for _ in range(12):
            assert client.get(path).status_code == 404
        assert len([r for r in _audit_rows() if r["route"] in {f"GET {path}", path}]) == 4


class TestGlobalAuditCeiling:
    def test_distributed_failures_hit_global_cap(self, client, monkeypatch):
        """多 IP 轮换也绕不过全局上限：超出后只留一条全局告警。"""
        monkeypatch.setenv("KURRENT_CP_RATE_LIMIT_AUDIT_DENY", "1000")
        monkeypatch.setenv("KURRENT_CP_RATE_LIMIT_AUDIT_DENY_GLOBAL", "3")
        monkeypatch.setenv("KURRENT_CP_RATE_LIMIT_AUDIT_DENY_GLOBAL_ALARM", "1")
        path = "/definitely-not-a-route"
        for i in range(10):
            res = client.get(path, headers={"x-real-ip": f"10.0.0.{i}"})
            assert res.status_code == 404
        rows = [r for r in _audit_rows() if r["route"] in {f"GET {path}", path}]
        assert len(rows) == 4
        assert len([r for r in rows if r["reason"] == "auth_deny_suppressed"]) == 1
