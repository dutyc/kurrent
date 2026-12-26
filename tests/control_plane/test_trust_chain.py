"""信任根验签链路（boot 域）：/boot-vars TPM 证明 + 强制开关拦截 + 注入投影。

链路：设备认领 AK → challenge 取 nonce → TPM quote（nonce 作为 extraData）→
boot-vars 携带 quote 验签放行。强制开关开启后未登记 AK 的设备拒绝下发。
"""

import json
import os

import pytest

from control_plane.app.core.config import settings
from db_helpers import operations_text

MAC_A = "00:11:22:33:44:55"
MAC_B = "00:11:22:33:44:66"
MAC_C = "00:11:22:33:44:77"

EMPTY_SCRIPT = "# no per-worker boot vars found"


def _claim_and_bind(client, auth_headers, tpm_identity, mac=MAC_A, hostname="worker-01"):
    """认领设备（上报 AK）→ 创建绑定 worker → 返回 (hostname, worker_id)。"""
    client.post("/settings/enrollment-window", json={"ttl_minutes": 30}, headers=auth_headers)
    res = client.get("/devices/report", params={"mac": mac, **tpm_identity["report_params"]})
    assert res.status_code == 200
    res = client.post("/workers", json={
        "hostname": hostname, "mac": mac,
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    body = res.json()
    return body["hostname"], body["worker_id"]


def _bind_without_ak(client, auth_headers, mac=MAC_B, hostname="worker-02"):
    """存量形态：已绑定但无 AK（新绑定已被身份前置拦下，直造台账）。"""
    from control_plane.app.storage import devices as device_rows

    assert client.post("/devices", json={"mac": mac}, headers=auth_headers).status_code == 201
    res = client.post("/workers", json={"hostname": hostname}, headers=auth_headers)
    assert res.status_code == 201, res.text
    body = res.json()
    dev = device_rows.get(mac)
    dev["state"] = "bound"
    dev["bound_worker_id"] = body["worker_id"]
    device_rows.upsert(dev)
    return body["hostname"]


def _challenge(client, mac=MAC_A) -> str:
    res = client.get("/devices/challenge", params={"mac": mac})
    assert res.status_code == 200, res.text
    # 响应为 #!ipxe 脚本体：set nonce <64hex>（iPXE chain 可直接消费）
    lines = [l for l in res.text.strip().splitlines() if l.startswith("set nonce ")]
    assert len(lines) == 1, res.text
    return lines[0][len("set nonce "):]


def _quote(tpm_identity, nonce: str) -> dict:
    signed = tpm_identity["quote"](nonce)
    return {"quote": signed["quote"], "quote_sig": signed["quote_sig"]}


def _envelope(tpm_identity, nonce: str) -> dict:
    signed = tpm_identity["quote"](nonce)
    return {
        "version": 2,
        "ak": {"type": tpm_identity["ak_type"], "public": tpm_identity["ak_public"]},
        "signature": {"alg": "ecdsa-sha256-p256", "value": signed["quote_sig"]},
        "quote": signed["quote"],
        "pcr": {"bank": "sha256", "selection": [0, 2, 4, 7]},
    }


def _boot_vars(client, *, mac=None, hostname=None, nonce=None, quote=None,
               quote_sig=None, attestation=None, format_="ipxe"):
    params = {"format": format_}
    if mac:
        params["mac"] = mac
    if hostname:
        params["hostname"] = hostname
    if nonce:
        params["nonce"] = nonce
    if quote:
        params["quote"] = quote
    if quote_sig:
        params["quote_sig"] = quote_sig
    if attestation is not None:
        params["attestation"] = (json.dumps(attestation)
                                 if isinstance(attestation, dict) else attestation)
    return client.get("/boot-vars", params=params)


class TestAttestationChain:
    """TPM quote 验签：有效证明放行，重放/错签/跨 MAC 拒绝。"""

    def test_valid_quote_allows_boot_vars(self, client, auth_headers, tpm_identity):
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonce = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         **_quote(tpm_identity, nonce))
        assert res.status_code == 200
        assert "set menu-default reboot" in res.text  # 无盘 worker → 默认 reboot 循环
        assert "set menu-timeout" in res.text

    def test_replay_nonce_rejected(self, client, auth_headers, tpm_identity):
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonce = _challenge(client)
        params = _quote(tpm_identity, nonce)
        assert _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                          **params).status_code == 200
        # 同一 nonce + quote 重放 → 拒绝（nonce 一次性，取出即删）
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce, **params)
        assert res.status_code == 200
        assert EMPTY_SCRIPT in res.text
        ops = client.get("/operations", params={"mac": MAC_A}, headers=auth_headers).json()["entries"]
        assert any(e["op"] == "boot_vars.credential" and e["status"] == "rejected"
                   and e.get("reason") == "nonce_invalid" for e in ops)

    def test_new_challenge_keeps_outstanding_nonce_valid(self, client, auth_headers, tpm_identity):
        """无鉴权 challenge 不能再顶掉设备已持有的 nonce（引导 DoS 回归）。"""
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonces = [_challenge(client) for _ in range(12)]
        assert len(set(nonces)) == 12
        # 超过旧 8 槽上限后，最早与最新的 nonce 仍然都可用
        for nonce in (nonces[0], nonces[-1]):
            res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                             **_quote(tpm_identity, nonce))
            assert "set menu-default reboot" in res.text

    def test_tampered_expired_or_future_nonce_rejected(self, client, auth_headers, tpm_identity):
        """无状态签名校验：改字节/过期/未来时间戳均拒绝，且不产生可用引导。"""
        import time as _time
        from control_plane.app.trust import trust as trust_mod

        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        valid = _challenge(client)
        tampered = ("0" if valid[0] != "0" else "1") + valid[1:]
        assert tampered != valid
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=tampered,
                         **_quote(tpm_identity, tampered))
        assert EMPTY_SCRIPT in res.text

        def forged(offset: int) -> str:
            payload = (int(_time.time()) + offset).to_bytes(4, "big") + os.urandom(12)
            tag = trust_mod._nonce_tag(MAC_A, payload)
            return (payload + tag).hex()

        for offset in (-trust_mod.CHALLENGE_NONCE_TTL_SECONDS - 5, 60):
            nonce = forged(offset)
            res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                             **_quote(tpm_identity, nonce))
            assert EMPTY_SCRIPT in res.text

    def test_nonce_invalid_after_process_key_rotation(
            self, client, auth_headers, tpm_identity, monkeypatch):
        """控制面重启（进程 nonce 密钥轮换）后旧 nonce 全部失效，消费缓存丢失也不可重放。"""
        import secrets
        from control_plane.app.trust import trust as trust_mod

        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonce = _challenge(client)
        monkeypatch.setattr(trust_mod, "_NONCE_PROCESS_KEY", secrets.token_bytes(32))
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         **_quote(tpm_identity, nonce))
        assert EMPTY_SCRIPT in res.text

    def test_bogus_nonce_does_not_clear_pending_nonce(self, client, auth_headers, tpm_identity):
        """错误 nonce 只失败自身，不得清空设备的待用 nonce。"""
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonce = _challenge(client)
        bogus = "00" * 32
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=bogus,
                         **_quote(tpm_identity, bogus))
        assert EMPTY_SCRIPT in res.text
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         **_quote(tpm_identity, nonce))
        assert "set menu-default reboot" in res.text

    def test_wrong_signature_rejected(self, client, auth_headers, tpm_identity):
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonce = _challenge(client)
        # 用另一把私钥对同一 quote 签名（错误密钥）
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec as ecm
        signed = _quote(tpm_identity, nonce)
        other = ecm.generate_private_key(ecm.SECP256R1())
        bad_sig = other.sign(bytes.fromhex(signed["quote"]), ecm.ECDSA(hashes.SHA256())).hex()
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         quote=signed["quote"], quote_sig=bad_sig)
        assert res.status_code == 200
        assert EMPTY_SCRIPT in res.text
        ops = client.get("/operations", params={"mac": MAC_A}, headers=auth_headers).json()["entries"]
        assert any(e["op"] == "boot_vars.credential" and e["status"] == "rejected"
                   and e.get("reason") == "quote_invalid" for e in ops)

    def test_quote_for_other_mac_rejected(self, client, auth_headers, tpm_identity):
        _claim_and_bind(client, auth_headers, tpm_identity)
        client.get("/devices/report", params={"mac": MAC_B, **tpm_identity["report_params"]})
        nonce_b = _challenge(client, MAC_B)
        # 用 MAC_B 的 nonce 请求 MAC_A：nonce 绑定 MAC，跨设备不可用
        res = _boot_vars(client, mac=MAC_A, nonce=nonce_b, **_quote(tpm_identity, nonce_b))
        assert res.status_code == 200
        assert EMPTY_SCRIPT in res.text
        ops = client.get("/operations", params={"mac": MAC_A}, headers=auth_headers).json()["entries"]
        assert any(e["op"] == "boot_vars.credential" and e["status"] == "rejected"
                   and e.get("reason") == "nonce_invalid" for e in ops)

    def test_v2_envelope_allows_and_records(self, client, auth_headers, tpm_identity):
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonce = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         attestation=_envelope(tpm_identity, nonce))
        assert "set menu-default reboot" in res.text
        dev = client.get(f"/devices/{MAC_A}", headers=auth_headers).json()
        assert dev["attestation"]["state"] == "proven"
        assert dev["attestation"]["version"] == 2
        assert dev["attestation"]["algorithm"] == "ecdsa-sha256-p256"
        ops = client.get("/operations", params={"mac": MAC_A}, headers=auth_headers).json()["entries"]
        entry = next(e for e in ops if e["op"] == "device.attest" and e["status"] == "ok")
        assert entry["version"] == 2
        assert entry["alg"] == "ecdsa-sha256-p256"

    def test_v1_records_version_one(self, client, auth_headers, tpm_identity):
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonce = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         **_quote(tpm_identity, nonce))
        assert "set menu-default reboot" in res.text
        dev = client.get(f"/devices/{MAC_A}", headers=auth_headers).json()
        assert dev["attestation"]["version"] == 1
        assert dev["attestation"]["algorithm"] == "ecdsa-sha256-p256"

    def test_v2_algorithm_mismatch_rejected_without_consuming_nonce(
            self, client, auth_headers, tpm_identity):
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonce = _challenge(client)
        envelope = _envelope(tpm_identity, nonce)
        envelope["signature"]["alg"] = "rsassa-pkcs1v15-sha256-2048"
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         attestation=envelope)
        assert EMPTY_SCRIPT in res.text
        ops = client.get("/operations", params={"mac": MAC_A}, headers=auth_headers).json()["entries"]
        assert any(e["op"] == "boot_vars.credential" and e["status"] == "rejected"
                   and e.get("reason") == "algorithm_unsupported" for e in ops)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         attestation=_envelope(tpm_identity, nonce))
        assert "set menu-default reboot" in res.text

    def test_v2_unknown_version_rejected_without_consuming_nonce(
            self, client, auth_headers, tpm_identity):
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonce = _challenge(client)
        envelope = _envelope(tpm_identity, nonce)
        envelope["version"] = 3
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         attestation=envelope)
        assert EMPTY_SCRIPT in res.text
        ops = client.get("/operations", params={"mac": MAC_A}, headers=auth_headers).json()["entries"]
        assert any(e["op"] == "boot_vars.credential" and e["status"] == "rejected"
                   and e.get("reason") == "quote_invalid" for e in ops)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         attestation=_envelope(tpm_identity, nonce))
        assert "set menu-default reboot" in res.text

    def test_v2_mixed_with_v1_fields_rejected(self, client, auth_headers, tpm_identity):
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonce = _challenge(client)
        signed = _quote(tpm_identity, nonce)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         quote=signed["quote"], quote_sig=signed["quote_sig"],
                         attestation=_envelope(tpm_identity, nonce))
        assert EMPTY_SCRIPT in res.text


