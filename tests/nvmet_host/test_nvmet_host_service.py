"""nvmet-host 宿主服务单测：mock configfs（NVMET_CONFIGFS 重定向）+ TestClient。

覆盖：鉴权、healthz、端口资源（保护默认 TLS 口/附加端口 CRUD）、子系统与多
namespace CRUD、全局 host 密钥与子系统准入/撤销/删除规则、完整拓扑可观测性
（不泄露密钥/PSK）、TLS-PSK 供给（fake keyring）与删除顺序/GC。
真实内核 nvmet 验证留部署环境（本机无内核 nvmet）；keyring 用 fake（真实注入需
宿主 .nvme keyring + 容器 seccomp/systempaths 豁免，见 .local/blueprint/nvme-tcp-tls-in-kernel.md）。
"""

import os
import shutil
from pathlib import Path

import pytest

# Windows 路径段不允许冒号（WinError 267）：mock configfs 的 NQN 用点分隔（真实 NQN 冒号语义不受影响）
NQN = "nqn.2026-12.com.test.worker-01.ubuntu"
BACKING = "/srv/iscsi/worker-01.ubuntu.img"
# device_path 由宿主按默认盘目录前缀重拼
DEVICE_PATH = "/srv/nvmet-disks/worker-01.ubuntu.img"
HOST_NQN = "nqn.2026-12.com.hexchora.host.worker-01"
HOST_NQN_2 = "nqn.2026-12.com.hexchora.host.worker-02"
SECRET = "DHHC-1:01:YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXo="
SECRET_2 = "DHHC-1:01:bmV3c2VjcmV0bmV3c2VjcmV0bmV3c2VjcmV0"
# 多盘同 worker：同一 hostnqn 被两个子系统（两块盘）共用
NQN_B = "nqn.2026-12.com.test.worker-01-b.ubuntu"
BACKING_B = "/srv/iscsi/worker-01-b.ubuntu.img"
DEVICE_PATH_B = "/srv/nvmet-disks/worker-01-b.ubuntu.img"
PSK_HEX = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


class _FakeKeyring:
    """替身：真实 NvmePskKeyring 走内核 syscall + /proc/keys，单测环境不可用。"""

    def __init__(self):
        self.keys: dict[tuple[str, str], bytes] = {}
        self._serials: dict[int, tuple[str, str]] = {}
        self._next_serial = 0x2A

    def set_key(self, hostnqn, subsysnqn, psk):
        identity = (hostnqn, subsysnqn)
        self.keys[identity] = psk
        serial = self._next_serial
        self._next_serial += 1
        self._serials[serial] = identity
        return serial

    def delete_key(self, hostnqn, subsysnqn):
        identity = (hostnqn, subsysnqn)
        if identity not in self.keys:
            return False
        for serial, ident in list(self._serials.items()):
            if ident == identity:
                self._serials.pop(serial, None)
        self.keys.pop(identity, None)
        return True

    def key_status(self, hostnqn, subsysnqn):
        identity = (hostnqn, subsysnqn)
        serials = [s for s, ident in self._serials.items() if ident == identity]
        return {"present": bool(serials), "serials": serials}

    def delete_keys_for_subsystem(self, subsysnqn):
        removed = [h for (h, n) in list(self.keys) if n == subsysnqn]
        for h in removed:
            self.delete_key(h, subsysnqn)
        return removed

    def keyring_serial(self):
        return 1

    def _linked_serials(self, keyring):
        return list(self._serials)

    def _describe(self, serial):
        ident = self._serials.get(serial)
        return f"NVMe0R01 {ident[0]} {ident[1]}" if ident else None

    def _unlink(self, serial, keyring):
        ident = self._serials.pop(serial, None)
        if ident:
            self.keys.pop(ident, None)


@pytest.fixture()
def keyring(nvmet, monkeypatch):
    fake = _FakeKeyring()
    monkeypatch.setattr(nvmet.manager, "keyring", fake)
    return fake


@pytest.fixture()
def tls_port(nvmet):
    """置位 TLS 端口就绪（startup 的 ensure_tls_port 不在单测里跑）。"""
    nvmet.manager.tls_ready = True
    yield
    nvmet.manager.tls_ready = False


@pytest.fixture(autouse=True)
def _reset_manager_state(nvmet):
    root = Path(nvmet.CONFIGFS_NVMET)
    nvmet.manager.tls_ready = False
    if root.exists():
        shutil.rmtree(root)
    yield
    nvmet.manager.tls_ready = False
    if root.exists():
        shutil.rmtree(root)


def test_healthz_no_auth(nvmet, client, configfs):
    """healthz 是唯一不鉴权端点；configfs 未就绪（无 subsystems）→ false。"""
    res = client.get("/healthz")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["configfs"] is False
    assert body["crl"] == {}


def test_healthz_configfs_ready(nvmet, client, configfs):
    os.makedirs(configfs / "subsystems")
    assert client.get("/healthz").json()["configfs"] is True


def test_requires_auth(nvmet):
    """mTLS 鉴权：TLS 层由 uvicorn CERT_REQUIRED + 内部 CA 强制。
    UDS 无 TCP 对端，request.client 恒 None，应用层以 scheme=https 断言 TLS 已生效——
    scheme=http（明文启动）→ 401。"""
    from fastapi import HTTPException

    class _Plain:
        scope = {"scheme": "http"}

    class _TLS:
        scope = {"scheme": "https"}

    with pytest.raises(HTTPException) as exc_info:
        nvmet.verify_client_cert(_Plain())
    assert exc_info.value.status_code == 401
    nvmet.verify_client_cert(_TLS())  # 不抛异常 = TLS 路径放行


def test_plain_http_rejected(nvmet):
    """明文起服（或代理未走 TLS）时受保护端点必须 401，防止断言空转。"""
    from fastapi.testclient import TestClient

    plain = TestClient(nvmet.app, base_url="http://testserver")
    assert plain.get("/capabilities").status_code == 401
    assert plain.get("/topology").status_code == 401


def test_capabilities(client, nvmet):
    """数据面默认端口（TLS 1.3）；ready=false 表示 startup 未创建成功/未创建。"""
    res = client.get("/capabilities")
    assert res.status_code == 200
    caps = res.json()
    assert caps["backend"] == "nvmet"
    assert caps["cd"] is False
    assert caps["topology"] is True
    assert caps["port"] == {
        "port_id": nvmet.manager.tls_port_id, "trtype": "tcp",
        "adrfam": "ipv4", "traddr": "0.0.0.0",
        "trsvcid": "4421", "tsas": "tls1.3", "ready": False,
    }


def test_derive_data_plane_addr(nvmet):
    """storagerIp 决定受保护数据面端口的单地址族与通配监听地址；缺失/非法阻断启动。"""
    derive = nvmet._derive_data_plane_addr
    assert derive("192.168.1.10") == ("ipv4", "0.0.0.0")
    assert derive("2001:db8::10") == ("ipv6", "::")
    assert derive("fd00::10") == ("ipv6", "::")
    for bad in ("", "   ", "host.docker.internal", "192.168.1.999", "10.0.0.1/24",
                "fe80::1%eth0", "::ffff:192.168.1.10",
                "::", "::1", "fe80::1", "ff02::1"):
        with pytest.raises(RuntimeError, match="invalid node configuration"):
            derive(bad)


def test_config_url_validation_requires_bracketed_ipv6(nvmet):
    """节点声明 URL 与 agent 同构：接受方括号 IPv6，拒绝未加括号/zone/mapped/userinfo。"""
    import sys
    from pydantic import ValidationError

    model = sys.modules["nvmet_host_app.config"].NodeConfiguration

    def node(url):
        return {
            "apiVersion": "hexchora.io/v1",
            "kind": "NodeConfiguration",
            "spec": {
                "agent": {"storagerIp": "192.168.1.10", "diskDir": "/tmp/disks",
                          "nqnBase": "nqn.2026-12.com.test"},
                "controlPlane": {"url": url},
            },
        }

    assert model.model_validate(
        node("https://[fd00:80::2]:443/api/cp")).spec.control_plane.url == \
        "https://[fd00:80::2]:443/api/cp"
    for bad in ("https://fd00:80::2", "https://[fe80::1%eth0]",
                "https://[::ffff:192.168.1.10]", "https://user:pass@host",
                "https://host:notaport", "https://[fd00:80::2]:",
                "https://host:", "https://host:/x", "https://192.168.1.10:",
                "https://host?x=1", "https://host#frag", "https://bad_host!",
                "https://0.0.0.0", "https://224.0.0.1"):
        with pytest.raises(ValidationError):
            model.model_validate(node(bad))


def test_capabilities_ipv6(client, nvmet, configfs, monkeypatch):
    """IPv6 节点：受保护端口监听 ipv6/::，capabilities 与拓扑端口投影一致。"""
    adrfam, traddr = nvmet._derive_data_plane_addr("2001:db8::10")
    ipv6_manager = nvmet.NvmetManager(
        root=nvmet.CONFIGFS_NVMET, tls_adrfam=adrfam, tls_traddr=traddr,
        keyring=nvmet.manager.keyring)
    info = ipv6_manager.ensure_tls_port()
    assert info["adrfam"] == "ipv6" and info["traddr"] == "::"
    monkeypatch.setattr(nvmet, "manager", ipv6_manager)
    caps = client.get("/capabilities").json()
    assert caps["port"] == {
        "port_id": ipv6_manager.tls_port_id, "trtype": "tcp",
        "adrfam": "ipv6", "traddr": "::",
        "trsvcid": "4421", "tsas": "tls1.3", "ready": True,
    }
    topo = client.get("/topology").json()
    port = {p["port_id"]: p for p in topo["ports"]}[ipv6_manager.tls_port_id]
    assert port["adrfam"] == "ipv6" and port["traddr"] == "::"
    assert port["tsas"] == "tls1.3" and port["ready"] is True


