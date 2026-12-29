"""enroll 自动登记 / bootstrap-token 签发 / agent 删除（一键加入链路）。

首次引导自动登记（enroll）+ 绑定 agent_id 的 bootstrap token（TTL 内可复用）
+ 节点删除（仅清登记，节点续期自动重新登记）。
nvmet-host 组件凭据：agent enroll 上报 backend=nvmet 时控制面派生随响应下发。
"""

import ipaddress
import json
import re

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from control_plane.app import pki as pki_mod
from control_plane.app.core.config import settings
from control_plane.app.fleet.registry import registry as agents
from db_helpers import operations_text

_FAKE_CERTS = {"client.crt": b"FAKE-CLIENT", "serving.crt": b"FAKE-SERVING"}


@pytest.fixture()
def tmp_pki(tmp_path):
    """隔离 pki_dir：不触碰真实 state/pki（enroll/token 相关操作全部落临时目录）。"""
    old = settings.pki_dir
    object.__setattr__(settings, "pki_dir", tmp_path)
    try:
        yield tmp_path
    finally:
        object.__setattr__(settings, "pki_dir", old)


def _mock_issue(monkeypatch):
    """mock 证书签发链路（不生成真实 CA/证书）。"""
    monkeypatch.setattr(
        pki_mod, "ensure_ca_set",
        lambda d: {"users": (object(), object()), "nodes": (object(), object()),
                   "control": (object(), object())},
    )
    monkeypatch.setattr(pki_mod, "sign_component_certs", lambda *a, **k: dict(_FAKE_CERTS))
    monkeypatch.setattr(pki_mod, "ca_cert_pem", lambda d, kind="nodes": b"FAKE-CA")


def _token(tmp_pki, agent_id, component="agent", max_uses=1):
    """签发绑定节点身份的 bootstrap token（默认一次性）。"""
    return pki_mod.issue_bootstrap_token(tmp_pki, agent_id=agent_id, component=component,
                                         max_uses=max_uses)


def _enroll(client, token, agent_id, component, base_url="", capabilities=None,
            storager_ip=None):
    body = {
        "agent_id": agent_id, "component": component,
        "csr_client": "FAKE", "csr_serving": "FAKE",
        "base_url": base_url,
    }
    if capabilities is not None:
        body["capabilities"] = capabilities
    if storager_ip is not None:
        body["storager_ip"] = storager_ip
    return client.post("/enroll", json=body, headers={"Authorization": f"Bearer {token}"})


