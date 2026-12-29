"""NVMe-oF 认证凭据端点测试（C1）：DHHC-1 自检矩阵、CRUD、幂等、鉴权、审计不泄露密钥本体。"""

import base64
import json
import logging
import zlib

import pytest

from control_plane.app.core.config import settings
from control_plane.app.fleet.credentials import _derive_tls_psk, _generate_dhhc1, _secret_hash, _validate_dhhc1
from db_helpers import operations_text, credentials_doc

MAC_A = "00:11:22:33:44:55"


def make_secret(key: bytes = b"0123456789abcdef0123456789abcdef") -> str:
    """生成合法 DHHC-1 密钥（蓝图 2.1 契约：DHHC-1:01:<base64(key+CRC32 小端终值)>）。"""
    return "DHHC-1:01:" + base64.b64encode(key + zlib.crc32(key).to_bytes(4, "little")).decode()


def _create_worker(client, auth_headers, hostname: str = "worker-01") -> str:
    res = client.post("/workers", json={"hostname": hostname}, headers=auth_headers)
    assert res.status_code == 201, res.text
    return res.json()["worker_id"]


# ============================ DHHC-1 自检矩阵 ============================


def test_validate_dhhc1_accepts_valid():
    _validate_dhhc1(make_secret())
    # 64 字节密钥（SHA-512 形态，68 总长）同样合法
    _validate_dhhc1(make_secret(b"k" * 64))


@pytest.mark.parametrize(
    "bad",
    [
        "DHHC-2:01:AAAA",            # 前缀错误
        "DHHC-1:01",                 # 无 base64 段
        "DHHC-1:1:" + base64.b64encode(b"x" * 36).decode(),   # 类型一位数
        "DHHC-1:01:" + base64.b64encode(b"x" * 16).decode(),  # 长度错（16 字节）
        "DHHC-1:01:" + base64.b64encode(b"x" * 40).decode(),  # 长度错（40 字节）
        "DHHC-1:01:@@@",             # base64 非法字符
        "DHHC-1:01:" + base64.b64encode(b"x" * 36).decode(),  # CRC 非终值
        "not-a-secret",              # 无前缀
    ],
)
def test_validate_dhhc1_rejects_invalid(bad):
    with pytest.raises(ValueError):
        _validate_dhhc1(bad)


def test_secret_hash_prefix_audit_only():
    secret = make_secret()
    h = _secret_hash(secret)
    assert h.startswith("sha256:")
    assert len(h) == len("sha256:") + 64


# ============================ API 端点 ============================


def test_set_get_delete_roundtrip(client, auth_headers):
    worker_id = _create_worker(client, auth_headers)
    secret = make_secret()

    res = client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
                     headers=auth_headers)
    assert res.status_code == 200
    meta = res.json()
    assert meta["exists"] is True
    assert meta["secret_hash"].startswith("sha256:")
    assert "secret" not in meta

    # GET 不返回明文，只给哈希前缀
    res = client.get(f"/workers/{worker_id}/credential", headers=auth_headers)
    assert res.status_code == 200
    assert res.json()["secret_hash"] == meta["secret_hash"]
    assert secret not in res.text

    # 落盘文件含明文（注入必需）与哈希
    data = credentials_doc()
    assert secret in json.dumps(data)
    assert "sha256:" in json.dumps(data)

    res = client.delete(f"/workers/{worker_id}/credential", headers=auth_headers)
    assert res.status_code == 200
    assert res.json()["deleted"] is True

    res = client.get(f"/workers/{worker_id}/credential", headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert body["worker_id"] == worker_id and body["exists"] is False
    # 无盘 worker：无推送目标（push 投影 result=none）
    assert body["push"] == {"result": "none", "updated_at": None, "agents": []}

    # 删除后再删 → 404
    res = client.delete(f"/workers/{worker_id}/credential", headers=auth_headers)
    assert res.status_code == 404


def test_set_credential_worker_not_found(client, auth_headers):
    res = client.put("/workers/deadbeef0000/credential", json={"secret": make_secret()},
                     headers=auth_headers)
    assert res.status_code == 404


def test_set_credential_invalid_rejected(client, auth_headers):
    worker_id = _create_worker(client, auth_headers)
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": "DHHC-1:01:AAAA"},
                     headers=auth_headers)
    assert res.status_code == 422
    # 非法格式不落盘
    if credentials_doc()["credentials"]:
        assert worker_id not in credentials_doc()["credentials"]


def test_set_credential_idempotent(client, auth_headers):
    worker_id = _create_worker(client, auth_headers)
    secret = make_secret()
    first = client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
                       headers=auth_headers).json()
    second = client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
                        headers=auth_headers).json()
    assert second["updated_at"] == first["updated_at"]
    assert second["created_at"] == first["created_at"]

    # 换新密钥 → updated_at 变化，created_at 保留
    new_secret = make_secret(b"y" * 32)
    third = client.put(f"/workers/{worker_id}/credential", json={"secret": new_secret},
                       headers=auth_headers).json()
    assert third["updated_at"] != first["updated_at"]
    assert third["created_at"] == first["created_at"]


def test_credential_requires_auth(client, auth_headers, monkeypatch):
    """无凭据 401（关闭开发模式；认证器链行为见 test_auth.py）。"""
    worker_id = _create_worker(client, auth_headers)
    monkeypatch.setenv("HEXCHORA_CP_INSECURE", "")
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()})
    assert res.status_code == 401


def test_credential_audit_no_secret(client, auth_headers):
    worker_id = _create_worker(client, auth_headers)
    secret = make_secret()
    client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
               headers=auth_headers)
    client.get(f"/workers/{worker_id}/credential", headers=auth_headers)
    client.delete(f"/workers/{worker_id}/credential", headers=auth_headers)

    ops = operations_text()
    assert "credential.set" in ops
    assert "credential.get" in ops
    assert "credential.revoke" in ops
    assert secret not in ops  # 审计不记密钥本体