def test_capabilities_port_none_when_disabled(client, nvmet, monkeypatch):
    """数据面端口停用（NVMET_TLS_PORT_ID 空）→ 上报 null，控制面据此拒绝引导。"""
    monkeypatch.setattr(nvmet.manager, "tls_port_id", "")
    assert client.get("/capabilities").json()["port"] is None


# ============================ 端口资源 ============================


def test_ensure_tls_port_writes_tsas(client, configfs, nvmet):
    """默认数据面端口：addr_tsas=tls1.3，受保护且就绪。"""
    info = nvmet.manager.ensure_tls_port()
    assert info["enabled"] is True
    assert info["port"] == nvmet.manager.tls_port_id
    assert nvmet.manager.tls_ready is True
    port = configfs / "ports" / nvmet.manager.tls_port_id
    assert (port / "addr_trtype").read_text().strip() == "tcp"
    assert (port / "addr_traddr").read_text().strip() == "0.0.0.0"
    assert (port / "addr_adrfam").read_text().strip() == "ipv4"
    assert (port / "addr_trsvcid").read_text().strip() == "4421"
    assert (port / "addr_tsas").read_text().strip() == "tls1.3"
    # 明文口不再创建
    assert not (configfs / "ports" / nvmet.manager.legacy_plain_port_id).exists()


def test_ensure_tls_port_ipv6_writes_node_family(client, configfs, nvmet):
    """IPv6 节点：默认端口写入 addr_adrfam=ipv6 与通配 addr_traddr=::。"""
    adrfam, traddr = nvmet._derive_data_plane_addr("2001:db8::10")
    ipv6_manager = nvmet.NvmetManager(
        root=nvmet.CONFIGFS_NVMET, tls_adrfam=adrfam, tls_traddr=traddr,
        keyring=nvmet.manager.keyring)
    info = ipv6_manager.ensure_tls_port()
    assert info["enabled"] is True
    assert info["adrfam"] == "ipv6" and info["traddr"] == "::"
    assert ipv6_manager.tls_ready is True
    port = configfs / "ports" / ipv6_manager.tls_port_id
    assert (port / "addr_trtype").read_text().strip() == "tcp"
    assert (port / "addr_traddr").read_text().strip() == "::"
    assert (port / "addr_adrfam").read_text().strip() == "ipv6"
    assert (port / "addr_trsvcid").read_text().strip() == "4421"
    assert (port / "addr_tsas").read_text().strip() == "tls1.3"
    assert not (configfs / "ports" / ipv6_manager.legacy_plain_port_id).exists()


def test_ensure_tls_port_replaces_ipv4_with_ipv6_and_restores_mount(
        client, configfs, nvmet, symlinks):
    """地址族变更：遗留 ipv4 受保护端口被重建为 ipv6/:: 并恢复子系统挂载。"""
    port = configfs / "ports" / nvmet.manager.tls_port_id
    port.mkdir(parents=True)
    (port / "addr_trtype").write_text("tcp")
    (port / "addr_traddr").write_text("0.0.0.0")
    (port / "addr_adrfam").write_text("ipv4")
    (port / "addr_trsvcid").write_text("4421")
    (port / "addr_tsas").write_text("tls1.3")
    (port / "subsystems").mkdir()
    sub = configfs / "subsystems" / NQN
    sub.mkdir(parents=True)
    link = port / "subsystems" / NQN
    os.symlink(sub, link)
    adrfam, traddr = nvmet._derive_data_plane_addr("2001:db8::10")
    ipv6_manager = nvmet.NvmetManager(
        root=nvmet.CONFIGFS_NVMET, tls_adrfam=adrfam, tls_traddr=traddr,
        keyring=nvmet.manager.keyring)
    info = ipv6_manager.ensure_tls_port()
    assert info["adrfam"] == "ipv6" and info["traddr"] == "::"
    assert (port / "addr_adrfam").read_text().strip() == "ipv6"
    assert (port / "addr_traddr").read_text().strip() == "::"
    assert (port / "addr_tsas").read_text().strip() == "tls1.3"
    assert os.path.islink(link)


def test_ensure_tls_port_replaces_plaintext_default_and_detaches(client, configfs, nvmet):
    """受保护口若残留明文配置：拆除旧挂载与端口后重建 TLS 1.3 口并恢复挂载。"""
    port = configfs / "ports" / nvmet.manager.tls_port_id
    port.mkdir(parents=True)
    (port / "addr_trtype").write_text("tcp")
    (port / "addr_traddr").write_text("0.0.0.0")
    (port / "addr_adrfam").write_text("ipv4")
    (port / "addr_trsvcid").write_text("4421")
    (port / "subsystems").mkdir()
    sub = configfs / "subsystems" / NQN
    sub.mkdir(parents=True)
    link = port / "subsystems" / NQN
    os.symlink(sub, link)
    unlinked, attached = [], []
    real_unlink = os.unlink
    real_attach = nvmet.manager.attach_port

    def spy_unlink(path):
        unlinked.append(str(path))
        return real_unlink(path)

    def spy_attach(nqn, port_id=None):
        attached.append((nqn, port_id))
        return real_attach(nqn, port_id)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(os, "unlink", spy_unlink)
    monkeypatch.setattr(nvmet.manager, "attach_port", spy_attach)
    try:
        info = nvmet.manager.ensure_tls_port()
    finally:
        monkeypatch.undo()
    assert info["enabled"] is True and info["tsas"] == "tls1.3"
    assert nvmet.manager.tls_ready is True
    assert any(path.endswith(os.path.join("ports", nvmet.manager.tls_port_id,
                                          "subsystems", NQN)) for path in unlinked)
    assert attached == [(NQN, nvmet.manager.tls_port_id)]
    assert (port / "addr_tsas").read_text().strip() == "tls1.3"
    assert os.path.islink(link)


def test_ensure_tls_port_replace_rmdir_failure_raises_operation_error(
        client, configfs, nvmet, monkeypatch):
    port = configfs / "ports" / nvmet.manager.tls_port_id
    port.mkdir(parents=True)
    (port / "addr_trtype").write_text("tcp")
    (port / "addr_traddr").write_text("0.0.0.0")
    (port / "addr_adrfam").write_text("ipv4")
    (port / "addr_trsvcid").write_text("4421")
    (port / "subsystems").mkdir()

    def broken_rmdir(path, *args, **kwargs):
        raise OSError("rmdir failed")

    with monkeypatch.context() as m:
        m.setattr(nvmet.os, "rmdir", broken_rmdir)
        with pytest.raises(nvmet.OperationError, match="failed to remove protected port"):
            nvmet.manager.ensure_tls_port()
        assert nvmet.manager.tls_ready is False


def test_create_port_extra_tls(client, configfs, nvmet):
    res = client.post("/ports", json={"port_id": "3", "trsvcid": "4422"})
    assert res.status_code == 201
    body = res.json()
    assert body["port_id"] == "3"
    assert body["protected"] is False
    assert body["ready"] is True
    assert body["trtype"] == "tcp"
    assert body["adrfam"] == "ipv4"
    assert body["traddr"] == "0.0.0.0"
    assert body["trsvcid"] == "4422"
    assert body["tsas"] == "tls1.3"
    assert body["already_configured"] is False
    port = configfs / "ports" / "3"
    assert (port / "addr_trtype").read_text().strip() == "tcp"
    assert (port / "addr_tsas").read_text().strip() == "tls1.3"
    assert (port / "addr_trsvcid").read_text().strip() == "4422"


def test_create_port_ipv6_derives_wildcard_traddr(client, configfs, nvmet):
    """省略 traddr 时按 adrfam 派生通配监听地址：ipv6 -> ::。"""
    res = client.post("/ports", json={"port_id": "3", "trsvcid": "4422",
                                      "adrfam": "ipv6"})
    assert res.status_code == 201
    body = res.json()
    assert body["port_id"] == "3"
    assert body["adrfam"] == "ipv6"
    assert body["traddr"] == "::"
    assert body["ready"] is True
    port = configfs / "ports" / "3"
    assert (port / "addr_adrfam").read_text().strip() == "ipv6"
    assert (port / "addr_traddr").read_text().strip() == "::"


def test_create_port_idempotent_same_attrs(client, configfs):
    payload = {"port_id": "3", "trsvcid": "4422", "traddr": "0.0.0.0", "adrfam": "ipv4"}
    assert client.post("/ports", json=payload).status_code in (200, 201)
    res = client.post("/ports", json=payload)
    assert res.status_code in (200, 201)
    assert res.json()["already_configured"] is True