class TestEnrollAutoRegister:
    @pytest.mark.parametrize("bad_id", ["storage-01", "3F2A9C1D8B7E", "3f2a9c1d8b"])
    def test_enroll_rejects_non_hex_agent_id(self, client, bad_id):
        """enroll/renew 请求体同样只接受 12 位小写 hex。"""
        res = client.post("/enroll", json={
            "agent_id": bad_id, "component": "agent",
            "csr_client": "FAKE", "csr_serving": "FAKE",
        })
        assert res.status_code == 422

    def test_agent_auto_registered(self, client, tmp_pki, monkeypatch):
        """不在册 agent 用绑定 token 引导 → 201 + agents.yml 自动登记（base_url 上报）。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "456789abcdef")
        resp = _enroll(client, token, "456789abcdef", "agent", "https://192.168.1.50:4840")
        assert resp.status_code == 201
        assert resp.json()["certificates"] == {k: v.decode() for k, v in _FAKE_CERTS.items()}
        assert resp.json()["ca_nodes_crt"] == "FAKE-CA"
        assert resp.json()["ca_control_crt"] == "FAKE-CA"
        a = agents.get("456789abcdef")
        assert a.base_url == "https://192.168.1.50:4840"
        assert a.storager_ip == "192.168.1.50"
        assert a.role_disk and not a.role_cd and a.enabled

    def test_auto_registered_without_remark(self, client, tmp_pki, monkeypatch):
        """自动登记只写节点上报的地址与能力：昵称归控制面台账，enroll 不产生备注。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "def012345678")
        resp = _enroll(client, token, "def012345678", "agent", "https://192.168.1.50:4840")
        assert resp.status_code == 201
        assert agents.get("def012345678").remark == ""

    def test_auto_registered_without_base_url(self, client, tmp_pki, monkeypatch):
        """无 base_url 且未上报数据面 IP → 400（数据面地址必须可路由），额度不消耗。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "56789abcdef0")
        resp = _enroll(client, token, "56789abcdef0", "agent")
        assert resp.status_code == 400
        assert "storagerIp" in resp.json()["detail"]
        with pytest.raises(KeyError):
            agents.get("56789abcdef0")
        # 400 释放额度：同一一次性 token 补上报数据面 IP 后重试成功
        resp = _enroll(client, token, "56789abcdef0", "agent", storager_ip="192.168.1.60")
        assert resp.status_code == 201
        assert agents.get("56789abcdef0").storager_ip == "192.168.1.60"

    def test_auto_register_rejects_hostname_data_plane(self, client, tmp_pki, monkeypatch):
        """advertiseUrl 主机名且未上报 storagerIp → 400（host.docker.internal 不可路由）。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "56789abcdef1")
        resp = _enroll(client, token, "56789abcdef1", "agent", "https://host.docker.internal:4840")
        assert resp.status_code == 400
        assert "host.docker.internal" in resp.json()["detail"]
        with pytest.raises(KeyError):
            agents.get("56789abcdef1")

    def test_auto_register_with_hostname_and_explicit_ip(self, client, tmp_pki, monkeypatch):
        """advertiseUrl 用主机名时须显式上报 storagerIp：登记写入该 IP，base_url 不变。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "56789abcdef2")
        resp = _enroll(client, token, "56789abcdef2", "agent",
                       "https://host.docker.internal:4840", storager_ip="192.168.1.61")
        assert resp.status_code == 201
        a = agents.get("56789abcdef2")
        assert a.storager_ip == "192.168.1.61"
        assert a.base_url == "https://host.docker.internal:4840"

    @pytest.mark.parametrize("bad_ip", ["fe80::1%eth0", "::ffff:192.168.1.10"])
    def test_auto_register_rejects_zone_and_mapped_data_plane(
            self, client, tmp_pki, monkeypatch, bad_ip):
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "56789abcdef3")
        resp = _enroll(client, token, "56789abcdef3", "agent",
                       "https://192.168.1.63:4840", storager_ip=bad_ip)
        assert resp.status_code == 400, resp.text
        with pytest.raises(KeyError):
            agents.get("56789abcdef3")

    @pytest.mark.parametrize("bad_ip", ["::", "::1", "fe80::1", "ff02::1"])
    def test_auto_register_rejects_reserved_ipv6_data_plane(
            self, client, tmp_pki, monkeypatch, bad_ip):
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "56789abcdef4")
        resp = _enroll(client, token, "56789abcdef4", "agent",
                       "https://192.168.1.63:4840", storager_ip=bad_ip)
        assert resp.status_code == 400, resp.text
        assert "storagerIp" in resp.json()["detail"]
        with pytest.raises(KeyError):
            agents.get("56789abcdef4")

    @pytest.mark.parametrize("bad_ip", ["127.0.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0"])
    def test_auto_register_rejects_reserved_ipv4_data_plane(
            self, client, tmp_pki, monkeypatch, bad_ip):
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "56789abcdef6")
        resp = _enroll(client, token, "56789abcdef6", "agent",
                       "https://192.168.1.63:4840", storager_ip=bad_ip)
        assert resp.status_code == 400, resp.text
        with pytest.raises(KeyError):
            agents.get("56789abcdef6")

    @pytest.mark.parametrize("storager_ip", ["fd00:80::10", "2001:db8::10"])
    def test_auto_register_accepts_ula_and_global_ipv6_data_plane(
            self, client, tmp_pki, monkeypatch, storager_ip):
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "56789abcdef5")
        resp = _enroll(client, token, "56789abcdef5", "agent",
                       "https://host.docker.internal:4840", storager_ip=storager_ip)
        assert resp.status_code == 201, resp.text
        assert agents.get("56789abcdef5").storager_ip == storager_ip

    def test_reenroll_refreshes_non_address_declaration_fields(self, client, tmp_pki, monkeypatch):
        """已注册 agent 再 enroll/renew：role.cd 随声明刷新；base_url 归管理面
        不再自动改写，声明地址不一致只报告漂移。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "aaaabbbbcccc", max_uses=2)
        assert _enroll(client, token, "aaaabbbbcccc", "agent", "https://10.0.0.5:4840",
                       capabilities={"backend": "nvmet", "cd": False}).status_code == 201
        res = client.put("/agents/aaaabbbbcccc", json={
            "base_url": "https://10.0.0.5:4840", "storager_ip": "10.0.0.5",
            "role": {"disk": True, "cd": False}, "tags": ["custom"],
            "enabled": False, "remark": "operator-nickname",
        }, headers={"Authorization": "Bearer test-control-token"})
        assert res.status_code == 200, res.text
        # 节点上报的声明地址变化 + 光驱能力变化
        assert _enroll(client, token, "aaaabbbbcccc", "agent", "https://10.0.0.9:4840",
                       capabilities={"backend": "nvmet", "cd": True}).status_code == 201
        a = agents.get("aaaabbbbcccc")
        assert a.base_url == "https://10.0.0.5:4840"  # 地址不随请求改写
        assert a.remark == "operator-nickname"
        assert a.role_cd is True
        assert a.enabled is False  # 控制面属性：renew 不碰
        assert a.storager_ip == "10.0.0.5"
        assert a.tags == ("custom",)
        ops = operations_text()
        assert "agent.address.drift" in ops
        assert "10.0.0.9" in ops and "10.0.0.5" in ops

    def test_reenroll_unreported_fields_preserved(self, client, tmp_pki, monkeypatch):
        """再次 enroll 未上报 base_url/capabilities → 不清空现有值。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "bbbbccccdddd", max_uses=2)
        assert _enroll(client, token, "bbbbccccdddd", "agent", "https://10.0.0.5:4840").status_code == 201
        assert _enroll(client, token, "bbbbccccdddd", "agent").status_code == 201
        a = agents.get("bbbbccccdddd")
        assert a.base_url == "https://10.0.0.5:4840"
        assert not a.role_cd

    def test_nvmet_host_enroll_does_not_refresh(self, client, tmp_pki, monkeypatch):
        """仅 agent 组件承载声明字段：nvmet-host enroll 不触发台账刷新。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "ccccddddeeee")
        assert _enroll(client, token, "ccccddddeeee", "agent", "https://10.0.0.5:4840").status_code == 201
        nvmet_token = _token(tmp_pki, "ccccddddeeee", "nvmet-host")
        assert _enroll(client, nvmet_token, "ccccddddeeee", "nvmet-host",
                       "https://10.9.9.9:4840").status_code == 201
        assert agents.get("ccccddddeeee").base_url == "https://10.0.0.5:4840"

    def test_token_bound_to_agent_rejects_other(self, client, tmp_pki, monkeypatch):
        """token 绑定 agent_id：同一 token 不能引导另一个节点（默认拒绝）。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "23456789abcd")
        assert _enroll(client, token, "23456789abcd", "agent",
                       storager_ip="192.168.1.50").status_code == 201
        assert _enroll(client, token, "3456789abcde", "agent").status_code == 401
        with pytest.raises(KeyError):
            agents.get("3456789abcde")

    def test_nvmet_derives_component_token(self, client, tmp_pki, monkeypatch):
        """agent 上报 backend=nvmet → 响应携带派生 nvmet-host token（绑 agent_id）。

        派生 token 供 nvmet-host 容器引导：该 agent 用派生 token enroll 组件成功；
        换 agent_id 使用 → 401（防串用）。
        """
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "abcdef012345")
        resp = _enroll(client, token, "abcdef012345", "agent", "https://192.168.1.50:4840",
                       capabilities={"backend": "nvmet", "cd": False})
        assert resp.status_code == 201
        a = agents.get("abcdef012345")
        assert a.tags == ("auto", "storage")  # 后端类型不进 tags（运行事实由 /capabilities 实时判定）
        assert a.role_disk and not a.role_cd
        nvmet_token = resp.json().get("nvmet_token")
        assert nvmet_token and re.fullmatch(r"[0-9a-f]{6}\.[0-9a-f]{32}", nvmet_token)
        # 派生 token 引导 nvmet-host（agent 已登记）→ 201
        assert _enroll(client, nvmet_token, "abcdef012345", "nvmet-host").status_code == 201
        # 派生 token 绑 agent_id：换 id 使用 → 401（对方 agent 在册时才走到 token 校验）
        assert _enroll(client, _token(tmp_pki, "fedcba987650"), "fedcba987650", "agent",
                       storager_ip="192.168.1.52").status_code == 201
        assert _enroll(client, nvmet_token, "fedcba987650", "nvmet-host").status_code == 401

    def test_stgt_no_derivation(self, client, tmp_pki, monkeypatch):
        """stgt 后端（无 nvmet-host 组件）→ 响应不含 nvmet_token。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "bcdef0123456")
        resp = _enroll(client, token, "bcdef0123456", "agent", "https://192.168.1.51:4840",
                       capabilities={"backend": "stgt", "cd": True})
        assert resp.status_code == 201
        assert "nvmet_token" not in resp.json()
        a = agents.get("bcdef0123456")
        assert a.tags == ("auto", "storage")
        assert a.role_disk and a.role_cd

    def test_auto_registered_without_capabilities_backward_compat(self, client, tmp_pki, monkeypatch):
        """旧 agent 不上报能力 → 兼容默认（仅 auto 标签、无 cd 角色、不派生）。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "cdef01234567")
        resp = _enroll(client, token, "cdef01234567", "agent", storager_ip="192.168.1.53")
        assert resp.status_code == 201
        assert "nvmet_token" not in resp.json()
        a = agents.get("cdef01234567")
        assert a.tags == ("auto",)
        assert a.role_disk and not a.role_cd
        assert a.remark == ""  # 昵称归控制面台账：无侧设置则为空

    def test_invalid_base_url_rejected(self, client, tmp_pki, monkeypatch):
        """上报地址格式非法 → 400（不自动登记）。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "6789abcdef01")
        resp = _enroll(client, token, "6789abcdef01", "agent", "not-a-url")
        assert resp.status_code == 400
        with pytest.raises(KeyError):
            agents.get("6789abcdef01")

    def test_nvmet_not_auto_registered(self, client, tmp_pki, monkeypatch):
        """nvmet-host 不在册不自动登记（共享 agent_id，须 agent 组件先行在册）。"""
        _mock_issue(monkeypatch)
        token = _token(tmp_pki, "789abcdef012", "nvmet-host")
        resp = _enroll(client, token, "789abcdef012", "nvmet-host")
        assert resp.status_code == 400
        assert "not registered" in resp.json()["detail"]
        with pytest.raises(KeyError):
            agents.get("789abcdef012")

    def test_nvmet_token_not_burned_when_agent_missing(self, client, tmp_pki, monkeypatch):
        """nvmet-host 在 agent 未在册时 400 且 token 不消耗：agent 登记后重试仍成功。

        （token 校验本就 TTL 复用不消耗——400 先于 token 校验，重试语义天然成立）
        """
        _mock_issue(monkeypatch)
        nvmet_tok = _token(tmp_pki, "9abcdef01234", "nvmet-host")
        assert _enroll(client, nvmet_tok, "9abcdef01234", "nvmet-host").status_code == 400
        # agent 组件登记后，用同一 nvmet token 重试 → 201（token 未被消耗）
        agent_tok = _token(tmp_pki, "9abcdef01234")
        assert _enroll(client, agent_tok, "9abcdef01234", "agent",
                       storager_ip="192.168.1.54").status_code == 201
        assert _enroll(client, nvmet_tok, "9abcdef01234", "nvmet-host").status_code == 201