# ============================ C2：/boot-vars 注入（按 Worker 跟盘） ============================


def _bound_worker(client, auth_headers, register_claimed_device, hostname="worker-01", mac=MAC_A):
    """设备认领入池 + 绑定 worker（一对一）。"""
    register_claimed_device(mac)
    res = client.post("/workers", json={"hostname": hostname, "mac": mac},
                      headers=auth_headers)
    assert res.status_code == 201, res.text
    return res.json()["worker_id"]


def _bind_existing_worker(client, auth_headers, register_claimed_device, worker_id, mac=MAC_A):
    """设备认领入池 + 显式绑定已存在 worker（bind 端点是凭据推送触发点，create_worker 内部绑定不推送）。"""
    register_claimed_device(mac)
    res = client.post(f"/devices/{mac}/bind", params={"worker_id": worker_id},
                      headers=auth_headers)
    assert res.status_code == 200
    return worker_id


def test_boot_vars_injects_nvmeof_secret(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
):
    worker_id = _bound_worker(client, auth_headers, register_claimed_device)
    # 建盘（Host NQN 与盘 NQN 同域派生需盘 NQN：base = agent 上报的 capabilities.base_nqn）
    client.post("/agents", json={
        "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
        "role": {"disk": True, "cd": False}, "tags": ["storage", "stgt"],
    }, headers=auth_headers)
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    secret = make_secret()
    client.put(f"/workers/{worker_id}/credential", json={"secret": secret}, headers=auth_headers)

    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert f"set nvmeof-secret {secret}" in res.text
    # Host NQN 与盘 NQN 同域派生（_host_nqn_for，base = 盘 NQN 前缀），与 nvmet hosts/ 登记值一致
    assert f"set hostnqn nqn.2026-12.com.test:host.{worker_id}" in res.text

    # JSON 格式同样投影 nvmeof_secret / hostnqn / worker_id
    res = signed_boot_vars(MAC_A, "worker-01", format_="json")
    assert res.json()["worker_id"] == worker_id
    assert res.json()["nvmeof_secret"] == secret
    assert res.json()["hostnqn"] == f"nqn.2026-12.com.test:host.{worker_id}"


def _nvmet_port(trsvcid="4421", *, ready=True, adrfam="ipv4", traddr="0.0.0.0"):
    return {"port_id": "2", "trtype": "tcp", "trsvcid": trsvcid, "tsas": "tls1.3",
            "adrfam": adrfam, "traddr": traddr, "ready": ready}


@pytest.mark.parametrize("value", [
    "storage-node-1", "[fd00:80::10]", "fd00:80::10%eth0", " fd00:80::10", "", "fd00:80::10 ",
    "::ffff:192.168.80.10", "::", "::1", "fe80::1", "ff02::1",
    "127.0.0.1", "0.0.0.0", "169.254.1.1", "224.0.0.1",
])
def test_storager_ip_projection_rejects_non_literals(value):
    from control_plane.app.boot.routes import _storager_ip_projection

    assert _storager_ip_projection(value) is None


def test_storager_ip_projection_normalizes_literals():
    from control_plane.app.boot.routes import _storager_ip_projection

    assert _storager_ip_projection("192.168.80.10") == ("ipv4", "192.168.80.10")
    assert _storager_ip_projection("fd00:0000::10") == ("ipv6", "[fd00::10]")
    assert _storager_ip_projection("2001:0db8::10") == ("ipv6", "[2001:db8::10]")


def _setup_worker_with_disk(
    client, auth_headers, register_claimed_device, mock_agent_client,
    *, backend="nvmet", port=None, credential=True, storager_ip=None,
):
    """认领入池 + 绑定 worker + 注册 agent + 建默认盘 + 设凭据；返回 (worker_id, secret)。

    `port` 非空时作为 `capabilities.port` 上报（模拟 Agent 侧的数据面端口就绪态）；
    `credential=False` 时吊销认证密钥（模拟未绑定/已吊销——建盘会自动签发，须显式撤销）。
    nvmet 后端缺省登记 IPv4 字面量 storager_ip；stgt/lio 缺省走 base_url 主机名回退。
    """
    worker_id = _bound_worker(client, auth_headers, register_claimed_device)
    if storager_ip is None and backend == "nvmet":
        storager_ip = "192.168.80.10"
    agent = {
        "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
        "role": {"disk": True, "cd": False}, "tags": ["storage"],
    }
    if storager_ip:
        agent["storager_ip"] = storager_ip
    client.post("/agents", json=agent, headers=auth_headers)
    caps = {"base_nqn": "nqn.2026-12.com.test", "cd": False, "backend": backend}
    if port is not None:
        caps["port"] = port
    mock_agent_client.capabilities = lambda: caps
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    secret = make_secret()
    if credential:
        client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
                   headers=auth_headers)
    else:
        # 建盘即自动签发（_issue_credential），故「无密钥」要靠显式吊销达成
        client.delete(f"/workers/{worker_id}/credential", headers=auth_headers)
    return worker_id, secret


def test_boot_vars_injects_nvmeof_tls_when_data_port_ready(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
):
    """nvmet 后端 + 数据面端口就绪 → 下发 nvmeof-tls-psk（密钥纯函数派生）、nvmeof-tls-port
    与数据面地址族/URI 主机投影。"""
    worker_id, secret = _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet", port=_nvmet_port(),
    )

    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert f"set nvmeof-tls-psk {_derive_tls_psk(secret)}" in res.text
    assert "set nvmeof-tls-port 4421" in res.text
    assert "set storager-ip 192.168.80.10" in res.text
    assert "set data-plane-adrfam ipv4" in res.text
    assert "set storager-uri-host 192.168.80.10" in res.text

    res = signed_boot_vars(MAC_A, "worker-01", format_="json")
    assert res.json()["worker_id"] == worker_id
    assert res.json()["nvmeof_tls_psk"] == _derive_tls_psk(secret)
    assert res.json()["nvmeof_tls_port"] == "4421"
    assert res.json()["storager_ip"] == "192.168.80.10"
    assert res.json()["data_plane_adrfam"] == "ipv4"
    assert res.json()["storager_uri_host"] == "192.168.80.10"