def test_create_port_conflict_different_attrs(client, configfs):
    assert client.post("/ports", json={"port_id": "3", "trsvcid": "4422"}).status_code == 201
    res = client.post("/ports", json={"port_id": "3", "trsvcid": "4423"})
    assert res.status_code == 409
    res = client.post("/ports", json={"port_id": "3", "trsvcid": "4422",
                                      "traddr": "127.0.0.1"})
    assert res.status_code == 409
    assert (configfs / "ports" / "3" / "addr_trsvcid").read_text().strip() == "4422"


def test_create_port_rejects_protected_default(client, configfs, nvmet):
    res = client.post("/ports", json={"port_id": nvmet.manager.tls_port_id,
                                      "trsvcid": "4422"})
    assert res.status_code == 409
    assert not (configfs / "ports" / nvmet.manager.tls_port_id).exists()


def test_create_port_rejects_tsas_and_plaintext(client, configfs):
    for extra in ({"tsas": "none"}, {"plaintext": True}):
        res = client.post("/ports", json={"port_id": "3", "trsvcid": "4422", **extra})
        assert res.status_code == 400, extra
    # 其它未知字段（含 trtype）一律拒绝
    res = client.post("/ports", json={"port_id": "3", "trsvcid": "4422", "trtype": "tcp"})
    assert res.status_code == 422
    assert not (configfs / "ports" / "3").exists()


def test_create_port_invalid_inputs(client, configfs):
    bad_port_ids = ["", "   ", "../3", "3/4", "a\\b", "..", "3:4", "x" * 65]
    for pid in bad_port_ids:
        res = client.post("/ports", json={"port_id": pid, "trsvcid": "4422"})
        assert res.status_code == 400, pid
    bad_bodies = [
        {"port_id": "3", "trsvcid": ""},
        {"port_id": "3", "trsvcid": "0"},
        {"port_id": "3", "trsvcid": "abc"},
        {"port_id": "3", "trsvcid": "70000"},
        {"port_id": "3", "trsvcid": "4422", "adrfam": "ipx"},
        {"port_id": "3", "trsvcid": "4422", "traddr": "not-an-ip"},
        {"port_id": "3", "trsvcid": "4422", "adrfam": "ipv4", "traddr": "::1"},
        {"port_id": "3", "trsvcid": "4422", "adrfam": "ipv6", "traddr": "fe80::1%eth0"},
        {"port_id": "3", "trsvcid": "4422", "adrfam": "ipv6",
         "traddr": "::ffff:192.168.1.10"},
    ]
    for body in bad_bodies:
        res = client.post("/ports", json=body)
        assert res.status_code == 400, body
    assert not (configfs / "ports").exists()


def test_delete_port_extra(client, configfs):
    client.post("/ports", json={"port_id": "3", "trsvcid": "4422"})
    res = client.delete("/ports/3")
    assert res.status_code == 200
    assert res.json()["deleted"] == "3"
    assert not (configfs / "ports" / "3").exists()
    assert client.delete("/ports/3").status_code == 404


def test_delete_port_rmdir_failure_is_not_reported_success(
        client, configfs, nvmet, monkeypatch):
    client.post("/ports", json={"port_id": "3", "trsvcid": "4422"})

    def broken_rmdir(path, *args, **kwargs):
        raise OSError("rmdir failed")

    with monkeypatch.context() as m:
        m.setattr(nvmet.os, "rmdir", broken_rmdir)
        res = client.delete("/ports/3")
        assert res.status_code == 500
        assert "failed to remove port" in res.json()["detail"]
        assert (configfs / "ports" / "3").is_dir()
    assert client.delete("/ports/3").status_code == 200


def test_delete_port_protected_rejected(client, configfs, nvmet):
    nvmet.manager.ensure_tls_port()
    res = client.delete(f"/ports/{nvmet.manager.tls_port_id}")
    assert res.status_code == 409
    assert (configfs / "ports" / nvmet.manager.tls_port_id).is_dir()


def test_delete_port_attached_subsystem_rejected(client, configfs, nvmet, tls_port):
    assert client.post("/ports", json={"port_id": "3", "trsvcid": "4422"}).status_code == 201
    client.post("/subsystems", json={"nqn": NQN})
    assert client.put(f"/subsystems/{NQN}/ports/3").status_code == 200
    res = client.delete("/ports/3")
    assert res.status_code == 409
    assert (configfs / "ports" / "3").is_dir()
    assert client.delete(f"/subsystems/{NQN}/ports/3").status_code == 200
    assert client.delete("/ports/3").status_code == 200


def test_delete_port_invalid_id(client):
    assert client.delete("/ports/bad:port").status_code == 400
    assert client.delete("/ports/absent").status_code == 404


def test_port_traversal_rejected_at_manager(nvmet, configfs):
    for pid in ("../probe", "a/b", "", ".."):
        with pytest.raises(nvmet.InvalidInput):
            nvmet.manager.delete_port(pid)
        with pytest.raises(nvmet.InvalidInput):
            nvmet.manager.create_port(pid, "4422")


def test_remove_legacy_plain_port(client, configfs, nvmet):
    """升级清理：历史明文口连同其子系统挂载一并拆除，幂等。"""
    plain = configfs / "ports" / nvmet.manager.legacy_plain_port_id
    (plain / "subsystems").mkdir(parents=True)
    os.symlink(configfs / "subsystems", plain / "subsystems" / NQN)
    assert nvmet.manager.remove_legacy_plain_port() == nvmet.manager.legacy_plain_port_id
    assert not plain.exists()
    assert nvmet.manager.remove_legacy_plain_port() is None  # 幂等


def test_remove_legacy_plain_port_rmdir_failure_raises_operation_error(
        client, configfs, nvmet, monkeypatch):
    plain = configfs / "ports" / nvmet.manager.legacy_plain_port_id
    (plain / "subsystems").mkdir(parents=True)

    def broken_rmdir(path, *args, **kwargs):
        raise OSError("rmdir failed")

    with monkeypatch.context() as m:
        m.setattr(nvmet.os, "rmdir", broken_rmdir)
        with pytest.raises(nvmet.OperationError, match="failed to remove legacy plaintext port"):
            nvmet.manager.remove_legacy_plain_port()
    assert nvmet.manager.remove_legacy_plain_port() == nvmet.manager.legacy_plain_port_id


def test_remove_legacy_plain_port_keeps_legal_tls_port_with_same_id(client, configfs, nvmet):
    """legacy 清理不得删除使用同一 id 的合法 TLS 1.3 端口及挂载。"""
    tls = configfs / "ports" / nvmet.manager.legacy_plain_port_id
    tls.mkdir(parents=True)
    (tls / "addr_trtype").write_text("tcp")
    (tls / "addr_traddr").write_text("0.0.0.0")
    (tls / "addr_adrfam").write_text("ipv4")
    (tls / "addr_trsvcid").write_text("4421")
    (tls / "addr_tsas").write_text("tls1.3")
    (tls / "subsystems").mkdir()
    os.symlink(configfs / "subsystems", tls / "subsystems" / NQN)
    assert nvmet.manager.remove_legacy_plain_port() is None
    assert (tls / "addr_tsas").read_text().strip() == "tls1.3"
    assert os.path.islink(tls / "subsystems" / NQN)


@pytest.mark.parametrize("attrs", [
    {"addr_trtype": "rdma"},
    {"addr_trsvcid": "4422"},
])
def test_remove_legacy_plain_port_ignores_unrelated_port(
        client, configfs, nvmet, attrs):
    port = configfs / "ports" / nvmet.manager.legacy_plain_port_id
    port.mkdir(parents=True)
    defaults = {"addr_trtype": "tcp", "addr_traddr": "0.0.0.0",
                "addr_adrfam": "ipv4", "addr_trsvcid": "4420"}
    defaults.update(attrs)
    for name, value in defaults.items():
        (port / name).write_text(value)
    (port / "subsystems").mkdir()
    os.symlink(configfs / "subsystems", port / "subsystems" / NQN)
    assert nvmet.manager.remove_legacy_plain_port() is None
    assert port.is_dir()
    assert os.path.islink(port / "subsystems" / NQN)


def test_remove_legacy_plain_port_skips_when_id_matches_tls_port(
        client, configfs, nvmet):
    nvmet.manager.legacy_plain_port_id = nvmet.manager.tls_port_id
    info = nvmet.manager.ensure_tls_port()
    assert info["enabled"] is True
    assert nvmet.manager.remove_legacy_plain_port() is None
    assert (configfs / "ports" / nvmet.manager.tls_port_id / "addr_tsas").read_text().strip() == "tls1.3"


# ============================ 子系统与 namespace ============================


def test_create_subsystem_strict_no_implicit_resources(client, configfs, symlinks, nvmet,
                                                       tls_port):
    """创建子系统：严格模式（allow_any_host=0），不隐式创建 namespace 或端口挂载。"""
    res = client.post("/subsystems", json={"nqn": NQN})
    assert res.status_code == 201
    assert res.json() == {"nqn": NQN}
    sub = configfs / "subsystems" / NQN
    assert (sub / "attr_allow_any_host").read_text().strip() == "0"
    ns_base = sub / "namespaces"
    assert not ns_base.exists() or list(ns_base.iterdir()) == []
    link = configfs / "ports" / nvmet.manager.tls_port_id / "subsystems" / NQN
    assert not os.path.islink(link)