class TestTokenEndpoint:
    """POST /pki/tokens：bootstrap token 签发；未给 agent_id 时由控制面分配。"""

    def test_issue(self, client, tmp_pki, auth_headers):
        """签发成功：token 格式 <6位>.<16位>，明文仅本次可见；响应含绑定字段。"""
        resp = client.post("/pki/tokens", json={"agent_id": "456789abcdef"}, headers=auth_headers)
        assert resp.status_code == 201
        body = resp.json()
        assert re.fullmatch(r"[0-9a-f]{6}\.[0-9a-f]{32}", body["token"])
        assert body["expires_at"]
        assert body["usage"] == ["enroll"]
        assert body["agent_id"] == "456789abcdef" and body["component"] == "agent"

    def test_generates_agent_id_when_omitted(self, client, tmp_pki, auth_headers):
        """未给 agent_id → 控制面分配 12 位 hex 并绑定到该 token；客户端不生成身份。"""
        resp = client.post("/pki/tokens", headers=auth_headers)
        assert resp.status_code == 201
        body = resp.json()
        assert re.fullmatch(r"[0-9a-f]{12}", body["agent_id"])
        listed = client.get("/pki/tokens", headers=auth_headers).json()
        assert any(item["agent_id"] == body["agent_id"] for item in listed)

    def test_rejects_illegal_agent_id_charset(self, client, tmp_pki, auth_headers):
        """节点身份字符集与证书 CN 同规（小写字母/数字/./-）：非法值 400，不落台账。"""
        resp = client.post("/pki/tokens", json={"agent_id": "Bad Node!"}, headers=auth_headers)
        assert resp.status_code == 400
        assert "agent_id" in resp.json()["detail"]
        assert client.get("/pki/tokens", headers=auth_headers).json() == []

    def test_each_issue_is_new(self, client, tmp_pki, auth_headers):
        """每次签发都是新 token（多 token 并存；默认一次性）。"""
        first = client.post("/pki/tokens", json={"agent_id": "456789abcdef"},
                            headers=auth_headers).json()["token"]
        second = client.post("/pki/tokens", json={"agent_id": "456789abcdef"},
                             headers=auth_headers).json()["token"]
        assert first != second

    def test_requires_bearer(self, client, tmp_pki, monkeypatch):
        """无凭据 401（关闭开发模式；认证器链行为见 test_auth.py）。"""
        monkeypatch.setenv("HEXCHORA_CP_INSECURE", "")
        resp = client.post("/pki/tokens", json={"agent_id": "456789abcdef"})
        assert resp.status_code == 401

    def test_token_validate_rejects_unknown(self, client, tmp_pki, monkeypatch):
        """校验：未登记 token / 过期 token → 401（enroll 链路）。"""
        _mock_issue(monkeypatch)
        resp = _enroll(client, "deadbe.0123456789abcdef", "ddddeeeeffff", "agent")
        assert resp.status_code == 401