def test_boot_vars_projects_ipv6_data_plane(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
):
    """IPv6 存储节点：storager-ip 保持裸地址，URI 主机为方括号形式，adrfam 为 ipv6。"""
    worker_id, secret = _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet", storager_ip="fd00:80::10",
        port=_nvmet_port(adrfam="ipv6", traddr="::"),
    )

    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert "set storager-ip fd00:80::10" in res.text
    assert "set storager-ip [fd00:80::10]" not in res.text
    assert "set data-plane-adrfam ipv6" in res.text
    assert "set storager-uri-host [fd00:80::10]" in res.text
    assert f"set nvmeof-tls-psk {_derive_tls_psk(secret)}" in res.text
    assert "set nvmeof-tls-port 4421" in res.text

    body = signed_boot_vars(MAC_A, "worker-01", format_="json").json()
    assert body["worker_id"] == worker_id
    assert body["storager_ip"] == "fd00:80::10"
    assert body["data_plane_adrfam"] == "ipv6"
    assert body["storager_uri_host"] == "[fd00:80::10]"
    assert body["nvmeof_tls_port"] == "4421"


def test_boot_vars_denies_boot_when_port_not_ready(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
):
    """nvmet 后端但数据面端口未就绪（ready=False）→ 拒绝下发引导变量（默认全链路加密，
    明文口已撤除，放行只会得到一条连不上的 root-path）。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet", port=_nvmet_port(ready=False),
    )

    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert "no per-worker boot vars found" in res.text
    assert "nvmeof-tls-port" not in res.text
    assert "nvmeof-secret" not in res.text
    ops = [json.loads(line) for line in operations_text().splitlines()]
    assert any(e["op"] == "boot_vars.encryption" and e["status"] == "denied"
               and e.get("reason") == "port_not_ready" for e in ops)


def test_boot_vars_denies_boot_without_credential(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
):
    """nvmet 后端但无认证密钥（未绑定/已吊销）→ 同样拒绝引导：无密钥即无 PSK，
    也就没有任何可用的加密路径。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet", credential=False, port=_nvmet_port(),
    )

    res = signed_boot_vars(MAC_A, "worker-01")
    assert "no per-worker boot vars found" in res.text
    assert "nvmeof-secret" not in res.text


def test_boot_vars_no_tls_for_non_nvmet_backend(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
):
    """非 nvmet 后端（stgt/lio 无 NVMe-oF TLS）→ 不下发 TLS 变量（即使上报了端口也忽略）。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="stgt", port=_nvmet_port(),
    )

    res = signed_boot_vars(MAC_A, "worker-01")
    assert "nvmeof-tls-psk" not in res.text
    assert "nvmeof-tls-port" not in res.text


@pytest.mark.parametrize(("backend", "separator"), [("stgt", ":::1:"), ("lio", "::::")])
def test_boot_vars_real_iscsi_backend_projects_separator(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
    caplog, backend, separator,
):
    """真实 stgt / lio 后端才投影对应连接符，且不产生“后端未知”告警。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client, backend=backend,
    )

    with caplog.at_level(logging.WARNING, logger="control-plane"):
        res = signed_boot_vars(MAC_A, "worker-01", format_="json")

    assert res.status_code == 200
    assert res.json()["iscsi_sep"] == separator
    assert not [r for r in caplog.records if "storage backend unknown" in r.getMessage()]


def test_boot_vars_iscsi_hostname_fallback_omits_data_plane_fields(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
):
    """iSCSI 节点 storager_ip 回退为 base_url 主机名时保持既有行为，不投影地址族/URI 主机。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client, backend="stgt",
    )

    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert "set storager-ip a1b2c3d4e5f6" in res.text
    assert "data-plane-adrfam" not in res.text
    assert "storager-uri-host" not in res.text
    body = signed_boot_vars(MAC_A, "worker-01", format_="json").json()
    assert body["storager_ip"] == "a1b2c3d4e5f6"
    assert "data_plane_adrfam" not in body
    assert "storager_uri_host" not in body


def test_boot_vars_iscsi_literal_ip_projects_data_plane_fields(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
):
    """iSCSI 节点登记字面量 IP 时同样投影地址族与 URI 主机。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="lio", storager_ip="fd00:80::10", port=_nvmet_port(adrfam="ipv6"),
    )

    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert "set storager-ip fd00:80::10" in res.text
    assert "set data-plane-adrfam ipv6" in res.text
    assert "set storager-uri-host [fd00:80::10]" in res.text
    assert "nvmeof-tls-port" not in res.text
    body = signed_boot_vars(MAC_A, "worker-01", format_="json").json()
    assert body["iscsi_sep"] == "::::"
    assert body["data_plane_adrfam"] == "ipv6"
    assert body["storager_uri_host"] == "[fd00:80::10]"


@pytest.mark.parametrize(("storager_ip", "adrfam", "traddr"), [
    ("192.168.80.10", "ipv6", "::"),
    ("fd00:80::10", "ipv4", "0.0.0.0"),
])
def test_boot_vars_denies_data_plane_family_mismatch(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
    storager_ip, adrfam, traddr,
):
    """Agent 端口地址族与节点 storager_ip 派生家族不一致 → 拒绝引导并记审计。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet", storager_ip=storager_ip,
        port=_nvmet_port(adrfam=adrfam, traddr=traddr),
    )

    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert "no per-worker boot vars found" in res.text
    assert "nvmeof-tls-port" not in res.text
    ops = [json.loads(line) for line in operations_text().splitlines()]
    assert any(e["op"] == "boot_vars.encryption" and e["status"] == "denied"
               and e.get("reason") == "data_plane_family_mismatch" for e in ops)


def test_boot_vars_denies_nonliteral_storager_ip_for_nvmet(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
):
    """nvmet 节点的 storager_ip 必须是裸 IP 字面量；主机名回退值拒绝引导。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet", storager_ip="storage-node-1", port=_nvmet_port(),
    )

    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert "no per-worker boot vars found" in res.text
    assert "nvmeof-tls-port" not in res.text
    ops = [json.loads(line) for line in operations_text().splitlines()]
    assert any(e["op"] == "boot_vars.encryption" and e["status"] == "denied"
               and e.get("reason") == "invalid_storager_ip" for e in ops)