def test_attach_detach_port_resources(client, configfs, symlinks, nvmet):
    """显式 port_link 资源：子系统与端口均须存在且端口为就绪 TLS 1.3 端口。"""
    nvmet.manager.ensure_tls_port()
    client.post("/subsystems", json={"nqn": NQN})
    assert client.post("/ports", json={"port_id": "3", "trsvcid": "4422"}).status_code == 201
    for pid in (nvmet.manager.tls_port_id, "3"):
        res = client.put(f"/subsystems/{NQN}/ports/{pid}")
        assert res.status_code == 200
        assert res.json() == {"nqn": NQN, "port_id": pid, "attached": True}
        link = configfs / "ports" / pid / "subsystems" / NQN
        assert os.path.islink(link)
        assert symlinks[str(link)] == str(configfs / "subsystems" / NQN)
        # 幂等
        assert client.put(f"/subsystems/{NQN}/ports/{pid}").status_code == 200
    for pid in (nvmet.manager.tls_port_id, "3"):
        res = client.delete(f"/subsystems/{NQN}/ports/{pid}")
        assert res.status_code == 200
        assert res.json() == {"nqn": NQN, "port_id": pid, "detached": True}
        assert not (configfs / "ports" / pid / "subsystems" / NQN).exists()
        # 幂等
        assert client.delete(f"/subsystems/{NQN}/ports/{pid}").status_code == 200


def test_attach_port_rejects_missing_or_unsafe_target(client, configfs, nvmet, tls_port):
    client.post("/subsystems", json={"nqn": NQN})
    assert client.put(f"/subsystems/{NQN}/ports/3").status_code == 404
    assert client.put(f"/subsystems/{NQN_B}/ports/{nvmet.manager.tls_port_id}").status_code == 404
    # 手工创建的空端口（未写 tls1.3）不可挂载，避免暴露明文端口
    (configfs / "ports" / "5").mkdir(parents=True)
    assert client.put(f"/subsystems/{NQN}/ports/5").status_code == 409
    assert client.put(f"/subsystems/{NQN}/ports/bad:port").status_code == 400
    assert client.delete(f"/subsystems/{NQN}/ports/bad:port").status_code == 400


def test_create_subsystem_no_namespace_when_not_ready(client, configfs, nvmet):
    client.post("/subsystems", json={"nqn": NQN})
    assert not os.path.exists(
        configfs / "ports" / nvmet.manager.tls_port_id / "subsystems" / NQN)


def test_create_subsystem_rejects_backing_field(client, configfs):
    """旧 {nqn, backing} 形态不再支持，避免静默丢弃 backing。"""
    res = client.post("/subsystems", json={"nqn": NQN, "backing": BACKING})
    assert res.status_code == 422
    assert not (configfs / "subsystems" / NQN).exists()


def test_create_subsystem_duplicate_409(client, configfs):
    client.post("/subsystems", json={"nqn": NQN})
    res = client.post("/subsystems", json={"nqn": NQN})
    assert res.status_code == 409


def test_create_namespace(client, configfs):
    client.post("/subsystems", json={"nqn": NQN})
    res = client.post(f"/subsystems/{NQN}/namespaces",
                      json={"nsid": 1, "backing": BACKING})
    assert res.status_code == 201
    body = res.json()
    assert body == {"nqn": NQN, "nsid": 1, "device_path": DEVICE_PATH, "enable": True}
    ns = configfs / "subsystems" / NQN / "namespaces" / "1"
    assert (ns / "device_path").read_text().strip() == DEVICE_PATH
    assert (ns / "enable").read_text().strip() == "1"


def test_multiple_namespaces_sorted(client):
    client.post("/subsystems", json={"nqn": NQN})
    for nsid, backing in ((10, BACKING), (2, BACKING_B)):
        assert client.post(f"/subsystems/{NQN}/namespaces",
                           json={"nsid": nsid, "backing": backing}).status_code == 201
    subs = {s["nqn"]: s for s in client.get("/subsystems").json()["subsystems"]}
    assert [ns["nsid"] for ns in subs[NQN]["namespaces"]] == [2, 10]
    topo = client.get("/topology").json()
    sub = {s["nqn"]: s for s in topo["subsystems"]}[NQN]
    assert [ns["nsid"] for ns in sub["namespaces"]] == [2, 10]
    assert {ns["device_path"] for ns in sub["namespaces"]} == {DEVICE_PATH, DEVICE_PATH_B}
    assert all(ns["enable"] is True for ns in sub["namespaces"])


def test_create_namespace_duplicate_409(client):
    client.post("/subsystems", json={"nqn": NQN})
    assert client.post(f"/subsystems/{NQN}/namespaces",
                       json={"nsid": 1, "backing": BACKING}).status_code == 201
    res = client.post(f"/subsystems/{NQN}/namespaces",
                      json={"nsid": 1, "backing": BACKING_B})
    assert res.status_code == 409


def test_create_namespace_missing_subsystem_404(client, configfs):
    res = client.post(f"/subsystems/{NQN}/namespaces",
                      json={"nsid": 1, "backing": BACKING})
    assert res.status_code == 404
    assert not (configfs / "subsystems" / NQN).exists()


def test_create_namespace_invalid_nsid(client, configfs):
    client.post("/subsystems", json={"nqn": NQN})
    for nsid in (0, -1):
        res = client.post(f"/subsystems/{NQN}/namespaces",
                          json={"nsid": nsid, "backing": BACKING})
        assert res.status_code == 400, nsid
    for nsid in ("abc", 1.5, None, "1/../x"):
        res = client.post(f"/subsystems/{NQN}/namespaces",
                          json={"nsid": nsid, "backing": BACKING})
        assert res.status_code == 422, nsid
    assert not (configfs / "subsystems" / NQN / "namespaces").exists()


def test_create_namespace_rejects_512_gpt(client, nvmet, configfs, monkeypatch):
    """512 字节扇区 GPT 在导出边界拒绝（手工/绕过控制面的盘也挡），且不落 configfs。"""
    seen = {}

    def fake_layout(path):
        seen["path"] = path
        return "512"

    client.post("/subsystems", json={"nqn": NQN})
    monkeypatch.setattr(nvmet, "_gpt_layout", fake_layout)
    res = client.post(f"/subsystems/{NQN}/namespaces",
                      json={"nsid": 1, "backing": BACKING})
    assert res.status_code == 400
    assert "512-byte-sector" in res.json()["detail"]
    assert seen["path"] == DEVICE_PATH
    assert not (configfs / "subsystems" / NQN / "namespaces" / "1").exists()


def test_create_namespace_allows_4k_gpt(client, nvmet, monkeypatch):
    client.post("/subsystems", json={"nqn": NQN})
    monkeypatch.setattr(nvmet, "_gpt_layout", lambda path: "4k")
    res = client.post(f"/subsystems/{NQN}/namespaces",
                      json={"nsid": 1, "backing": BACKING})
    assert res.status_code == 201


def test_backing_traversal_rejected(client, configfs):
    """backing 必须是绝对路径且不含 `..`：拒绝而不是静默按 basename 重拼。"""
    client.post("/subsystems", json={"nqn": NQN})
    for backing in ("../../etc/hostname", "/srv/../etc/hostname", "sub/x.img", ""):
        res = client.post(f"/subsystems/{NQN}/namespaces",
                          json={"nsid": 1, "backing": backing})
        assert res.status_code == 400, backing
    assert not (configfs / "subsystems" / NQN / "namespaces").exists()


def test_delete_namespace_disables_and_removes(client, configfs, nvmet, monkeypatch):
    client.post("/subsystems", json={"nqn": NQN})
    client.post(f"/subsystems/{NQN}/namespaces", json={"nsid": 1, "backing": BACKING})
    writes = []
    orig_write = nvmet.NvmetManager._write

    def spy_write(path, attr, value, newline=True):
        writes.append((os.path.basename(path), attr, value))
        return orig_write(path, attr, value, newline=newline)

    monkeypatch.setattr(nvmet.NvmetManager, "_write", staticmethod(spy_write))
    res = client.delete(f"/subsystems/{NQN}/namespaces/1")
    assert res.status_code == 200
    assert res.json() == {"nqn": NQN, "nsid": 1, "deleted": True}
    assert ("1", "enable", "0") in writes
    assert not (configfs / "subsystems" / NQN / "namespaces" / "1").exists()


def test_delete_namespace_404_cases(client, configfs):
    client.post("/subsystems", json={"nqn": NQN})
    assert client.delete(f"/subsystems/{NQN}/namespaces/1").status_code == 404
    assert client.delete(f"/subsystems/{NQN_B}/namespaces/1").status_code == 404
    for nsid in ("0", "abc", "-1"):
        assert client.delete(f"/subsystems/{NQN}/namespaces/{nsid}").status_code == 400


def test_list_subsystems(client, configfs):
    client.post("/subsystems", json={"nqn": NQN})
    client.post("/subsystems", json={"nqn": NQN + ".2"})
    client.post(f"/subsystems/{NQN}/namespaces", json={"nsid": 1, "backing": BACKING})
    res = client.get("/subsystems")
    assert res.status_code == 200
    subs = {s["nqn"]: s for s in res.json()["subsystems"]}
    assert set(subs) == {NQN, NQN + ".2"}
    assert subs[NQN]["namespaces"] == [{"nsid": 1, "device_path": DEVICE_PATH}]
    assert subs[NQN]["hosts"] == []
    assert subs[NQN]["controllers"] == []
    assert subs[NQN]["ports"] == []
    assert subs[NQN + ".2"]["namespaces"] == []