class TestTokenManagement:
    """token 台账管理：GET /pki/tokens（列表）+ DELETE /pki/tokens/{token_id}（吊销）。"""

    def test_list_fields_no_secret(self, client, tmp_pki, auth_headers):
        """列表条目字段完备且不含 secret hash；admin token 归属字段为 admin。"""
        resp = client.post("/pki/tokens", json={"usage": "admin"}, headers=auth_headers)
        assert resp.status_code == 201
        token_id = resp.json()["token"].split(".", 1)[0]
        items = client.get("/pki/tokens", headers=auth_headers).json()
        entry = next(i for i in items if i["token_id"] == token_id)
        assert set(entry) == {"token_id", "usage", "groups", "scopes", "uses", "max_uses",
                              "component", "agent_id", "name", "created_at", "expires_at",
                              "last_used_at"}
        assert entry["usage"] == ["admin"] and entry["groups"] == ["admin"]
        assert entry["scopes"] == ["admin"] and entry["max_uses"] == 0 and entry["uses"] == 0
        assert entry["name"] == "admin" and entry["component"] == "" and entry["agent_id"] == ""
        assert entry["created_at"] and entry["expires_at"]  # created_at 签发时注入

    def test_list_excludes_expired_and_legacy_created_at(self, client, tmp_pki, auth_headers):
        """过期条目不出现；旧条目（无 created_at 字段）返回空串（不伪造时间）。"""
        pki_mod._token_file(tmp_pki).write_text(yaml.safe_dump({
            "exp111": {"component": "", "agent_id": "", "token_secret_hash": "x" * 64,
                       "created_at": "2020-01-01T00:00:00+00:00",
                       "expires_at": "2020-01-02T00:00:00+00:00",
                       "usage": ["enroll"], "groups": []},
            "old111": {"component": "", "agent_id": "", "token_secret_hash": "y" * 64,
                       "expires_at": "2999-01-01T00:00:00+00:00",
                       "usage": ["enroll"], "groups": []},
        }), encoding="utf-8")
        items = client.get("/pki/tokens", headers=auth_headers).json()
        assert [i["token_id"] for i in items] == ["old111"]
        assert items[0]["created_at"] == ""

    def test_revoke_removes_and_audits(self, client, tmp_pki, auth_headers):
        """吊销 = 删条目：立即从列表消失；审计留痕（op + token_id）。"""
        token = client.post("/pki/tokens", json={"usage": "admin"},
                            headers=auth_headers).json()["token"]
        token_id = token.split(".", 1)[0]
        res = client.delete(f"/pki/tokens/{token_id}", headers=auth_headers)
        assert res.status_code == 200 and res.json() == {"revoked": token_id}
        assert all(i["token_id"] != token_id
                   for i in client.get("/pki/tokens", headers=auth_headers).json())
        ops = [json.loads(l) for l in operations_text().splitlines() if l.strip()]
        revokes = [e for e in ops if e.get("op") == "pki.token.revoke"]
        assert revokes and revokes[-1]["token_id"] == token_id
        assert revokes[-1]["status"] == "ok"

    def test_revoke_unknown_404(self, client, tmp_pki, auth_headers):
        assert client.delete("/pki/tokens/beef99", headers=auth_headers).status_code == 404