@pytest.mark.parametrize("storager_ip", ["::", "::1", "fe80::1", "ff02::1"])
def test_boot_vars_denies_reserved_ipv6_storager_ip_for_nvmet(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
    monkeypatch, storager_ip,
):
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet", port=_nvmet_port(),
    )
    from control_plane.app.fleet.registry import registry as agents

    monkeypatch.setattr(agents, "storager_ip_for", lambda _agent_id: storager_ip)
    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert "no per-worker boot vars found" in res.text
    assert "nvmeof-tls-port" not in res.text
    ops = [json.loads(line) for line in operations_text().splitlines()]
    assert any(e["op"] == "boot_vars.encryption" and e["status"] == "denied"
               and e.get("reason") == "invalid_storager_ip" for e in ops)


@pytest.mark.parametrize("storager_ip", ["127.0.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0"])
def test_boot_vars_denies_reserved_ipv4_storager_ip_for_nvmet(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
    monkeypatch, storager_ip,
):
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet", port=_nvmet_port(),
    )
    from control_plane.app.fleet.registry import registry as agents

    monkeypatch.setattr(agents, "storager_ip_for", lambda _agent_id: storager_ip)
    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert "no per-worker boot vars found" in res.text
    assert "nvmeof-tls-port" not in res.text
    ops = [json.loads(line) for line in operations_text().splitlines()]
    assert any(e["op"] == "boot_vars.encryption" and e["status"] == "denied"
               and e.get("reason") == "invalid_storager_ip" for e in ops)


@pytest.mark.parametrize(("adrfam", "traddr"), [
    ("", "0.0.0.0"),
    ("ipv4", ""),
    ("ipv4", "localhost"),
    ("ipv4", "::"),
    ("ipv6", "0.0.0.0"),
    ("ipv6", "[fd00::1]"),
    ("ipv6", "fd00::1%eth0"),
    ("ipv6", "::ffff:192.168.1.10"),
])
def test_boot_vars_denies_invalid_port_address(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
    adrfam, traddr,
):
    """端口 adrfam 缺失/为空或 traddr 非 IP 字面量 → 拒绝引导并记 port_not_ready。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet", port=_nvmet_port(adrfam=adrfam, traddr=traddr),
    )

    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert "no per-worker boot vars found" in res.text
    assert "nvmeof-tls-port" not in res.text
    ops = [json.loads(line) for line in operations_text().splitlines()]
    assert any(e["op"] == "boot_vars.encryption" and e["status"] == "denied"
               and e.get("reason") == "port_not_ready" for e in ops)


def test_boot_vars_capability_failure_is_not_stgt(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars, caplog,
):
    """能力查询失败 → 后端未知，不按 stgt 投影连接符，也不注入 nvmet TLS；记录 warning。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet",
        port=_nvmet_port(),
    )

    def unreachable():
        raise RuntimeError("agent unreachable")

    mock_agent_client.capabilities = unreachable

    with caplog.at_level(logging.WARNING, logger="control-plane"):
        res = signed_boot_vars(MAC_A, "worker-01", format_="json")

    assert res.status_code == 200
    body = res.json()
    assert body == {}  # fail-closed：后端未知时不投影任何引导变量与凭据
    assert "nvmeof_secret" not in res.text

    warnings = [r.getMessage() for r in caplog.records if "capabilities query failed" in r.getMessage()]
    assert len(warnings) == 1
    assert "a1b2c3d4e5f6" in warnings[0]