def test_list_subsystems_controllers_and_ports(client, configfs):
    """控制器目录 = 活跃 NVMe/TCP 会话；ports symlink = 已导出挂端口。"""
    client.post("/subsystems", json={"nqn": NQN})
    (configfs / "subsystems" / NQN / "controllers" / HOST_NQN).mkdir(parents=True)
    port_subs = configfs / "ports" / "1" / "subsystems"
    port_subs.mkdir(parents=True)
    os.symlink(configfs / "subsystems" / NQN, port_subs / NQN)
    subs = {s["nqn"]: s for s in client.get("/subsystems").json()["subsystems"]}
    assert subs[NQN]["controllers"] == [HOST_NQN]
    assert subs[NQN]["ports"] == ["1"]


# ============================ 全局 host 与准入 ============================


def test_set_host_key_creates_global_only(client, configfs):
    """POST /hosts 只写全局 dhchap_key（只写不回显），不授予任何子系统。"""
    res = client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    assert res.status_code == 201
    assert res.json() == {"hostnqn": HOST_NQN, "dhchap_configured": True}
    assert SECRET not in res.text
    host_dir = configfs / "hosts" / HOST_NQN
    assert (host_dir / "dhchap_key").read_text() == SECRET  # newline=False
    assert not (configfs / "subsystems").exists()
    # 幂等更新：覆盖为同一 host 的新密钥
    res = client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET_2})
    assert res.status_code == 201
    assert (host_dir / "dhchap_key").read_text() == SECRET_2
    assert SECRET_2 not in res.text


def test_set_host_key_invalid(client, configfs):
    bad = "nqn.2026-12.com.test:../../hosts"
    assert client.post("/hosts", json={"hostnqn": bad, "secret": SECRET}).status_code == 400
    assert client.post("/hosts", json={"hostnqn": "", "secret": SECRET}).status_code == 400
    assert client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": ""}).status_code == 400
    assert client.post("/hosts", json={"hostnqn": HOST_NQN,
                                       "secret": "bad\nsecret"}).status_code == 400
    assert not (configfs / "hosts").exists()


def test_grant_host(client, configfs, symlinks):
    """PUT /subsystems/{nqn}/hosts 只授予已有全局 host（严格模式 + 绝对 symlink）。"""
    client.post("/subsystems", json={"nqn": NQN})
    # 模拟遗留/手工创建的宽松子系统（内核默认 allow_any_host=1）
    (configfs / "subsystems" / NQN / "attr_allow_any_host").write_text("1")
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    res = client.put(f"/subsystems/{NQN}/hosts", json={"hostnqn": HOST_NQN})
    assert res.status_code == 200
    assert res.json() == {"nqn": NQN, "hostnqn": HOST_NQN, "granted": True}
    assert (configfs / "subsystems" / NQN / "attr_allow_any_host").read_text().strip() == "0"
    host_dir = configfs / "hosts" / HOST_NQN
    link = configfs / "subsystems" / NQN / "allowed_hosts" / HOST_NQN
    assert os.path.islink(link)
    assert symlinks[str(link)] == str(host_dir)
    # 幂等
    assert client.put(f"/subsystems/{NQN}/hosts",
                      json={"hostnqn": HOST_NQN}).status_code == 200
    assert (host_dir / "dhchap_key").read_text() == SECRET


def test_grant_host_missing_subsystem_404(client):
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    res = client.put(f"/subsystems/{NQN}/hosts", json={"hostnqn": HOST_NQN})
    assert res.status_code == 404


def test_grant_host_missing_global_host_404(client):
    client.post("/subsystems", json={"nqn": NQN})
    res = client.put(f"/subsystems/{NQN}/hosts", json={"hostnqn": HOST_NQN})
    assert res.status_code == 404
    assert "host" in res.json()["detail"].lower()


def test_grant_host_rejects_secret_field(client, configfs):
    client.post("/subsystems", json={"nqn": NQN})
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    res = client.put(f"/subsystems/{NQN}/hosts",
                     json={"hostnqn": HOST_NQN, "secret": SECRET})
    assert res.status_code == 422
    assert not (configfs / "subsystems" / NQN / "allowed_hosts" / HOST_NQN).exists()


def test_revoke_host_keeps_global(client, configfs):
    client.post("/subsystems", json={"nqn": NQN})
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    client.put(f"/subsystems/{NQN}/hosts", json={"hostnqn": HOST_NQN})
    res = client.delete(f"/subsystems/{NQN}/hosts/{HOST_NQN}")
    assert res.status_code == 200
    assert res.json() == {"nqn": NQN, "hostnqn": HOST_NQN, "revoked": True}
    assert not (configfs / "subsystems" / NQN / "allowed_hosts" / HOST_NQN).exists()
    # 全局 host 资源与生命周期独立：不随准入撤销删除
    assert (configfs / "hosts" / HOST_NQN / "dhchap_key").read_text() == SECRET
    # 链接已不存在仍幂等
    assert client.delete(f"/subsystems/{NQN}/hosts/{HOST_NQN}").status_code == 200
    assert client.delete(f"/subsystems/{NQN_B}/hosts/{HOST_NQN}").status_code == 404


def test_delete_global_host_rules(client, configfs):
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    res = client.delete(f"/hosts/{HOST_NQN}")
    assert res.status_code == 200
    assert res.json() == {"hostnqn": HOST_NQN, "deleted": True}
    assert not (configfs / "hosts" / HOST_NQN).exists()
    res = client.delete(f"/hosts/{HOST_NQN}")
    assert res.status_code == 200
    assert res.json()["deleted"] is False
    # 仍被 allowed_hosts 引用时拒绝删除
    client.post("/subsystems", json={"nqn": NQN})
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    client.put(f"/subsystems/{NQN}/hosts", json={"hostnqn": HOST_NQN})
    res = client.delete(f"/hosts/{HOST_NQN}")
    assert res.status_code == 409
    assert "host" in res.json()["detail"].lower()
    assert (configfs / "hosts" / HOST_NQN).is_dir()
    client.delete(f"/subsystems/{NQN}/hosts/{HOST_NQN}")
    assert client.delete(f"/hosts/{HOST_NQN}").status_code == 200
    assert not (configfs / "hosts" / HOST_NQN).exists()


def test_delete_global_host_rmdir_failure_is_not_reported_success(
        client, configfs, nvmet, monkeypatch):
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})

    def broken_rmdir(path, *args, **kwargs):
        raise OSError("rmdir failed")

    with monkeypatch.context() as m:
        m.setattr(nvmet.os, "rmdir", broken_rmdir)
        res = client.delete(f"/hosts/{HOST_NQN}")
        assert res.status_code == 500
        assert "failed to remove host" in res.json()["detail"]
        assert (configfs / "hosts" / HOST_NQN).is_dir()
    assert client.delete(f"/hosts/{HOST_NQN}").status_code == 200


def test_delete_subsystem_gc_host_entry(client, configfs):
    """删除子系统回收其 host 链：全局条目在最后一个引用消失后才删（无引用残留即回收）。"""
    for nqn in (NQN, NQN_B):
        client.post("/subsystems", json={"nqn": nqn})
        client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
        client.put(f"/subsystems/{nqn}/hosts", json={"hostnqn": HOST_NQN})
    assert client.delete(f"/subsystems/{NQN}").status_code == 200
    assert (configfs / "hosts" / HOST_NQN).is_dir()   # 仍被 worker-01-b 引用
    assert client.delete(f"/subsystems/{NQN_B}").status_code == 200
    assert not (configfs / "hosts" / HOST_NQN).exists()


def test_delete_subsystem_detaches_port(client, configfs, nvmet, tls_port):
    client.post("/subsystems", json={"nqn": NQN})
    assert client.post("/ports", json={"port_id": "3", "trsvcid": "4422"}).status_code == 201
    assert client.put(f"/subsystems/{NQN}/ports/3").status_code == 200
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    client.put(f"/subsystems/{NQN}/hosts", json={"hostnqn": HOST_NQN})
    assert os.path.islink(configfs / "ports" / "3" / "subsystems" / NQN)
    res = client.delete(f"/subsystems/{NQN}")
    assert res.status_code == 200
    assert not (configfs / "subsystems" / NQN).exists()
    assert not (configfs / "ports" / "3" / "subsystems" / NQN).exists()