class TestEnforcement:
    """强制开关：默认开启，无 AK/无证明设备一律拒绝（已绑定也不放行）；显式关闭时放行。"""

    def test_enforcement_rejects_missing_mac(self, client, auth_headers):
        """仅 hostname、无 mac：强制开启后不再放行（报告 F-01 的入口）。"""
        res = client.post("/workers", json={"hostname": "worker-09"}, headers=auth_headers)
        assert res.status_code == 201, res.text
        worker_id = res.json()["worker_id"]
        client.put("/settings/enforcement", json={"enabled": True}, headers=auth_headers)
        res = _boot_vars(client, hostname="worker-09")
        assert res.status_code == 200
        assert EMPTY_SCRIPT in res.text
        ops = client.get("/operations", params={"q": worker_id},
                         headers=auth_headers).json()["entries"]
        assert any(e["op"] == "boot_vars.credential" and e["status"] == "rejected"
                   and e.get("reason") == "missing_mac" for e in ops)

    def test_enforcement_rejects_no_ak_even_bound(self, client, auth_headers):
        _bind_without_ak(client, auth_headers)
        client.put("/settings/enforcement", json={"enabled": True}, headers=auth_headers)
        res = _boot_vars(client, mac=MAC_B)
        assert res.status_code == 200
        assert EMPTY_SCRIPT in res.text
        ops = client.get("/operations", params={"mac": MAC_B}, headers=auth_headers).json()["entries"]
        assert any(e["op"] == "boot_vars.credential" and e["status"] == "rejected"
                   and e.get("reason") == "ak_unregistered" for e in ops)

    def test_enforcement_rejects_missing_quote(self, client, auth_headers, tpm_identity):
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        client.put("/settings/enforcement", json={"enabled": True}, headers=auth_headers)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname)  # 无 nonce/quote
        assert res.status_code == 200
        assert EMPTY_SCRIPT in res.text
        ops = client.get("/operations", params={"mac": MAC_A}, headers=auth_headers).json()["entries"]
        assert any(e["op"] == "boot_vars.credential" and e["status"] == "rejected"
                   and e.get("reason") == "quote_invalid" for e in ops)

    def test_enforcement_allows_missing_hostname(self, client, auth_headers, tpm_identity):
        """证明只绑定 nonce：DHCP 未提供 hostname 时不再阻断引导。"""
        _claim_and_bind(client, auth_headers, tpm_identity)
        client.put("/settings/enforcement", json={"enabled": True}, headers=auth_headers)
        nonce = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, nonce=nonce, **_quote(tpm_identity, nonce))  # 无 hostname
        assert res.status_code == 200
        assert "set menu-default" in res.text

    def test_enforcement_allows_valid_quote(self, client, auth_headers, tpm_identity):
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        client.put("/settings/enforcement", json={"enabled": True}, headers=auth_headers)
        nonce = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         **_quote(tpm_identity, nonce))
        assert res.status_code == 200
        assert "set menu-default" in res.text

    def test_disabled_allows_no_ak(self, client, auth_headers):
        # 显式关闭（过渡/排障）：无 AK 已绑定设备照现状放行
        client.put("/settings/enforcement", json={"enabled": False}, headers=auth_headers)
        _bind_without_ak(client, auth_headers)
        res = _boot_vars(client, mac=MAC_B)
        assert res.status_code == 200
        assert "set menu-default" in res.text


