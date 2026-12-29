"""P3 会话登记：Cookie 只带 jti、服务端权威、逐个吊销/全踢、Origin 校验。"""

import time

import pytest
import sqlite3

from control_plane.app.auth import auth as auth_mod
from control_plane.app.core import config as cp_config
from control_plane.app import pki
from control_plane.app.auth import sessions
from control_plane.app.core.config import settings
from control_plane.app.storage import users as users_store

ADMIN_DN = "/CN=admin/O=admin"


def _cert() -> dict:
    return {"X-Client-Cert-DN": ADMIN_DN, "X-Client-Class": "human"}


@pytest.fixture(autouse=True)
def users_file(client):
    users_store.upsert("admin", ["admin"])
    users_store.upsert("alice", ["viewer"])


@pytest.fixture()
def secure(monkeypatch):
    monkeypatch.setenv("HEXCHORA_CP_INSECURE", "")


def _admin_token(groups=None) -> str:
    return pki.issue_bootstrap_token(settings.pki_dir, component="", usage=["admin"],
                                     groups=groups or ["admin"], name="admin")


def _cookie_from(res) -> dict:
    raw = res.headers.get("set-cookie", "")
    for part in raw.split(";"):
        name, _, value = part.strip().partition("=")
        if name == auth_mod.SESSION_COOKIE and value:
            return {"Cookie": f"{auth_mod.SESSION_COOKIE}={value}"}
    raise AssertionError(f"missing session cookie: {raw!r}")


def _login(client, token=None) -> dict:
    headers = {"Authorization": f"Bearer {token or _admin_token()}"}
    return _cookie_from(client.post("/session", headers=headers))


def _session_rows() -> list[dict]:
    conn = sqlite3.connect(settings.db_file)
    conn.row_factory = sqlite3.Row
    try:
        import json
        rows = []
        for row in conn.execute("SELECT * FROM sessions"):
            entry = dict(row)
            entry["groups"] = json.loads(entry["groups"])
            entry["scopes"] = json.loads(entry["scopes"])
            rows.append(entry)
        return rows
    finally:
        conn.close()


class TestSessionRegistry:
    def test_cookie_attributes_and_hash_only(self, client, secure):
        headers = _login(client)
        rows = _session_rows()
        assert len(rows) == 1
        entry = rows[0]
        assert len(entry["key"]) == 64 and "token:" not in entry["key"]
        assert entry["user"].startswith("token:")
        assert entry["scopes"] == ["admin"]
        # 登记里没有 Cookie 明文 jti
        cookie_value = headers["Cookie"].split("=", 1)[1]
        assert cookie_value.split(".")[0] not in str(rows)

    def test_individual_revoke_kills_only_that_session(self, client, secure):
        first = _login(client)
        second = _login(client)
        assert client.get("/whoami", headers=first).status_code == 200
        sid = sessions.list_sessions()[0]["session_id"]
        res = client.delete(f"/sessions/{sid}",
                            headers={**second, "Origin": "http://testserver"})
        assert res.status_code == 200
        alive = [h for h in (first, second) if client.get("/whoami", headers=h).status_code == 200]
        assert len(alive) == 1

    def test_revoke_all_bumps_epoch(self, client, secure):
        first = _login(client)
        second = _login(client)
        before = sessions.epoch()
        res = client.delete("/sessions",
                            headers={**first, "Origin": "http://testserver"})
        assert res.status_code == 200 and res.json() == {"revoked": 2}
        assert sessions.epoch() == before + 1
        assert client.get("/whoami", headers=first).status_code == 401
        assert client.get("/whoami", headers=second).status_code == 401

    def test_unknown_session_404(self, client, secure):
        assert client.delete("/sessions/" + "0" * 64, headers=_cert()).status_code == 404

    def test_session_management_requires_admin(self, client, secure):
        viewer = _login(client, _admin_token(groups=["viewer"]))
        assert client.get("/sessions", headers=viewer).status_code == 403
        assert client.delete("/sessions",
                            headers={**viewer, "Origin": "http://testserver"}).status_code == 403

    def test_user_removed_invalidates_session(self, client, secure):
        # 人类会话：用证书登录
        human = _cookie_from(client.post("/session", headers=_cert()))
        token_session = _login(client)  # 自动化会话，确认只删人类
        users_store.delete("admin")
        users_store.delete("alice")
        assert client.get("/whoami", headers=human).status_code == 401
        assert [s for s in sessions.list_sessions() if not s["user"].startswith("token:")] == []
        assert client.get("/whoami", headers=token_session).status_code == 200

    def test_legacy_cookie_ignored(self, client, secure, monkeypatch):
        monkeypatch.setattr(cp_config.CONFIG.spec.auth, "session_ttl_hours", 1)
        jti, exp, epoch = sessions.create("token:x", ["admin"], ttl_seconds=3600)
        client.cookies.set("hexchora_session", auth_mod.sign_session(jti, exp, epoch))
        assert client.get("/whoami").status_code == 401


class TestSessionOrigin:
    def test_cookie_write_requires_same_origin(self, client, secure):
        cookie = _login(client)
        res = client.post("/devices", json={"mac": "00:11:22:33:44:55"},
                          headers={**cookie, "Origin": "https://evil.example"})
        assert res.status_code == 403
        res = client.post("/devices", json={"mac": "00:11:22:33:44:55"},
                          headers={**cookie, "Origin": "http://testserver"})
        assert res.status_code == 201

    def test_cookie_write_without_origin_rejected(self, client, secure):
        """浏览器写请求必带 Origin；缺失说明不是同源浏览器，按 CSRF 拒绝。"""
        cookie = _login(client)
        res = client.post("/devices", json={"mac": "00:11:22:33:44:55"},
                          headers=cookie)
        assert res.status_code == 403
        assert "origin" in res.text

    def test_bearer_write_unaffected_by_origin(self, client, secure):
        token = _admin_token()
        res = client.post("/devices", json={"mac": "00:11:22:33:44:55"},
                          headers={"Authorization": f"Bearer {token}",
                                   "Origin": "https://evil.example"})
        assert res.status_code == 201


class TestSessionRenewal:
    def test_renews_only_when_less_than_half_left(self, client, secure):
        # 剩余 60s（< 12h 的一半）→ 续期并重发 Cookie
        jti, exp, epoch = sessions.create("token:x", ["admin"], ttl_seconds=60)
        near = auth_mod.sign_session(jti, exp, epoch)
        res = client.get("/whoami", headers={"Cookie": f"{auth_mod.SESSION_COOKIE}={near}"})
        assert res.status_code == 200
        assert auth_mod.SESSION_COOKIE in res.headers.get("set-cookie", "")
        # 新登记剩余时间已拉长
        entry_exp = sessions.list_sessions()[0]["expires_at"]
        assert entry_exp > time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + 3600))

    def test_no_renew_when_fresh(self, client, secure):
        cookie = _login(client)
        res = client.get("/whoami", headers=cookie)
        assert res.status_code == 200
        assert auth_mod.SESSION_COOKIE not in res.headers.get("set-cookie", "")


class TestTokenRevocation:
    def test_revoking_token_reclaims_derived_sessions(self, client, secure):
        """token 吊销必须连坐它换出的会话；否则会话活到 TTL。"""
        token = _admin_token()
        cookie = _login(client, token)
        token_id = token.split(".", 1)[0]
        res = client.delete(f"/pki/tokens/{token_id}", headers=_cert())
        assert res.status_code == 200
        assert client.get("/whoami", headers=cookie).status_code == 401