def test_delete_subsystem_cleanup_and_order(client, configfs, nvmet, keyring, tls_port,
                                            monkeypatch):
    """删除顺序：清 PSK → 摘全部端口 → 禁用并删 namespace → 摘 host 准入 → 删本体 → GC host。"""
    client.post("/subsystems", json={"nqn": NQN})
    for nsid, backing in ((1, BACKING), (2, BACKING_B)):
        client.post(f"/subsystems/{NQN}/namespaces",
                    json={"nsid": nsid, "backing": backing})
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    client.put(f"/subsystems/{NQN}/hosts", json={"hostnqn": HOST_NQN})
    client.put(f"/subsystems/{NQN}/tls", json={"hostnqn": HOST_NQN, "psk": PSK_HEX})
    assert client.post("/ports", json={"port_id": "3", "trsvcid": "4422"}).status_code == 201
    assert client.put(f"/subsystems/{NQN}/ports/3").status_code == 200
    assert client.put(f"/subsystems/{NQN}/ports/{nvmet.manager.tls_port_id}").status_code == 200

    events: list[str] = []
    enable_writes: list[tuple[str, str]] = []

    orig_keys = keyring.delete_keys_for_subsystem

    def spy_keys(subsysnqn):
        events.append("delete_keys")
        return orig_keys(subsysnqn)

    orig_detach = nvmet.manager._detach_all_ports

    def spy_detach(nqn):
        events.append("detach_ports")
        return orig_detach(nqn)

    orig_ns = nvmet.manager._remove_namespaces

    def spy_ns(sub):
        events.append("remove_namespaces")
        return orig_ns(sub)

    orig_revoke = nvmet.manager._revoke_subsystem_hosts

    def spy_revoke(sub):
        events.append("revoke_hosts")
        return orig_revoke(sub)

    orig_gc = nvmet.manager._gc_host

    def spy_gc(hostnqn):
        assert not (configfs / "subsystems" / NQN).exists()
        events.append("gc_hosts")
        return orig_gc(hostnqn)

    orig_write = nvmet.NvmetManager._write

    def spy_write(path, attr, value, newline=True):
        if attr == "enable":
            enable_writes.append((os.path.basename(path), value))
        return orig_write(path, attr, value, newline=newline)

    monkeypatch.setattr(keyring, "delete_keys_for_subsystem", spy_keys)
    monkeypatch.setattr(nvmet.manager, "_detach_all_ports", spy_detach)
    monkeypatch.setattr(nvmet.manager, "_remove_namespaces", spy_ns)
    monkeypatch.setattr(nvmet.manager, "_revoke_subsystem_hosts", spy_revoke)
    monkeypatch.setattr(nvmet.manager, "_gc_host", spy_gc)
    monkeypatch.setattr(nvmet.NvmetManager, "_write", staticmethod(spy_write))

    assert client.delete(f"/subsystems/{NQN}").status_code == 200
    assert events == ["delete_keys", "detach_ports", "remove_namespaces",
                      "revoke_hosts", "gc_hosts"]
    assert enable_writes == [("1", "0"), ("2", "0")]
    assert keyring.keys == {}
    assert not (configfs / "ports" / nvmet.manager.tls_port_id / "subsystems" / NQN).exists()
    assert not (configfs / "ports" / "3" / "subsystems" / NQN).exists()
    assert not (configfs / "subsystems" / NQN).exists()
    assert not (configfs / "hosts" / HOST_NQN).exists()


def test_delete_namespace_rmdir_failure_is_not_reported_success(
        client, configfs, nvmet, monkeypatch):
    client.post("/subsystems", json={"nqn": NQN})
    client.post(f"/subsystems/{NQN}/namespaces", json={"nsid": 1, "backing": BACKING})

    def broken_rmdir(path, *args, **kwargs):
        raise OSError("rmdir failed")

    with monkeypatch.context() as m:
        m.setattr(nvmet.os, "rmdir", broken_rmdir)
        res = client.delete(f"/subsystems/{NQN}/namespaces/1")
        assert res.status_code == 500
        assert "failed to remove namespace" in res.json()["detail"]
        assert (configfs / "subsystems" / NQN / "namespaces" / "1").is_dir()
    assert client.delete(f"/subsystems/{NQN}/namespaces/1").status_code == 200


def test_delete_subsystem_rmdir_failure_is_not_reported_success(
        client, configfs, nvmet, monkeypatch):
    client.post("/subsystems", json={"nqn": NQN})

    def broken_rmdir(path, *args, **kwargs):
        raise OSError("rmdir failed")

    with monkeypatch.context() as m:
        m.setattr(nvmet.os, "rmdir", broken_rmdir)
        res = client.delete(f"/subsystems/{NQN}")
        assert res.status_code == 500
        assert "failed to remove subsystem" in res.json()["detail"]
        assert (configfs / "subsystems" / NQN).is_dir()
    assert client.delete(f"/subsystems/{NQN}").status_code == 200