def test_boot_vars_invalid_backend_is_not_stgt(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars, caplog,
):
    """Agent 上报未知后端值 → 后端未知，不投影连接符，并记录取值告警。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client, backend="iscsi",
    )

    with caplog.at_level(logging.WARNING, logger="control-plane"):
        res = signed_boot_vars(MAC_A, "worker-01", format_="json")

    assert res.status_code == 200
    assert res.json() == {}
    assert any("invalid storage backend" in r.getMessage() for r in caplog.records)


def test_backend_for_unregistered_agent_returns_none(monkeypatch, caplog):
    """未登记 Agent 同样属于后端未知，返回 None 而不是 stgt。"""
    from control_plane.app.boot.routes import _backend_for
    from control_plane.app.fleet.registry import registry as agents

    def missing(_agent_id):
        raise KeyError(_agent_id)

    monkeypatch.setattr(agents, "get", missing)

    with caplog.at_level(logging.WARNING, logger="control-plane"):
        assert _backend_for("deadbeef0000") is None
    assert any("not registered" in r.getMessage() for r in caplog.records)


def test_boot_vars_no_secret_without_credential(
    client, auth_headers, register_claimed_device, signed_boot_vars,
):
    _bound_worker(client, auth_headers, register_claimed_device)
    res = signed_boot_vars(MAC_A, "worker-01")
    assert "nvmeof-secret" not in res.text


def test_boot_vars_no_secret_unbound(
    client, auth_headers, register_claimed_device, signed_boot_vars,
):
    """设备入池未绑定：即使 worker 有密钥，带 mac 请求被冒领拒绝（空脚本，无注入）。"""
    register_claimed_device(MAC_A)
    worker_id = _create_worker(client, auth_headers)
    client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
               headers=auth_headers)

    res = signed_boot_vars(MAC_A, "worker-01")
    assert "nvmeof-secret" not in res.text
    assert signed_boot_vars(MAC_A, "worker-01", format_="json").json() == {}


def test_boot_vars_json_pooled_and_unrecognized_omit_worker_id(
    client, register_claimed_device, signed_boot_vars,
):
    register_claimed_device(MAC_A)
    body = signed_boot_vars(MAC_A, format_="json").json()
    assert body["menu_default"] == "reboot"
    assert "worker_id" not in body

    res = client.get("/boot-vars",
                     params={"mac": "00:99:88:77:66:55", "format": "json"})
    assert res.status_code == 200
    assert res.json() == {}


def test_boot_vars_credential_audit(
    client, auth_headers, register_claimed_device, signed_boot_vars,
):
    worker_id = _bound_worker(client, auth_headers, register_claimed_device)
    secret = make_secret()
    client.put(f"/workers/{worker_id}/credential", json={"secret": secret}, headers=auth_headers)
    signed_boot_vars(MAC_A, "worker-01")

    ops = operations_text()
    assert "boot_vars.credential" in ops
    assert '"injected": true' in ops
    assert secret not in ops  # 审计不记密钥本体
    # I10：injected && !verified 必须为零（注入只发生在验签通过时）
    for line in ops.splitlines():
        if "boot_vars.credential" not in line:
            continue
        entry = json.loads(line)
        assert not (entry.get("injected") and not entry.get("verified")), entry


def test_boot_vars_withholds_credentials_without_signature(
    client, auth_headers, register_claimed_device, mock_agent_client,
):
    """冒领回归：有 mac 但无 nonce/sig → nvmet 凭据不下发，引导被拒绝。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet",
        port=_nvmet_port(),
    )

    res = client.get("/boot-vars", params={"mac": MAC_A, "hostname": "worker-01"})
    assert res.status_code == 200
    assert "nvmeof-secret" not in res.text
    assert "nvmeof-tls-psk" not in res.text
    assert "no per-worker boot vars found" in res.text


def test_boot_vars_hostname_only_withholds_credentials(
    client, auth_headers, register_claimed_device, mock_agent_client,
):
    """报告 F-01 回归：仅 hostname 的请求不得拿到 CHAP 密钥或 TLS PSK。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet",
        port=_nvmet_port(),
    )

    res = client.get("/boot-vars", params={"hostname": "worker-01", "format": "json"})
    assert res.status_code == 200
    assert "nvmeof_secret" not in res.text
    assert "nvmeof_tls_psk" not in res.text


def test_boot_vars_disabled_omits_secret_for_non_nvmet(
    client, auth_headers, register_claimed_device, mock_agent_client,
):
    """显式关闭验签强制时允许下发菜单变量，但未验签请求仍不得注入 CHAP 密钥。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client, backend="stgt",
    )
    client.put("/settings/enforcement", json={"enabled": False}, headers=auth_headers)

    res = client.get("/boot-vars", params={"mac": MAC_A, "hostname": "worker-01"})
    assert res.status_code == 200
    assert "set menu-default" in res.text
    assert "nvmeof-secret" not in res.text


# ============================ C4：控制面推送驱动（Agent 转调宿主服务） ============================

# Host NQN = worker 维度派生（发起端身份；base = 持盘 Agent 上报的 nqnBase，
# 测试 mock capabilities.base_nqn = nqn.2026-12.com.test）
NQN_BASE = "nqn.2026-12.com.test"


def _host_nqn(worker_id: str) -> str:
    return f"{NQN_BASE}:host.{worker_id}"


# 盘标识权威 = NQN（控制面 build_nqn 生成盘 NQN，后缀带 os_tag；IQN 由 NQN 派生；推送 sub_nqns 用 NQN）


def _disk_nqn(worker_record: dict) -> str:
    """从建盘响应提取盘 NQN（带 os_tag 后缀，随机生成不能硬编码）。"""
    return worker_record["disks"][0]["nqn"]