class TestEnrollDualComponent:
    def test_agent_and_nvmet_enroll_independent(self, client, tmp_pki, monkeypatch):
        """agent token + nvmet 派生 token（各自绑 agent_id）：互不影响。"""
        _mock_issue(monkeypatch)
        agent_tok = _token(tmp_pki, "89abcdef0123")
        nvmet_tok = _token(tmp_pki, "89abcdef0123", "nvmet-host")
        assert agent_tok and nvmet_tok
        assert _enroll(client, agent_tok, "89abcdef0123", "agent",
                       storager_ip="192.168.1.55").status_code == 201
        # agent 在册后，nvmet 组件用自己 token 引导
        resp = _enroll(client, nvmet_tok, "89abcdef0123", "nvmet-host")
        assert resp.status_code == 201


class TestDeleteAgent:
    def test_delete(self, client, auth_headers):
        client.post("/agents", json={"id": "ef0123456789", "base_url": "https://127.0.0.1:4840",
                                     "role": {"disk": True, "cd": False}}, headers=auth_headers)
        resp = client.delete("/agents/ef0123456789", headers=auth_headers)
        assert resp.status_code == 200
        assert resp.json()["deleted"] == "ef0123456789"
        assert client.get("/agents?live=false", headers=auth_headers).json() == []

    def test_missing_404(self, client, auth_headers):
        resp = client.delete("/agents/nope", headers=auth_headers)
        assert resp.status_code == 404