class TestBootVarsProjection:
    """boot-vars 注入投影：未注册/池中/绑定 worker 的分支语义。"""

    def test_unregistered_device_gets_empty_script(self, client):
        res = _boot_vars(client, mac="00:99:88:77:66:55")
        assert res.status_code == 200
        assert EMPTY_SCRIPT in res.text

    def test_pooled_device_gets_reboot_payload(self, client, auth_headers, tpm_identity):
        client.post("/settings/enrollment-window", json={"ttl_minutes": 30}, headers=auth_headers)
        client.get("/devices/report", params={"mac": MAC_A, **tpm_identity["report_params"]})
        res = _boot_vars(client, mac=MAC_A)
        assert res.status_code == 200
        assert "set menu-default reboot" in res.text  # 池中未绑定：reboot 循环等待绑定
        body = _boot_vars(client, mac=MAC_A, format_="json").json()
        assert body["menu_default"] == "reboot"
        assert "worker_id" not in body

    def test_revoked_device_gets_empty_script(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        client.delete(f"/devices/{MAC_A}", headers=auth_headers)
        res = _boot_vars(client, mac=MAC_A)
        assert res.status_code == 200
        assert EMPTY_SCRIPT in res.text

    def test_unbound_other_device_gets_empty_script(self, client, auth_headers, tpm_identity):
        # 防冒领：绑定 worker-01 的设备是 MAC_A，MAC_C 带 worker-01 hostname 请求 → 拒绝
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity, mac=MAC_A)
        client.post("/settings/enrollment-window", json={"ttl_minutes": 30}, headers=auth_headers)
        client.get("/devices/report", params={"mac": MAC_C, **tpm_identity["report_params"]})
        res = _boot_vars(client, mac=MAC_C, hostname=hostname)
        assert res.status_code == 200
        assert EMPTY_SCRIPT in res.text

    def test_hostname_only_allowed_when_disabled(self, client, auth_headers):
        # 无 mac（仅 hostname）：显式关闭开关时放行菜单变量，但不注入凭据（凭据只认证明）
        res = client.post("/workers", json={"hostname": "worker-09"}, headers=auth_headers)
        assert res.status_code == 201, res.text
        client.put("/settings/enforcement", json={"enabled": False}, headers=auth_headers)
        res = _boot_vars(client, hostname="worker-09")
        assert res.status_code == 200
        assert "set menu-default reboot" in res.text

    def test_format_validation(self, client):
        assert _boot_vars(client, format_="xml").status_code == 400

    def test_json_format(self, client, auth_headers, tpm_identity):
        hostname, worker_id = _claim_and_bind(client, auth_headers, tpm_identity)
        nonce = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         format_="json", **_quote(tpm_identity, nonce))
        assert res.status_code == 200
        body = res.json()
        assert body["worker_id"] == worker_id
        assert body["menu_default"] == "reboot"
        assert body["menu_timeout"] > 0

    def test_unregistered_json_omits_worker_id(self, client):
        res = _boot_vars(client, mac="00:99:88:77:66:55", format_="json")
        assert res.status_code == 200
        assert res.json() == {}