def _setup_agent_and_disk(client, auth_headers, hostname="worker-01") -> dict:
    """注册 disk agent + 空转 worker + 建系统盘（mock_agent_client 接管 Agent 调用）。"""
    res = client.post("/agents", json={
        "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
        "role": {"disk": True, "cd": False}, "tags": ["storage", "stgt"],
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    worker_id = _create_worker(client, auth_headers, hostname)
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    return res.json()


def _nvmet_agent_and_disk(client, auth_headers, mock_agent_client, hostname="worker-01"):
    """注册 nvmet 节点 + worker + 系统盘；返回 (worker_id, nqn)。"""
    mock_agent_client.capabilities = lambda: {
        "base_nqn": "nqn.2026-12.com.test", "cd": False, "backend": "nvmet",
        "port": {"port_id": "1", "trsvcid": "4421", "traddr": "0.0.0.0",
                 "adrfam": "ipv4", "tsas": "tls1.3"},
    }
    res = client.post("/agents", json={
        "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
        "role": {"disk": True, "cd": False}, "tags": ["storage"],
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    worker_id = _create_worker(client, auth_headers, hostname)
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    return worker_id, res.json()["disks"][0]["nqn"]


def test_credential_set_pushes_host_secret_snapshot(client, auth_headers, mock_agent_client):
    """PUT credential：期望快照中 host 携带新密钥与派生 TLS-PSK，审计不记密钥。"""
    worker_id, nqn = _nvmet_agent_and_disk(client, auth_headers, mock_agent_client)
    secret = make_secret()
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
                     headers=auth_headers)
    assert res.status_code == 200
    assert res.json()["push"]["result"] == "ok"
    snap = mock_agent_client.nvme.snapshot
    host_nqn = _host_nqn(worker_id)
    host = next(h for h in snap["hosts"] if h["hostnqn"] == host_nqn)
    assert host["secret"] == secret
    assert host["tls_psk"] == _derive_tls_psk(secret)
    assert any(g["nqn"] == nqn and g["hostnqn"] == host_nqn and not g["deleted"]
               for g in snap["grants"])
    ops = operations_text()
    assert '"credential.push"' in ops
    assert secret not in ops


def test_credential_revoke_sends_tombstone_and_kicks(client, auth_headers, mock_agent_client):
    """DELETE credential：快照将 host/grant 标记删除并触发 kick 断开既有连接。"""
    worker_id, nqn = _nvmet_agent_and_disk(client, auth_headers, mock_agent_client)
    client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
               headers=auth_headers)
    res = client.delete(f"/workers/{worker_id}/credential", headers=auth_headers)
    assert res.status_code == 200
    snap = mock_agent_client.nvme.snapshot
    host = next(h for h in snap["hosts"] if h["hostnqn"] == _host_nqn(worker_id))
    assert host["deleted"] is True
    grant = next(g for g in snap["grants"] if g["nqn"] == nqn)
    assert grant["deleted"] is True
    assert nqn in mock_agent_client.nvme.kicks


def test_push_host_nqn_derives_from_worker_id(client, auth_headers, mock_agent_client, tpm_identity):
    """Host NQN 按 worker_id 派生，与设备 UUID 无关。"""
    worker_id, _nqn = _nvmet_agent_and_disk(client, auth_headers, mock_agent_client)
    uuid = "550e8400-e29b-41d4-a716-446655440000"
    assert client.post("/devices", json={"mac": MAC_A, "uuid": uuid},
                       headers=auth_headers).status_code == 201
    client.post("/settings/enrollment-window", json={"ttl_minutes": 30}, headers=auth_headers)
    assert client.get("/devices/report",
                      params={"mac": MAC_A, **tpm_identity["report_params"]}).status_code == 200
    assert client.post(f"/devices/{MAC_A}/bind", params={"worker_id": worker_id},
                       headers=auth_headers).status_code == 200
    client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
               headers=auth_headers)
    hosts = [h["hostnqn"] for h in mock_agent_client.nvme.snapshot["hosts"]]
    assert hosts == [_host_nqn(worker_id)]


def test_push_on_bind_unbind(client, auth_headers, register_claimed_device, mock_agent_client):
    """绑定/解绑不改变 worker 维度的 host 资源与凭据。"""
    worker_id, _nqn = _nvmet_agent_and_disk(client, auth_headers, mock_agent_client)
    register_claimed_device(MAC_A)
    secret = make_secret()
    client.put(f"/workers/{worker_id}/credential", json={"secret": secret}, headers=auth_headers)
    res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": worker_id},
                      headers=auth_headers)
    assert res.status_code == 200
    host_nqn = _host_nqn(worker_id)
    assert any(h["hostnqn"] == host_nqn for h in mock_agent_client.nvme.snapshot["hosts"])
    res = client.delete(f"/devices/{MAC_A}/bind", headers=auth_headers)
    assert res.status_code == 200
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"] == host_nqn)
    assert host["secret"] == secret


def test_push_on_disk_create(client, auth_headers, register_claimed_device, mock_agent_client):
    """建盘即签发并下发：快照包含新子系统、host、grant 与默认端口挂载。"""
    worker_id = _bound_worker(client, auth_headers, register_claimed_device)
    mock_agent_client.capabilities = lambda: {
        "base_nqn": "nqn.2026-12.com.test", "cd": False, "backend": "nvmet",
        "port": {"port_id": "1", "trsvcid": "4421", "traddr": "0.0.0.0",
                 "adrfam": "ipv4", "tsas": "tls1.3"},
    }
    res = client.post("/agents", json={
        "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
        "role": {"disk": True, "cd": False}, "tags": ["storage"],
    }, headers=auth_headers)
    assert res.status_code == 201
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    disk_nqn = _disk_nqn(res.json())
    snap = mock_agent_client.nvme.snapshot
    host_nqn = _host_nqn(worker_id)
    assert any(s["nqn"] == disk_nqn for s in snap["subsystems"])
    host = next(h for h in snap["hosts"] if h["hostnqn"] == host_nqn)
    assert host["secret"]
    assert any(g["nqn"] == disk_nqn and g["hostnqn"] == host_nqn for g in snap["grants"])
    assert any(l["port_id"] == "1" and l["nqn"] == disk_nqn for l in snap["port_links"])


def test_push_failure_nonblocking(client, auth_headers, register_claimed_device, mock_agent_client):
    """节点不可达：凭据设置仍返回 200，审计记录 credential.push failed。"""
    worker_id, _nqn = _nvmet_agent_and_disk(client, auth_headers, mock_agent_client)
    _bind_existing_worker(client, auth_headers, register_claimed_device, worker_id)
    mock_agent_client.nvme.fail_error = (0, "agent unreachable")
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
                     headers=auth_headers)
    assert res.status_code == 200
    ops = [json.loads(line) for line in operations_text().splitlines()]
    assert any(e["op"] == "credential.push" and e["status"] == "failed" for e in ops)
    assert "agent unreachable" in operations_text()


# ============================ 建盘即签发（nvmet 子系统与密钥同时就位） ============================

NVMET_CAPS = {"base_nqn": "nqn.2026-12.com.test", "cd": False, "backend": "nvmet"}


def _make_nvmet(mock_agent_client) -> None:
    mock_agent_client.capabilities = lambda: dict(NVMET_CAPS)


def _credential_exists(client, auth_headers, worker_id: str) -> bool:
    return client.get(f"/workers/{worker_id}/credential", headers=auth_headers).json()["exists"]


def test_generate_dhhc1_satisfies_contract():
    """服务端生成器产出必过自检（生成与自检互为闭环），且两次生成不同。"""
    first, second = _generate_dhhc1(), _generate_dhhc1()
    assert first.startswith("DHHC-1:01:")
    raw = base64.b64decode(first.split(":", 2)[2], validate=True)
    assert len(raw) == 36  # 32 字节密钥 + CRC32 小端终值
    assert zlib.crc32(raw[:-4]) == int.from_bytes(raw[-4:], "little")
    _validate_dhhc1(first)  # 不抛即合法
    assert first != second