def _csr(cn: str) -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    builder = x509.CertificateSigningRequestBuilder().subject_name(
        x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
    return builder.sign(key, hashes.SHA256()).public_bytes(
        serialization.Encoding.PEM).decode()


def _enroll_real(client, token, agent_id, component, base_url="", extra=None):
    prefix = {"agent": "agent", "nvmet-host": "nvmet"}[component]
    body = {
        "agent_id": agent_id, "component": component,
        "csr_client": _csr(f"{prefix}-{agent_id}"),
        "csr_serving": _csr(f"{prefix}-{agent_id}"),
        "base_url": base_url,
    }
    body.update(extra or {})
    return client.post("/enroll", json=body, headers={"Authorization": f"Bearer {token}"})


def _san_values(pem: str) -> x509.SubjectAlternativeName:
    cert = x509.load_pem_x509_certificate(pem.encode())
    return cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value


class TestServingSansDerivation:
    """serving 证书 SAN 由控制面按台账派生，客户端自报值不采信。"""

    def test_agent_san_comes_from_registered_base_url(self, client, tmp_pki):
        token = _token(tmp_pki, "c0ffee123456")
        resp = _enroll_real(client, token, "c0ffee123456", "agent",
                            "https://192.168.1.50:4840",
                            extra={"serving_sans": ["evil.example"]})
        assert resp.status_code == 201, resp.text
        san = _san_values(resp.json()["certificates"]["serving.crt"])
        assert san.get_values_for_type(x509.IPAddress) == [
            ipaddress.ip_address("192.168.1.50")]
        assert san.get_values_for_type(x509.DNSName) == []

    def test_agent_dns_base_url_yields_dns_san(self, client, tmp_pki):
        token = _token(tmp_pki, "c0ffee654321")
        resp = _enroll_real(client, token, "c0ffee654321", "agent",
                            "https://node1.example:4840",
                            {"storager_ip": "192.168.1.56"})
        assert resp.status_code == 201, resp.text
        san = _san_values(resp.json()["certificates"]["serving.crt"])
        assert san.get_values_for_type(x509.DNSName) == ["node1.example"]
        assert san.get_values_for_type(x509.IPAddress) == []

    def test_reenroll_does_not_retarget_serving_san(self, client, tmp_pki):
        """链 B 回归：持有该 agent 的 token 也改不了投递地址，签发 SAN 仍取登记值。"""
        token = _token(tmp_pki, "c0ffee999999", max_uses=2)
        first = _enroll_real(client, token, "c0ffee999999", "agent",
                             "https://192.0.2.20:4840")
        assert first.status_code == 201, first.text
        second = _enroll_real(client, token, "c0ffee999999", "agent",
                              "https://203.0.113.9:4840")
        assert second.status_code == 201, second.text
        assert agents.get("c0ffee999999").base_url == "https://192.0.2.20:4840"
        san = _san_values(second.json()["certificates"]["serving.crt"])
        assert san.get_values_for_type(x509.IPAddress) == [
            ipaddress.ip_address("192.0.2.20")]
        assert "agent.address.drift" in operations_text()

    def test_renew_does_not_retarget_registered_address(self, client, tmp_pki):
        """renew 也只能续证：请求里的 base_url 不改登记，凭据推送目标不变。"""
        token = _token(tmp_pki, "c0ffee888888")
        assert _enroll_real(client, token, "c0ffee888888", "agent",
                            "https://192.0.2.30:4840").status_code == 201
        body = {
            "agent_id": "c0ffee888888", "component": "agent",
            "csr_client": _csr("agent-c0ffee888888"),
            "csr_serving": _csr("agent-c0ffee888888"),
            "base_url": "https://203.0.113.10:4840",
            "capabilities": {"backend": "nvmet", "cd": False},
        }
        res = client.post("/enroll/renew", json=body, headers={
            "X-Client-Class": "component",
            "X-Client-Cert-DN": "/CN=agent-c0ffee888888",
            "X-Client-Cert-Serial": "",
        })
        assert res.status_code == 200, res.text
        assert agents.get("c0ffee888888").base_url == "https://192.0.2.30:4840"
        san = _san_values(res.json()["certificates"]["serving.crt"])
        assert san.get_values_for_type(x509.IPAddress) == [
            ipaddress.ip_address("192.0.2.30")]

    def test_nvmet_host_san_is_uds_peer_name(self, client, tmp_pki):
        token = _token(tmp_pki, "c0ffeeabcdef")
        resp = _enroll_real(client, token, "c0ffeeabcdef", "agent",
                            "https://192.0.2.10:4840",
                            extra={"capabilities": {"backend": "nvmet", "cd": False}})
        assert resp.status_code == 201, resp.text
        nvmet_token = resp.json()["nvmet_token"]
        resp = _enroll_real(client, nvmet_token, "c0ffeeabcdef", "nvmet-host")
        assert resp.status_code == 201, resp.text
        san = _san_values(resp.json()["certificates"]["serving.crt"])
        assert san.get_values_for_type(x509.IPAddress) == []
        assert san.get_values_for_type(x509.DNSName) == ["hexchora-nvmet-host"]

    def test_ipv6_base_url_serving_san_is_ip_literal(self, client, tmp_pki):
        token = _token(tmp_pki, "c0ffeeabcdea")
        resp = _enroll_real(client, token, "c0ffeeabcdea", "agent",
                            "https://[fd00:80::10]:4840")
        assert resp.status_code == 201, resp.text
        san = _san_values(resp.json()["certificates"]["serving.crt"])
        assert san.get_values_for_type(x509.IPAddress) == [
            ipaddress.ip_address("fd00:80::10")]
        assert san.get_values_for_type(x509.DNSName) == []
        assert agents.get("c0ffeeabcdea").storager_ip == "fd00:80::10"

    @pytest.mark.parametrize("bad_url", [
        "https://fd00:80::10:4840",       # 未加方括号的 IPv6
        "https://[fe80::1%25eth0]:4840",  # zone id
        "https://[::ffff:192.0.2.10]:4840",  # IPv4-mapped IPv6
        "https://user@192.0.2.10:4840",   # userinfo
        "https://192.0.2.10:4840?x=1",    # query
    ])
    def test_invalid_base_url_shapes_rejected(self, client, tmp_pki, bad_url):
        token = _token(tmp_pki, "c0ffeed00d01")
        resp = _enroll_real(client, token, "c0ffeed00d01", "agent", bad_url)
        assert resp.status_code == 400, resp.text
        with pytest.raises(KeyError):
            agents.get("c0ffeed00d01")

    @pytest.mark.parametrize("bad_url", ["ftp://192.0.2.10", "192.0.2.10", "https:///path"])
    def test_invalid_base_url_rejected_and_token_released(self, client, tmp_pki, bad_url):
        token = _token(tmp_pki, "c0ffeed00d00")
        resp = _enroll_real(client, token, "c0ffeed00d00", "agent", bad_url)
        assert resp.status_code == 400
        with pytest.raises(KeyError):
            agents.get("c0ffeed00d00")
        # 额度已退回：同一 token 换个合法地址仍可用
        resp = _enroll_real(client, token, "c0ffeed00d00", "agent",
                            "https://192.0.2.11:4840")
        assert resp.status_code == 201, resp.text