class TestBootVarsWithDisk:
    """绑定 + 建盘后的完整注入投影（mock AgentClient 走全链路）。"""

    def test_bound_worker_with_disk_projects_iscsi(self, client, auth_headers, tpm_identity, mock_agent_client):
        # 注册 agent（role.disk）+ mock client → 建盘 → 验签后投影 iqn/server/sep
        client.post("/agents", json={
            "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
            "role": {"disk": True, "cd": False}, "tags": ["storage", "stgt"],
        }, headers=auth_headers)
        hostname, worker_id = _claim_and_bind(client, auth_headers, tpm_identity, mac=MAC_A)
        res = client.post(f"/workers/{worker_id}/luns/disk", json={
            "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
        }, headers=auth_headers)
        assert res.status_code == 201, res.text
        assert res.json()["state"] == "ready"
        disk = res.json()["disks"][0]

        nonce = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         **_quote(tpm_identity, nonce))
        assert res.status_code == 200
        assert f"set disk-nqn {disk['nqn']}" in res.text  # 完整盘 NQN 原样下发（盘记录权威值）
        assert "set base-nqn" not in res.text  # 不再下发前缀，固件不重拼
        assert "set base-iqn iqn.2026-07.com.test" in res.text  # base-iqn 为前缀，worker 后缀由 iPXE 拼装
        assert "set storager-ip a1b2c3d4e5f6" in res.text  # storager_ip 缺省回退 base_url 主机名
        assert "set iscsi-sep :::1:" in res.text  # stgt 后端差异连接符
        assert "set os ubuntu" in res.text  # 盘 os 投影（默认盘 = 唯一盘）
        assert "set menu-default boot-os" in res.text  # 单盘建盘自动成为默认盘 → 通用 OS 项

    def test_backend_from_capabilities_not_stale_tags(self, client, auth_headers, tpm_identity, mock_agent_client):
        """后端类型以 Agent 自报的能力为准，登记信息里的过期标签不得覆盖实况。

        回归：原实现优先读 agents.yml 的 tags（命中即返回），标签与实况漂移时按过期值拼连接符。
        此处注册时 tags 带陈旧的 nvmet，Agent /capabilities 实报 stgt → 必须按 stgt 拼（发 iscsi-sep）。
        """
        client.post("/agents", json={
            "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
            "role": {"disk": True, "cd": False}, "tags": ["storage", "nvmet"],
        }, headers=auth_headers)
        hostname, worker_id = _claim_and_bind(client, auth_headers, tpm_identity, mac=MAC_A)
        res = client.post(f"/workers/{worker_id}/luns/disk", json={
            "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
        }, headers=auth_headers)
        assert res.status_code == 201, res.text

        nonce = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         **_quote(tpm_identity, nonce))
        assert res.status_code == 200
        assert "set iscsi-sep :::1:" in res.text  # mock capabilities 实报 stgt，压过陈旧的 nvmet 标签

    def test_disabled_agent_still_projects_boot_vars(self, client, auth_headers, tpm_identity, mock_agent_client):
        """enabled=排空语义的边界回归：停用只拦新增，存量盘的引导投影照常
        （storager_ip_for 无 enabled 守卫是裁定的一部分，不是遗漏）。"""
        client.post("/agents", json={
            "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
            "role": {"disk": True, "cd": False}, "tags": ["storage", "stgt"],
        }, headers=auth_headers)
        hostname, worker_id = _claim_and_bind(client, auth_headers, tpm_identity, mac=MAC_A)
        res = client.post(f"/workers/{worker_id}/luns/disk", json={
            "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
        }, headers=auth_headers)
        assert res.status_code == 201, res.text
        disk = res.json()["disks"][0]
        res = client.put("/agents/a1b2c3d4e5f6", json={
            "base_url": "http://a1b2c3d4e5f6:8000", "role": {"disk": True, "cd": False},
            "tags": ["storage"], "enabled": False,
        }, headers=auth_headers)
        assert res.status_code == 200

        nonce = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         **_quote(tpm_identity, nonce))
        assert res.status_code == 200
        assert "set storager-ip a1b2c3d4e5f6" in res.text  # 存量盘照常投影
        assert f"set disk-nqn {disk['nqn']}" in res.text

    def test_default_disk_projects_boot_vars(self, client, auth_headers, tpm_identity, mock_agent_client):
        client.post("/agents", json={
            "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
            "role": {"disk": True, "cd": False}, "tags": ["storage", "stgt"],
        }, headers=auth_headers)
        hostname, worker_id = _claim_and_bind(client, auth_headers, tpm_identity, mac=MAC_A)
        disk = client.post(f"/workers/{worker_id}/luns/disk", json={
            "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
        }, headers=auth_headers).json()["disks"][0]
        os_tag = disk["os_tag"]
        res = client.put(f"/workers/{worker_id}/default-disk", json={"disk": os_tag},
                         headers=auth_headers)
        assert res.status_code == 200, res.text
        assert res.json()["default_disk"] == os_tag

        nonce = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         **_quote(tpm_identity, nonce))
        # 2026-08-30 MAIN MENU 动态化：default_disk 归一到通用项 boot-os，os/disk-nqn 投影默认盘身份
        assert "set menu-default boot-os" in res.text
        assert "set os ubuntu" in res.text
        assert f"set disk-nqn {disk['nqn']}" in res.text
        assert "set os-tag" not in res.text  # NQN 已完整下发，不再暴露后缀
        assert "set os-version" not in res.text  # 无版本 → 不下发
        # boot.menu_default > default_disk 推导链：显式 menu_default 覆盖 default_disk
        client.put(f"/workers/{worker_id}/default-disk", json={"menu_default": "config"},
                   headers=auth_headers)
        nonce2 = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce2,
                         **_quote(tpm_identity, nonce2))
        assert "set menu-default config" in res.text  # 覆盖生效（压过 boot-os）
        assert f"set menu-timeout {settings.boot_menu_timeout}" in res.text  # 非 reboot → 常规超时
        # 覆盖只改自动选中项：盘投影内容仍在（菜单里 boot-os 项可手动选）
        assert "set os ubuntu" in res.text
        assert f"set disk-nqn {disk['nqn']}" in res.text

    def test_default_disk_projects_os_version(self, client, auth_headers, tpm_identity, mock_agent_client):
        """带版本的默认盘：boot-vars 投影 os-version（menu 侧 os-label 拼版本展示）。"""
        client.post("/agents", json={
            "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
            "role": {"disk": True, "cd": False}, "tags": ["storage", "stgt"],
        }, headers=auth_headers)
        hostname, worker_id = _claim_and_bind(client, auth_headers, tpm_identity, mac=MAC_A)
        disk = client.post(f"/workers/{worker_id}/luns/disk", json={
            "type": "master", "os": "ubuntu", "os_version": "24.04", "name": "ubuntu-24.04-master",
        }, headers=auth_headers).json()["disks"][0]
        client.put(f"/workers/{worker_id}/default-disk", json={"disk": disk["os_tag"]},
                   headers=auth_headers)

        nonce = _challenge(client)
        res = _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                         **_quote(tpm_identity, nonce))
        assert "set menu-default boot-os" in res.text
        assert "set os ubuntu" in res.text
        assert "set os-version 24.04" in res.text
        assert f"set disk-nqn {disk['nqn']}" in res.text