def test_disk_create_issues_credential_on_nvmet(client, auth_headers, mock_agent_client):
    """nvmet 节点建盘即签发密钥并推送：密钥随子系统就位，无需人工设置。

    推送携带明文（注入必需）；审计只记事件与哈希，密钥本体既不进审计也不经 API 回传。"""
    res = client.post("/agents", json={
        "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
        "role": {"disk": True, "cd": False}, "tags": ["storage"],
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    worker_id = _create_worker(client, auth_headers)
    _make_nvmet(mock_agent_client)

    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    disk_nqn = res.json()["disks"][0]["nqn"]
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"] == _host_nqn(worker_id))
    secret = host["secret"]
    assert secret and _validate_dhhc1(secret) is None
    assert any(s["nqn"] == disk_nqn for s in mock_agent_client.nvme.snapshot["subsystems"])

    body = client.get(f"/workers/{worker_id}/credential", headers=auth_headers).json()
    assert body["exists"] is True and body["push"]["result"] == "ok"
    assert secret not in client.get(f"/workers/{worker_id}/credential",
                                   headers=auth_headers).text

    ops = operations_text()
    assert '"credential.issue"' in ops and secret not in ops
    assert _secret_hash(secret)[:15] == body["secret_hash"]


def test_disk_create_keeps_existing_credential_on_nvmet(client, auth_headers, mock_agent_client):
    """已有密钥的 worker 再建盘不轮换：按 Worker 跟盘，多盘共用一把（updated_at 不动）。"""
    res = client.post("/agents", json={
        "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
        "role": {"disk": True, "cd": False}, "tags": ["storage"],
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    worker_id = _create_worker(client, auth_headers)
    secret = make_secret()
    client.put(f"/workers/{worker_id}/credential", json={"secret": secret}, headers=auth_headers)
    before = client.get(f"/workers/{worker_id}/credential", headers=auth_headers).json()
    _make_nvmet(mock_agent_client)
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"] == _host_nqn(worker_id))
    assert host["secret"] == secret
    after = client.get(f"/workers/{worker_id}/credential", headers=auth_headers).json()
    assert after["secret_hash"] == before["secret_hash"]
    assert after["created_at"] == before["created_at"]
    assert '"credential.issue"' not in operations_text()


def test_disk_create_no_credential_on_non_nvmet(client, auth_headers, mock_agent_client):
    """非 nvmet 后端不签发（stgt 默认）：DHHC-1 是 NVMe-oF 专属，iSCSI 链路不受影响。"""
    res = client.post("/agents", json={
        "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
        "role": {"disk": True, "cd": False}, "tags": ["storage"],
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    worker_id = _create_worker(client, auth_headers)
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    assert _credential_exists(client, auth_headers, worker_id) is False
    assert '"credential.issue"' not in operations_text()


def test_batch_disk_create_issues_credentials(client, auth_headers, mock_agent_client):
    """批量建盘 N 台 = N 份密钥一次到位，各 worker 密钥互不相同。"""
    res = client.post("/agents", json={
        "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
        "role": {"disk": True, "cd": False}, "enabled": True, "tags": ["storage"],
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    worker_ids = [_create_worker(client, auth_headers, hostname)
                  for hostname in ("w-01", "w-02")]
    _make_nvmet(mock_agent_client)
    res = client.post("/workers/luns/disk/batch", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
        "workers": worker_ids,
    }, headers=auth_headers)
    assert res.status_code == 200, res.text
    assert [item["worker_id"] for item in res.json()["succeeded"]] == worker_ids
    hosts = {h["hostnqn"]: h.get("secret") for h in mock_agent_client.nvme.snapshot["hosts"]}
    host_nqns = [_host_nqn(wid) for wid in worker_ids]
    assert all(h in hosts for h in host_nqns)
    assert len({hosts[h] for h in host_nqns}) == 2
    for worker_id in worker_ids:
        assert _credential_exists(client, auth_headers, worker_id) is True


# ============================ TLS-PSK（由认证密钥派生，随凭据推送下发） ============================


# 已知答案（KAT）：固定 DHHC 密钥 → 固定 TLS-PSK，钉住派生契约（域标签/算法/HMAC 源）
# 目标端 nvmet-host keyring 与发起端 initramfs 必须得到同一串，改动派生即测试红
TLS_PSK_KAT = "8b6cd940ec609625f01a3b81e6de2442d3b0b35828a8cdf48d085c4449747ef3"


def test_derive_tls_psk_known_answer():
    """KAT：make_secret() 默认密钥 → 固定 PSK（契约锁定，非自引用）。"""
    assert _derive_tls_psk(make_secret()) == TLS_PSK_KAT


def test_derive_tls_psk_deterministic_and_distinct():
    """_derive_tls_psk：同密钥同值（纯函数，推送台账指纹无需扩展）、异密钥异值、64 位十六进制。"""
    s1, s2 = make_secret(), make_secret(b"fedcba9876543210fedcba9876543210")
    p1, p2 = _derive_tls_psk(s1), _derive_tls_psk(s2)
    assert p1 == _derive_tls_psk(s1)
    assert p1 != p2
    assert len(p1) == 64 and all(c in "0123456789abcdef" for c in p1)
    assert p1 != s1


def test_push_carries_derived_tls_psk(client, auth_headers, register_claimed_device,
                                      mock_agent_client):
    """期望快照的 host 携带派生 TLS-PSK；吊销后 host 墓碑不再携带密钥。"""
    worker_id, _nqn = _nvmet_agent_and_disk(client, auth_headers, mock_agent_client)
    _bind_existing_worker(client, auth_headers, register_claimed_device, worker_id)
    secret = make_secret()
    assert secret == make_secret()
    host_nqn = _host_nqn(worker_id)

    assert client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
                      headers=auth_headers).status_code == 200
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"] == host_nqn)
    assert host["tls_psk"] == TLS_PSK_KAT
    assert client.delete(f"/workers/{worker_id}/credential",
                         headers=auth_headers).status_code == 200
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"] == host_nqn)
    assert host["deleted"] is True
    assert "tls_psk" not in host and "secret" not in host


@pytest.mark.parametrize("bad_port", ["4421\nset evil 1", "0", "65536", "44a1", "٤٤٢١"])
def test_boot_vars_rejects_invalid_data_port(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars, bad_port,
):
    """trsvcid 直接进 `set nvmeof-tls-port`：非 ASCII 数字或越界一律拒绝引导。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet",
        port=_nvmet_port(bad_port),
    )
    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert "no per-worker boot vars found" in res.text
    assert "nvmeof-tls-port" not in res.text


def test_boot_vars_denies_port_missing_address_fields(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
):
    """端口未携带 adrfam/traddr（旧能力投影）→ 拒绝引导并记 port_not_ready。"""
    _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet",
        port={"port_id": "2", "trtype": "tcp", "trsvcid": "4421",
              "tsas": "tls1.3", "ready": True},
    )

    res = signed_boot_vars(MAC_A, "worker-01")
    assert res.status_code == 200
    assert "no per-worker boot vars found" in res.text
    assert "nvmeof-tls-port" not in res.text
    ops = [json.loads(line) for line in operations_text().splitlines()]
    assert any(e["op"] == "boot_vars.encryption" and e["status"] == "denied"
               and e.get("reason") == "port_not_ready" for e in ops)


def test_boot_diagnostic_redacts_secrets_and_requires_auth(
    client, auth_headers, register_claimed_device, mock_agent_client, signed_boot_vars,
    monkeypatch,
):
    """诊断投影与 /boot-vars 同判定但只返回布尔与占位符，绝不返回 DHHC/TLS-PSK 明文。"""
    worker_id, secret = _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet",
        port=_nvmet_port(),
    )
    res = client.get(f"/workers/{worker_id}/boot-diagnostic", headers=auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["worker_id"] == worker_id
    assert body["available"] is True
    assert body["nvmeof_secret_configured"] is True
    assert body["nvmeof_tls_psk_configured"] is True
    assert body["nvmeof_tls_port"] == "4421"
    assert body["data_plane_adrfam"] == "ipv4"
    assert body["storager_uri_host"] == "192.168.80.10"
    assert body["denial_reason"] is None
    assert "set nvmeof-secret <redacted>" in body["ipxe"]
    assert "set nvmeof-tls-psk <redacted>" in body["ipxe"]
    assert "set storager-uri-host 192.168.80.10" in body["ipxe"]
    assert secret not in res.text
    assert _derive_tls_psk(secret) not in res.text
    # 浏览器匿名请求同样不可能直接读取诊断投影（关闭开发模式后无凭据 → 401）
    with monkeypatch.context() as m:
        m.setenv("HEXCHORA_CP_INSECURE", "")
        assert client.get(f"/workers/{worker_id}/boot-diagnostic").status_code == 401
    # 吊销后诊断如实反映拒绝原因且仍不含密钥
    client.delete(f"/workers/{worker_id}/credential", headers=auth_headers)
    body = client.get(f"/workers/{worker_id}/boot-diagnostic",
                      headers=auth_headers).json()
    assert body["available"] is False
    assert body["denial_reason"] == "no_credential"
    assert "nvmeof_tls_psk" not in body


def test_boot_diagnostic_reports_agent_unavailable(
    client, auth_headers, register_claimed_device, mock_agent_client, monkeypatch,
):
    """storager_ip 查询失败按 agent_unavailable 拒绝并写入诊断，不伪装成投影为空。"""
    worker_id, _secret = _setup_worker_with_disk(
        client, auth_headers, register_claimed_device, mock_agent_client,
        backend="nvmet",
        port=_nvmet_port(),
    )
    from control_plane.app.fleet.registry import registry as agents

    def fail(_agent_id):
        raise RuntimeError("agent lookup failed")

    monkeypatch.setattr(agents, "storager_ip_for", fail)
    res = client.get(f"/workers/{worker_id}/boot-diagnostic", headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert body["available"] is False
    assert body["denial_reason"] == "agent_unavailable"
    assert "nvmeof_tls_psk" not in body


# ============================ 服务端生成端点 ============================


def test_generate_worker_credential_creates_rotates_and_never_echoes(client, auth_headers):
    worker_id = _create_worker(client, auth_headers)
    first = client.post(f"/workers/{worker_id}/credential/generate", headers=auth_headers)
    assert first.status_code == 200
    meta = first.json()
    assert meta["exists"] is True
    assert meta["secret_hash"].startswith("sha256:")
    assert "secret" not in meta and "DHHC-1:" not in first.text
    stored = credentials_doc()["credentials"][worker_id]["secret"]
    _validate_dhhc1(stored)
    prior_hash = meta["secret_hash"]

    second = client.post(f"/workers/{worker_id}/credential/generate", headers=auth_headers)
    assert second.status_code == 200
    assert "DHHC-1:" not in second.text
    assert second.json()["secret_hash"] != prior_hash
    rotated = credentials_doc()["credentials"][worker_id]["secret"]
    _validate_dhhc1(rotated)
    assert rotated != stored

    ops = operations_text()
    assert "credential.generate" in ops
    assert stored not in ops and rotated not in ops

    assert client.get(f"/workers/{worker_id}/credential", headers=auth_headers).status_code == 200
    assert client.post("/workers/deadbeef0000/credential/generate",
                       headers=auth_headers).status_code == 404


def test_generate_worker_credential_requires_auth(client, auth_headers, monkeypatch):
    worker_id = _create_worker(client, auth_headers)
    monkeypatch.setenv("HEXCHORA_CP_INSECURE", "")
    assert client.post(f"/workers/{worker_id}/credential/generate").status_code == 401