def test_delete_subsystem_failure_still_gc_host(
        client, configfs, nvmet, monkeypatch):
    """删子系统本体失败时，已摘除引用的全局 host 条目仍须回收，避免重试后孤儿残留。"""
    client.post("/subsystems", json={"nqn": NQN})
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    assert client.put(f"/subsystems/{NQN}/hosts", json={"hostnqn": HOST_NQN}).status_code == 200
    assert (configfs / "hosts" / HOST_NQN).is_dir()

    real_rmdir = nvmet.os.rmdir
    failed = False

    def fail_subsystem_once(path, *args, **kwargs):
        nonlocal failed
        if path.endswith(os.path.join("subsystems", NQN)) and not failed:
            failed = True
            raise OSError("rmdir failed")
        return real_rmdir(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(nvmet.os, "rmdir", fail_subsystem_once)
        res = client.delete(f"/subsystems/{NQN}")
        assert res.status_code == 500
        assert failed
        assert (configfs / "subsystems" / NQN).is_dir()
        assert not (configfs / "hosts" / HOST_NQN).exists()
    assert client.delete(f"/subsystems/{NQN}").status_code == 200
    assert not (configfs / "subsystems" / NQN).exists()


def test_delete_subsystem_404(client, configfs):
    res = client.delete(f"/subsystems/{NQN}")
    assert res.status_code == 404


# ============================ 拓扑可观测性 ============================


def test_topology_empty(client, configfs):
    res = client.get("/topology")
    assert res.status_code == 200
    assert res.json() == {"ports": [], "subsystems": [], "hosts": []}


def test_topology_full_without_secret_leak(client, configfs, nvmet, keyring, tls_port):
    """拓扑覆盖多端口、多 namespace、host 认证/TLS 在位与 controller 条目，且不含密钥/PSK。"""
    assert nvmet.manager.ensure_tls_port()["enabled"] is True
    assert client.post("/ports", json={"port_id": "3", "trsvcid": "4422"}).status_code == 201
    client.post("/subsystems", json={"nqn": NQN})
    for nsid, backing in ((1, BACKING), (2, BACKING_B)):
        client.post(f"/subsystems/{NQN}/namespaces",
                    json={"nsid": nsid, "backing": backing})
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    client.put(f"/subsystems/{NQN}/hosts", json={"hostnqn": HOST_NQN})
    client.put(f"/subsystems/{NQN}/tls", json={"hostnqn": HOST_NQN, "psk": PSK_HEX})
    assert client.post("/ports", json={"port_id": "3", "trsvcid": "4422"}).status_code == 201
    assert client.put(f"/subsystems/{NQN}/ports/3").status_code == 200
    assert client.put(f"/subsystems/{NQN}/ports/{nvmet.manager.tls_port_id}").status_code == 200
    (configfs / "subsystems" / NQN / "controllers" / "17").mkdir(parents=True)
    # 仅有全局目录、无 dhchap_key → dhchap_configured=false
    (configfs / "hosts" / HOST_NQN_2).mkdir(parents=True)

    res = client.get("/topology")
    assert res.status_code == 200
    topo = res.json()
    assert set(topo) == {"ports", "subsystems", "hosts"}

    ports = {p["port_id"]: p for p in topo["ports"]}
    assert set(ports) == {nvmet.manager.tls_port_id, "3"}
    assert ports[nvmet.manager.tls_port_id] == {
        "port_id": nvmet.manager.tls_port_id, "trtype": "tcp", "adrfam": "ipv4",
        "traddr": "0.0.0.0", "trsvcid": "4421", "tsas": "tls1.3",
        "ready": True, "protected": True, "subsystems": [NQN],
    }
    extra = ports["3"]
    assert extra == {
        "port_id": "3", "trtype": "tcp", "adrfam": "ipv4",
        "traddr": "0.0.0.0", "trsvcid": "4422", "tsas": "tls1.3",
        "ready": True, "protected": False, "subsystems": [NQN],
    }

    subs = {s["nqn"]: s for s in topo["subsystems"]}
    assert set(subs) == {NQN}
    sub = subs[NQN]
    assert sub["nqn"] == NQN
    assert sub["allow_any_host"] is False
    assert sub["namespaces"] == [
        {"nsid": 1, "device_path": DEVICE_PATH, "enable": True},
        {"nsid": 2, "device_path": DEVICE_PATH_B, "enable": True},
    ]
    assert sub["ports"] == sorted([nvmet.manager.tls_port_id, "3"])
    assert sub["hosts"] == [{
        "hostnqn": HOST_NQN, "dhchap_configured": True, "tls_psk_present": True,
    }]
    assert sub["controllers"] == [{"id": "17"}]

    hosts = {h["hostnqn"]: h for h in topo["hosts"]}
    assert hosts[HOST_NQN] == {
        "hostnqn": HOST_NQN, "dhchap_configured": True,
        "allowed_subsystems": [NQN],
    }
    assert hosts[HOST_NQN_2] == {
        "hostnqn": HOST_NQN_2, "dhchap_configured": False,
        "allowed_subsystems": [],
    }
    assert SECRET not in res.text
    assert PSK_HEX not in res.text


def test_topology_tls_psk_absent_then_present(client, configfs, nvmet, keyring):
    client.post("/subsystems", json={"nqn": NQN})
    client.post("/hosts", json={"hostnqn": HOST_NQN, "secret": SECRET})
    client.put(f"/subsystems/{NQN}/hosts", json={"hostnqn": HOST_NQN})
    sub = client.get("/topology").json()["subsystems"][0]
    assert sub["hosts"][0]["tls_psk_present"] is False
    client.put(f"/subsystems/{NQN}/tls", json={"hostnqn": HOST_NQN, "psk": PSK_HEX})
    sub = client.get("/topology").json()["subsystems"][0]
    assert sub["hosts"][0]["tls_psk_present"] is True


def test_topology_namespace_disabled_and_allow_any_host(client, configfs):
    client.post("/subsystems", json={"nqn": NQN})
    client.post(f"/subsystems/{NQN}/namespaces", json={"nsid": 1, "backing": BACKING})
    (configfs / "subsystems" / NQN / "attr_allow_any_host").write_text("1")
    (configfs / "subsystems" / NQN / "namespaces" / "1" / "enable").write_text("0")
    sub = client.get("/topology").json()["subsystems"][0]
    assert sub["allow_any_host"] is True
    assert sub["namespaces"] == [
        {"nsid": 1, "device_path": DEVICE_PATH, "enable": False}]
    assert sub["ports"] == []
    assert sub["hosts"] == []
    assert sub["controllers"] == []


# ============================ kick 与 TLS-PSK ============================


def test_kick_subsystem_reattaches_port(client, configfs, nvmet, tls_port):
    """踢连接 = 摘端口挂载再挂回：返回被踢端口，挂载关系保留（后续认证连接可用）。"""
    nvmet.manager.ensure_tls_port()
    client.post("/subsystems", json={"nqn": NQN})
    link = configfs / "ports" / nvmet.manager.tls_port_id / "subsystems" / NQN
    assert client.put(f"/subsystems/{NQN}/ports/{nvmet.manager.tls_port_id}").status_code == 200
    assert os.path.islink(link)
    res = client.post(f"/subsystems/{NQN}/kick")
    assert res.status_code == 200
    assert res.json()["kicked_ports"] == [nvmet.manager.tls_port_id]
    assert os.path.islink(link)


def test_kick_subsystem_detaches_then_attaches(client, configfs, nvmet, tls_port, monkeypatch):
    """踢连接必须真的先摘再挂：只 detach 不 attach 会让子系统永久下线。"""
    nvmet.manager.ensure_tls_port()
    client.post("/subsystems", json={"nqn": NQN})
    assert client.put(f"/subsystems/{NQN}/ports/{nvmet.manager.tls_port_id}").status_code == 200
    calls = []
    real_attach = nvmet.manager.attach_port

    def spy_attach(nqn, port_id=None):
        calls.append((nqn, port_id))
        return real_attach(nqn, port_id)

    monkeypatch.setattr(nvmet.manager, "attach_port", spy_attach)
    res = client.post(f"/subsystems/{NQN}/kick")
    assert res.status_code == 200
    assert calls == [(NQN, nvmet.manager.tls_port_id)]


def test_kick_subsystem_without_attached_port_noop(client, configfs, nvmet):
    """未挂任何端口：空操作，不报错。"""
    client.post("/subsystems", json={"nqn": NQN})
    res = client.post(f"/subsystems/{NQN}/kick")
    assert res.status_code == 200
    assert res.json()["kicked_ports"] == []


def test_kick_subsystem_missing_404(client, configfs):
    assert client.post(f"/subsystems/{NQN}/kick").status_code == 404


def test_kick_subsystem_multiple_ports(client, configfs, nvmet, tls_port):
    """同一子系统挂多个端口时逐口踢，按端口 id 排序返回。"""
    nvmet.manager.ensure_tls_port()
    client.post("/subsystems", json={"nqn": NQN})
    assert client.post("/ports", json={"port_id": "9", "trsvcid": "4429"}).status_code == 201
    assert client.put(f"/subsystems/{NQN}/ports/{nvmet.manager.tls_port_id}").status_code == 200
    assert client.put(f"/subsystems/{NQN}/ports/9").status_code == 200
    res = client.post(f"/subsystems/{NQN}/kick")
    assert res.status_code == 200
    assert res.json()["kicked_ports"] == sorted([nvmet.manager.tls_port_id, "9"])
    assert os.path.islink(configfs / "ports" / "9" / "subsystems" / NQN)


def test_set_tls_key_injects_without_implicit_port_attach(client, configfs, nvmet, keyring, tls_port):
    """TLS-PSK 供给只写 keyring；端口挂载由显式 port link 完成。"""
    client.post("/subsystems", json={"nqn": NQN})
    res = client.put(f"/subsystems/{NQN}/tls",
                     json={"hostnqn": HOST_NQN, "psk": PSK_HEX})
    assert res.status_code == 200
    assert keyring.keys[(HOST_NQN, NQN)] == bytes.fromhex(PSK_HEX)
    link = configfs / "ports" / nvmet.manager.tls_port_id / "subsystems" / NQN
    assert not os.path.islink(link)
    attach = client.put(f"/subsystems/{NQN}/ports/{nvmet.manager.tls_port_id}")
    assert attach.status_code == 200
    assert os.path.islink(link)


def test_set_tls_key_rejects_bad_psk(client, configfs, keyring, tls_port):
    client.post("/subsystems", json={"nqn": NQN})
    assert client.put(f"/subsystems/{NQN}/tls",
                      json={"hostnqn": HOST_NQN, "psk": "zz"}).status_code == 400
    assert client.put(f"/subsystems/{NQN}/tls",
                      json={"hostnqn": HOST_NQN, "psk": "ab" * 16}).status_code == 400
    assert keyring.keys == {}


def test_set_tls_key_missing_subsystem_404(client, configfs, keyring, tls_port):
    res = client.put(f"/subsystems/{NQN}/tls",
                     json={"hostnqn": HOST_NQN, "psk": PSK_HEX})
    assert res.status_code == 404


def test_set_tls_key_409_when_tls_disabled(client, configfs, nvmet, keyring, monkeypatch):
    """TLS 端口未配置（NVMET_TLS_PORT_ID 空）→ 明确 409，不静默写入。"""
    monkeypatch.setattr(nvmet.manager, "tls_port_id", "")
    client.post("/subsystems", json={"nqn": NQN})
    res = client.put(f"/subsystems/{NQN}/tls",
                     json={"hostnqn": HOST_NQN, "psk": PSK_HEX})
    assert res.status_code == 409


def test_delete_tls_key(client, configfs, keyring, tls_port):
    client.post("/subsystems", json={"nqn": NQN})
    client.put(f"/subsystems/{NQN}/tls", json={"hostnqn": HOST_NQN, "psk": PSK_HEX})
    res = client.delete(f"/subsystems/{NQN}/tls/{HOST_NQN}")
    assert res.status_code == 200
    assert res.json()["deleted"] is True
    assert (HOST_NQN, NQN) not in keyring.keys


def test_delete_tls_key_absent_is_false(client, configfs, keyring, tls_port):
    res = client.delete(f"/subsystems/{NQN}/tls/{HOST_NQN}")
    assert res.status_code == 200
    assert res.json()["deleted"] is False


def test_get_tls_key_status(client, configfs, keyring, tls_port):
    """GET 查询 PSK 在位：写入后 present+serial，删除后 absent（控制面对账依据）。"""
    client.post("/subsystems", json={"nqn": NQN})
    client.put(f"/subsystems/{NQN}/tls", json={"hostnqn": HOST_NQN, "psk": PSK_HEX})
    res = client.get(f"/subsystems/{NQN}/tls/{HOST_NQN}")
    assert res.status_code == 200
    assert res.json()["present"] is True and res.json()["serials"]
    client.delete(f"/subsystems/{NQN}/tls/{HOST_NQN}")
    res = client.get(f"/subsystems/{NQN}/tls/{HOST_NQN}")
    assert res.status_code == 200 and res.json()["present"] is False


def test_delete_subsystem_clears_tls_keys(client, configfs, keyring, tls_port):
    """删除子系统按 subsysnqn 清掉 .nvme 里的 PSK，避免旧 key 继续完成握手。"""
    client.post("/subsystems", json={"nqn": NQN})
    client.put(f"/subsystems/{NQN}/tls", json={"hostnqn": HOST_NQN, "psk": PSK_HEX})
    assert (HOST_NQN, NQN) in keyring.keys
    assert client.delete(f"/subsystems/{NQN}").status_code == 200
    assert keyring.keys == {}


def test_gc_orphan_tls_keys(configfs, nvmet, keyring):
    """启动 GC：只清无对应子系统的 key，不动仍存在子系统的 key。"""
    os.makedirs(configfs / "subsystems" / NQN, exist_ok=True)
    keyring.set_key(HOST_NQN, NQN, bytes.fromhex(PSK_HEX))
    keyring.set_key(HOST_NQN, "nqn.2026-12.com.test.gone", bytes.fromhex(PSK_HEX))
    removed = nvmet.manager.gc_orphan_tls_keys()
    assert (HOST_NQN, "nqn.2026-12.com.test.gone") in removed
    assert (HOST_NQN, NQN) in keyring.keys
    assert (HOST_NQN, "nqn.2026-12.com.test.gone") not in keyring.keys


# ============================ 路径穿越与非法输入 ============================


def test_subsystem_nqn_traversal_rejected(client, configfs):
    """NQN 直接拼进 configfs 路径：非 nqn. 形态、含 `..` 或分隔符一律 400。"""
    for nqn in ("nqn.2026-12.com.test:../../probe", "nqn.2026-12.com.test:..",
                "nqn.2026-12.com.test/a", "probe"):
        res = client.post("/subsystems", json={"nqn": nqn})
        assert res.status_code == 400, nqn
    base = configfs / "subsystems"
    assert not base.exists() or list(base.iterdir()) == []
    assert client.delete("/subsystems/nqn.2026-12.com.test:..").status_code == 400


def test_namespace_nsid_traversal_rejected(client, nvmet, configfs):
    client.post("/subsystems", json={"nqn": NQN})
    for nsid in ("1/../x", "../1", "1..2", ""):
        with pytest.raises(nvmet.InvalidInput):
            nvmet.manager.create_namespace(NQN, nsid, BACKING)
        with pytest.raises(nvmet.InvalidInput):
            nvmet.manager.delete_namespace(NQN, nsid)
    assert not (configfs / "subsystems" / NQN / "namespaces").exists()


def test_host_nqn_traversal_rejected(client, configfs, keyring, tls_port):
    """hostnqn 拼进 hosts/<hostnqn> 与 keyring identity：含 `..`/分隔符一律 400，且不落盘。"""
    client.post("/subsystems", json={"nqn": NQN})
    bad = "nqn.2026-12.com.test:../../hosts"
    assert client.post("/hosts", json={"hostnqn": bad, "secret": SECRET}).status_code == 400
    assert client.put(f"/subsystems/{NQN}/hosts",
                      json={"hostnqn": bad}).status_code == 400
    assert client.delete(f"/subsystems/{NQN}/hosts/{bad}").status_code == 400
    assert client.delete(f"/hosts/{bad}").status_code == 400
    assert not (configfs / "hosts").exists()
    assert client.put(f"/subsystems/{NQN}/tls",
                      json={"hostnqn": bad, "psk": PSK_HEX}).status_code == 400
    assert keyring.keys == {}


def test_partial_requests_rejected(client):
    assert client.post("/ports", json={"port_id": "3"}).status_code == 422
    assert client.post("/subsystems", json={}).status_code == 422
    assert client.post(f"/subsystems/{NQN}/namespaces",
                       json={"nsid": 1}).status_code == 422
    assert client.post("/hosts", json={"hostnqn": HOST_NQN}).status_code == 422
    assert client.put(f"/subsystems/{NQN}/hosts", json={}).status_code == 422


# ============================ keyring 单元测试（保留） ============================


def test_key_serials_scoped_to_nvme_keyring(nvmet, tmp_path, monkeypatch):
    """回归：只认 .nvme 内挂载的 key，忽略 /proc/keys 里其它 keyring 的同名条目。

    真实故障：手工 `keyctl padd` 进会话 keyring 的旧 psk key 对 root 进程在 /proc/keys
    可见，但不在 .nvme 里；按 /proc/keys 全局找 key 会命中它，UNLINK 得 ENOENT（实测），
    整条 TLS 推送 500；且 .nvme 里真正的旧 key 不被摘除，重复 key 越积越多。
    """
    import struct

    kf = tmp_path / "keys"
    # 顺序即 /proc/keys 顺序：0x11 是「可见但不在 .nvme」的陈旧同名 key，摆在最前
    kf.write_text(
        "00000010 I------     1 perm 1f1f0000     0     0 keyring   .nvme: 1\n"
        "00000011 I--Q---     1 perm 3b010000     0     0 psk       NVMe0R01 h s\n"
        "00000012 I--Q---     1 perm 3b010000     0     0 psk       NVMe0R01 h s\n",
        encoding="utf-8")
    nk = nvmet.NvmePskKeyring(keys_file=str(kf))

    class _FakeLibc:
        """.nvme 内实际只挂 0x12；0x11 只存在于别的 keyring。"""

        def syscall(self, nr, op, *args):
            if op == nvmet.NvmePskKeyring._KEYCTL_READ:
                buf, buflen = args[1], args[2]
                data = struct.pack("<i", 0x12)
                buf.raw = data + b"\x00" * (buflen - len(data))
                return len(data)
            return 0

    monkeypatch.setattr(nk, "_libc", _FakeLibc())
    assert nk._key_serials("NVMe0R01 h s") == [0x12]


def test_keyring_serial_found_when_empty(nvmet, tmp_path):
    """回归：空 keyring 在 /proc/keys 里渲染为 `.nvme: empty`（后缀不是数字）。

    真实故障：宿主重启后 nvme-keyring 模块把 .nvme 重建为空，/proc/keys 显示
    `.nvme: empty`；旧解析只剥离 `: <digits>`，于是 keyring_serial() 找不到 .nvme →
    `PUT /subsystems/{nqn}/tls` 恒定 500 → reconcile 再也注不回 PSK（新 TLS 连接全超时）。
    """
    kf = tmp_path / "keys"
    kf.write_text(
        "20f492d5 I------     4 perm 1f1f0000     0     0 keyring   .nvme: empty\n",
        encoding="utf-8")
    nk = nvmet.NvmePskKeyring(keys_file=str(kf))
    assert nk.keyring_serial() == 0x20F492D5


def test_key_serials_describe_linked_key_missing_from_proc(nvmet, tmp_path, monkeypatch):
    """回归：linked 到 .nvme 但 /proc/keys 不可见的旧 psk 必须能被 DESCRIBE 找到并摘除。

    真实故障：轮换时 add_key 复用旧 key（返回旧 serial），tlshd 仍用旧 PSK；仅靠
    /proc/keys 过滤会漏删。KEYCTL_DESCRIBE 对 user View 权限可用，不要求 possess。
    """
    import struct

    kf = tmp_path / "keys"
    kf.write_text(
        "00000010 I------     1 perm 1f1f0000     0     0 keyring   .nvme: 1\n"
        "00000012 I--Q---     1 perm 3b010000     0     0 psk       NVMe0R01 h s\n",
        encoding="utf-8")
    nk = nvmet.NvmePskKeyring(keys_file=str(kf))

    class _FakeLibc:
        """.nvme 内只挂 0x13；0x13 不出现在 /proc/keys。"""

        def syscall(self, nr, op, *args):
            if op == nvmet.NvmePskKeyring._KEYCTL_READ:
                buf, buflen = args[1], args[2]
                data = struct.pack("<i", 0x13)
                buf.raw = data + b"\x00" * (buflen - len(data))
                return len(data)
            if op == nvmet.NvmePskKeyring._KEYCTL_DESCRIBE:
                buf, buflen = args[1], args[2]
                desc = b"psk;0;0;3b010000;NVMe0R01 h s\x00"
                buf.raw = desc + b"\x00" * (buflen - len(desc))
                return len(desc)
            return 0

    monkeypatch.setattr(nk, "_libc", _FakeLibc())
    assert nk._key_serials("NVMe0R01 h s") == [0x13]


def test_operation_id_header_logged_and_echoed(client, caplog):
    with caplog.at_level("INFO", logger="nvmet-host"):
        res = client.get("/capabilities",
                         headers={"X-Hexchora-Operation-Id": "op-trace-1"})
    assert res.status_code == 200
    assert res.headers.get("X-Hexchora-Operation-Id") == "op-trace-1"
    assert any("operation_id=op-trace-1" in rec.getMessage() for rec in caplog.records)


def test_ensure_strict_and_enable_namespace_routes(client, configfs, tls_port):
    assert client.post("/subsystems", json={"nqn": NQN}).status_code == 201
    sub = configfs / "subsystems" / NQN
    (sub / "attr_allow_any_host").write_text("1", encoding="utf-8")
    res = client.put(f"/subsystems/{NQN}/strict")
    assert res.status_code == 200 and res.json()["allow_any_host"] is False
    assert (sub / "attr_allow_any_host").read_text().strip() == "0"
    assert client.put("/subsystems/nqn.2026-12.com.absent/strict").status_code == 404

    assert client.post(f"/subsystems/{NQN}/namespaces",
                       json={"nsid": 1, "backing": BACKING}).status_code == 201
    ns = sub / "namespaces" / "1"
    (ns / "enable").write_text("0", encoding="utf-8")
    res = client.put(f"/subsystems/{NQN}/namespaces/1/enable")
    assert res.status_code == 200 and res.json() == {"nqn": NQN, "nsid": 1, "enable": True}
    assert (ns / "enable").read_text().strip() == "1"
    assert client.put(f"/subsystems/{NQN}/namespaces/2/enable").status_code == 404


def test_tls_key_routes_map_keyring_runtime_errors(client, configfs, nvmet, keyring,
                                                   tls_port, monkeypatch):
    client.post("/subsystems", json={"nqn": NQN})

    def boom(*args, **kwargs):
        raise RuntimeError("kernel keyring '.nvme' not found")

    monkeypatch.setattr(nvmet.manager.keyring, "set_key", boom)
    res = client.put(f"/subsystems/{NQN}/tls",
                     json={"hostnqn": HOST_NQN, "psk": PSK_HEX})
    assert res.status_code == 500
    assert "keyring inject failed" in res.json()["detail"]
    monkeypatch.setattr(nvmet.manager.keyring, "delete_key", boom)
    res = client.delete(f"/subsystems/{NQN}/tls/{HOST_NQN}")
    assert res.status_code == 500
    assert "keyring delete failed" in res.json()["detail"]