class TestDeviceBindingAuthority:
    """设备台账 bound_worker_id 是绑定权威；hostname/dnsmasq 投影只作回退，不得反向覆盖。"""

    def test_device_binding_beats_stale_dnsmasq_projection(self, client, auth_headers, tpm_identity):
        # 设备台账（权威）绑定到 hostname worker-01；伪造滞后的 dnsmasq 投影指向 worker-02
        hostname, worker_id = _claim_and_bind(client, auth_headers, tpm_identity, mac=MAC_A)
        res = client.post("/workers", json={"hostname": "worker-02"}, headers=auth_headers)
        assert res.status_code == 201, res.text
        settings.dnsmasq_hosts_file.write_text(f"{MAC_A},worker-02\n", encoding="utf-8")
        # 关闭验签强制，单独验证绑定权威（默认开启时该请求会因缺证明被拒）
        client.put("/settings/enforcement", json={"enabled": False}, headers=auth_headers)
        res = _boot_vars(client, mac=MAC_A, hostname="worker-02")
        assert res.status_code == 200
        assert f"# boot vars for {worker_id}" in res.text

    def test_hostname_lookup_does_not_fallback_to_worker_id(self):
        from control_plane.app.boot.routes import _find_worker_by_hostname

        workers = {"0a1b2c3d4e5f": {"hostname": "worker-01"}}
        assert _find_worker_by_hostname(workers, "0a1b2c3d4e5f") is None
        found = _find_worker_by_hostname(workers, "worker-01")
        assert found is not None and found[0] == "0a1b2c3d4e5f"


class TestBaselineApproval:
    """PCR 基线：首次 TOFU 记录，变化拒绝并留待批摘要，管理员批准后放行。"""

    def _prove(self, client, tpm_identity, hostname, digest=None):
        nonce = _challenge(client)
        signed = tpm_identity["quote"](nonce, digest) if digest else tpm_identity["quote"](nonce)
        return _boot_vars(client, mac=MAC_A, hostname=hostname, nonce=nonce,
                          quote=signed["quote"], quote_sig=signed["quote_sig"])

    def test_tofu_baseline_then_mismatch_then_approve(self, client, auth_headers, tpm_identity):
        hostname, _worker_id = _claim_and_bind(client, auth_headers, tpm_identity)

        res = self._prove(client, tpm_identity, hostname)
        assert "set menu-default reboot" in res.text
        dev = client.get(f"/devices/{MAC_A}", headers=auth_headers).json()
        assert dev["pcr_baseline"]["digest_sha256"] == tpm_identity["digest"]
        assert dev["pcr_baseline"]["selection"] == [0, 2, 4, 7]
        assert dev["attestation"]["state"] == "proven"
        assert dev["attestation"]["last_reason"] is None

        changed = "cd" * 32
        res = self._prove(client, tpm_identity, hostname, digest=changed)
        assert EMPTY_SCRIPT in res.text
        dev = client.get(f"/devices/{MAC_A}", headers=auth_headers).json()
        assert dev["attestation"]["state"] == "mismatch"
        assert dev["attestation"]["last_reason"] == "pcr_mismatch"
        assert dev["attestation"]["pending_digest"] == changed
        assert dev["pcr_baseline"]["digest_sha256"] == tpm_identity["digest"]  # 基线不动
        ops = operations_text()
        assert '"device.attest", "status": "ok"' in ops
        assert '"device.attest", "status": "failed"' in ops and '"pcr_mismatch"' in ops

        res = client.post(f"/devices/{MAC_A}/approve-baseline", headers=auth_headers)
        assert res.status_code == 200, res.text
        approved = res.json()
        assert approved["pcr_baseline"]["digest_sha256"] == changed
        assert "pending_digest" not in approved["attestation"]
        ops = operations_text()
        assert '"device.pcr_baseline.approve"' in ops and changed in ops

        res = self._prove(client, tpm_identity, hostname, digest=changed)
        assert "set menu-default reboot" in res.text
        dev = client.get(f"/devices/{MAC_A}", headers=auth_headers).json()
        assert dev["attestation"]["state"] == "proven"

    def test_approve_without_pending_conflicts(self, client, auth_headers, tpm_identity):
        _claim_and_bind(client, auth_headers, tpm_identity)
        res = client.post(f"/devices/{MAC_A}/approve-baseline", headers=auth_headers)
        assert res.status_code == 409

    def test_approve_unknown_device(self, client, auth_headers):
        res = client.post(f"/devices/{MAC_B}/approve-baseline", headers=auth_headers)
        assert res.status_code == 404

    def test_approve_revoked_device(self, client, auth_headers):
        assert client.post("/devices", json={"mac": MAC_A}, headers=auth_headers).status_code == 201
        assert client.delete(f"/devices/{MAC_A}", headers=auth_headers).status_code == 200
        res = client.post(f"/devices/{MAC_A}/approve-baseline", headers=auth_headers)
        assert res.status_code == 403


def test_menu_default_derivation_prefers_explicit_override():
    """menu_default 推导：显式覆盖 > default_disk(boot-os) > reboot。"""
    from control_plane.app.boot.routes import _menu_default_for

    assert _menu_default_for({"boot": {"menu_default": "config"}, "default_disk": "abc"}) == "config"
    assert _menu_default_for({"boot": {"menu-default": "exit"}, "default_disk": "abc"}) == "exit"
    assert _menu_default_for({"default_disk": "abc"}) == "boot-os"
    assert _menu_default_for({}) == "reboot"
