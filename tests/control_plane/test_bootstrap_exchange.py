"""一次性管理凭据交换（bootstrap_exchange）。

交换包是 admin.conf 的副本：只读源目录内的普通文件、包内相对路径、ready 清单
最后写入并含逐文件 SHA-256；request 只在 ready 成功后删除。
"""

import hashlib
import json
import os

import pytest
import yaml

from control_plane.app.auth import bootstrap_exchange
from control_plane.app import pki


def _write_source(tmp_path):
    """构造真实布局的 admin.conf + 证书文件（内容不参与校验，交换只复制字节）。"""
    state = tmp_path / "state"
    (state / "certs").mkdir(parents=True)
    (state / "pki" / "users" / "admin").mkdir(parents=True)
    (state / "certs" / "server.crt").write_text("server-ca", encoding="utf-8")
    (state / "pki" / "users" / "admin" / "client.crt").write_text("client-cert", encoding="utf-8")
    (state / "pki" / "users" / "admin" / "client.key").write_text("client-key", encoding="utf-8")
    admin_conf = state / "admin.conf"
    admin_conf.write_text(
        "server: https://127.0.0.1/api/cp\n"
        "certificate-authority: certs/server.crt\n"
        "client-certificate: pki/users/admin/client.crt\n"
        "client-key: pki/users/admin/client.key\n",
        encoding="utf-8",
    )
    return state, admin_conf


def _request(exchange):
    exchange.mkdir(mode=0o700, exist_ok=True)
    (exchange / bootstrap_exchange.REQUEST).write_text("requested\n", encoding="utf-8")


def test_no_request_is_a_noop(tmp_path):
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    assert bootstrap_exchange.publish_requested_bundle(exchange, tmp_path / "missing.conf") is False
    assert list(exchange.iterdir()) == []


def test_publishes_bundle_and_removes_request(tmp_path):
    state, admin_conf = _write_source(tmp_path)
    exchange = tmp_path / "exchange"
    _request(exchange)

    assert bootstrap_exchange.publish_requested_bundle(exchange, admin_conf) is True

    assert not (exchange / bootstrap_exchange.REQUEST).exists()
    ready = json.loads((exchange / bootstrap_exchange.READY).read_text(encoding="utf-8"))
    assert ready["kind"] == "BootstrapBundle"
    assert set(ready["files"]) == {
        "admin.conf", "pki/server.crt", "pki/client.crt", "pki/client.key",
    }
    for name, digest in ready["sha256"].items():
        assert hashlib.sha256((exchange / name).read_bytes()).hexdigest() == digest
        assert (exchange / name).stat().st_mode & 0o777 == 0o600
    assert (exchange / "pki").stat().st_mode & 0o777 == 0o700

    copied = yaml.safe_load((exchange / "admin.conf").read_text(encoding="utf-8"))
    assert copied["server"] == "https://127.0.0.1/api/cp"
    for key in ("certificate-authority", "client-certificate", "client-key"):
        assert copied[key].startswith("pki/") and ".." not in copied[key]
    # 服务端权威文件保持不变
    assert admin_conf.read_text(encoding="utf-8").startswith("server:")


def test_aligns_owner_of_exchange_pki_directory(tmp_path, monkeypatch):
    _, admin_conf = _write_source(tmp_path)
    exchange = tmp_path / "exchange"
    _request(exchange)
    aligned = []
    original = bootstrap_exchange._chown_like

    def record(path, ref):
        aligned.append(path)
        original(path, ref)

    monkeypatch.setattr(bootstrap_exchange, "_chown_like", record)

    assert bootstrap_exchange.publish_requested_bundle(exchange, admin_conf) is True
    # 控制面以 root 运行时 pki/ 不降属主，部署用户无法进入目录读取 ready 列出的证书
    assert exchange / bootstrap_exchange.PKI_DIR in aligned


def test_second_publish_is_idempotent(tmp_path):
    _, admin_conf = _write_source(tmp_path)
    exchange = tmp_path / "exchange"
    _request(exchange)
    assert bootstrap_exchange.publish_requested_bundle(exchange, admin_conf) is True
    first = (exchange / bootstrap_exchange.READY).read_text(encoding="utf-8")
    assert bootstrap_exchange.publish_requested_bundle(exchange, admin_conf) is False
    assert (exchange / bootstrap_exchange.READY).read_text(encoding="utf-8") == first


def test_rejects_path_escape(tmp_path):
    state, admin_conf = _write_source(tmp_path)
    (tmp_path / "outside.crt").write_text("outside", encoding="utf-8")
    admin_conf.write_text(
        "server: https://127.0.0.1/api/cp\n"
        "certificate-authority: ../outside.crt\n"
        "client-certificate: pki/users/admin/client.crt\n"
        "client-key: pki/users/admin/client.key\n",
        encoding="utf-8",
    )
    exchange = tmp_path / "exchange"
    _request(exchange)
    with pytest.raises(bootstrap_exchange.BootstrapExchangeError, match="escapes"):
        bootstrap_exchange.publish_requested_bundle(exchange, admin_conf)
    assert not (exchange / bootstrap_exchange.READY).exists()
    assert (exchange / bootstrap_exchange.REQUEST).exists()


def test_rejects_symlinked_certificate(tmp_path):
    state, admin_conf = _write_source(tmp_path)
    target = state / "certs" / "server.crt"
    link = state / "certs" / "link.crt"
    link.symlink_to(target)
    admin_conf.write_text(
        "server: https://127.0.0.1/api/cp\n"
        "certificate-authority: certs/link.crt\n"
        "client-certificate: pki/users/admin/client.crt\n"
        "client-key: pki/users/admin/client.key\n",
        encoding="utf-8",
    )
    exchange = tmp_path / "exchange"
    _request(exchange)
    with pytest.raises(bootstrap_exchange.BootstrapExchangeError, match="symlink"):
        bootstrap_exchange.publish_requested_bundle(exchange, admin_conf)


def test_incomplete_admin_conf_fails_without_ready(tmp_path):
    _, admin_conf = _write_source(tmp_path)
    admin_conf.write_text("server: https://127.0.0.1/api/cp\n", encoding="utf-8")
    exchange = tmp_path / "exchange"
    _request(exchange)
    with pytest.raises(bootstrap_exchange.BootstrapExchangeError, match="incomplete"):
        bootstrap_exchange.publish_requested_bundle(exchange, admin_conf)
    assert not (exchange / bootstrap_exchange.READY).exists()


def test_admin_conf_server_uses_https_port(tmp_path, monkeypatch):
    pki_dir = tmp_path / "pki"
    ca_cert, ca_key = pki.ensure_ca(pki_dir, "users")
    monkeypatch.setenv("HEXCHORA_HTTPS_PORT", "8443")
    conf = tmp_path / "admin.conf"
    pki.ensure_admin_credentials(pki_dir, ca_cert, ca_key, conf)
    assert "server: https://127.0.0.1:8443/api/cp" in conf.read_text(encoding="utf-8")

    monkeypatch.setenv("HEXCHORA_HTTPS_PORT", "443")
    conf2 = tmp_path / "admin-443.conf"
    pki.ensure_admin_credentials(pki_dir, ca_cert, ca_key, conf2)
    assert "server: https://127.0.0.1/api/cp" in conf2.read_text(encoding="utf-8")


def test_admin_conf_server_ipv6_only_uses_boot_server_ip(tmp_path, monkeypatch):
    from control_plane.app.core import config as cp_config
    from control_plane.app.core.config_schema import NetworkingSpec

    networking = NetworkingSpec.model_validate({
        "interface": "enp3s0",
        "ipv6": {
            "subnet": "fd00:80::/64",
            "dhcpRange": "fd00:80::50,fd00:80::100",
            "dns": "fd00:80::53",
            "bootServerIp": "fd00:80::2",
        },
    })
    monkeypatch.setattr(cp_config.CONFIG.spec, "networking", networking)
    monkeypatch.setenv("HEXCHORA_HTTPS_PORT", "443")
    pki_dir = tmp_path / "pki"
    ca_cert, ca_key = pki.ensure_ca(pki_dir, "users")
    conf = tmp_path / "admin.conf"
    pki.ensure_admin_credentials(pki_dir, ca_cert, ca_key, conf)
    text = conf.read_text(encoding="utf-8")
    assert "server: https://[fd00:80::2]/api/cp" in text
    assert "127.0.0.1" not in text

    monkeypatch.setenv("HEXCHORA_HTTPS_PORT", "8443")
    conf2 = tmp_path / "admin-8443.conf"
    pki.ensure_admin_credentials(pki_dir, ca_cert, ca_key, conf2)
    text2 = conf2.read_text(encoding="utf-8")
    assert "server: https://[fd00:80::2]:8443/api/cp" in text2
    assert "127.0.0.1" not in text2


def test_admin_conf_default_server_refreshes_on_family_change(tmp_path, monkeypatch):
    from control_plane.app.core import config as cp_config
    from control_plane.app.core.config_schema import NetworkingSpec, ServerCertSpec

    def networking(families):
        raw = {"interface": "enp3s0", "ipv6": {
            "subnet": "fd00:80::/64",
            "dhcpRange": "fd00:80::50,fd00:80::100",
            "dns": "fd00:80::53",
            "bootServerIp": "fd00:80::2",
        }} if "ipv6" in families else {"interface": "enp3s0"}
        if "ipv4" in families:
            raw["ipv4"] = {
                "subnet": "192.168.80.0/24",
                "dhcpRange": "192.168.80.50,192.168.80.100",
                "gateway": "192.168.80.2",
                "dns": "192.168.80.53",
            }
        return NetworkingSpec.model_validate(raw)

    monkeypatch.setenv("HEXCHORA_HTTPS_PORT", "443")
    monkeypatch.setattr(cp_config.CONFIG.spec, "server_cert", ServerCertSpec(san=""))
    pki_dir = tmp_path / "pki"
    ca_cert, ca_key = pki.ensure_ca(pki_dir, "users")
    conf = tmp_path / "admin.conf"

    monkeypatch.setattr(cp_config.CONFIG.spec, "networking", networking({"ipv6"}))
    pki.ensure_admin_credentials(pki_dir, ca_cert, ca_key, conf)
    assert "server: https://[fd00:80::2]/api/cp" in conf.read_text(encoding="utf-8")

    monkeypatch.setattr(cp_config.CONFIG.spec, "networking", networking({"ipv4"}))
    pki.ensure_admin_credentials(pki_dir, ca_cert, ca_key, conf)
    text = conf.read_text(encoding="utf-8")
    assert "server: https://127.0.0.1/api/cp" in text
    assert "fd00:80::2" not in text

    monkeypatch.setattr(cp_config.CONFIG.spec, "networking", networking({"ipv6"}))
    pki.ensure_admin_credentials(pki_dir, ca_cert, ca_key, conf)
    assert "server: https://[fd00:80::2]/api/cp" in conf.read_text(encoding="utf-8")

    # 手改外部入口不被地址族切换覆盖
    conf.write_text(conf.read_text(encoding="utf-8").replace(
        "https://[fd00:80::2]/api/cp", "https://cp.example.com/api/cp"), encoding="utf-8")
    monkeypatch.setattr(cp_config.CONFIG.spec, "networking", networking({"ipv4"}))
    pki.ensure_admin_credentials(pki_dir, ca_cert, ca_key, conf)
    assert "server: https://cp.example.com/api/cp" in conf.read_text(encoding="utf-8")

    # 受 SAN 覆盖的手改 IPv6 入口也不被覆盖
    monkeypatch.setattr(cp_config.CONFIG.spec, "server_cert",
                        ServerCertSpec(san="IP:fd00:80::99"))
    monkeypatch.setattr(cp_config.CONFIG.spec, "networking", networking({"ipv6"}))
    conf.write_text(conf.read_text(encoding="utf-8").replace(
        "https://cp.example.com/api/cp", "https://[fd00:80::99]/api/cp"), encoding="utf-8")
    pki.ensure_admin_credentials(pki_dir, ca_cert, ca_key, conf)
    assert "server: https://[fd00:80::99]/api/cp" in conf.read_text(encoding="utf-8")

    # IPv4-only 声明下，受 SAN 覆盖的手改 IPv6 入口同样保留
    monkeypatch.setattr(cp_config.CONFIG.spec, "networking", networking({"ipv4"}))
    pki.ensure_admin_credentials(pki_dir, ca_cert, ca_key, conf)
    assert "server: https://[fd00:80::99]/api/cp" in conf.read_text(encoding="utf-8")

    # 未进入 SAN 的外部全局 IPv6 入口也不应被默认值刷新覆盖
    monkeypatch.setattr(cp_config.CONFIG.spec, "server_cert", ServerCertSpec(san=""))
    monkeypatch.setattr(cp_config.CONFIG.spec, "networking", networking({"ipv6"}))
    conf.write_text(conf.read_text(encoding="utf-8").replace(
        "https://[fd00:80::99]/api/cp", "https://[2606:4700::1111]/api/cp"), encoding="utf-8")
    monkeypatch.setattr(cp_config.CONFIG.spec, "networking", networking({"ipv4"}))
    pki.ensure_admin_credentials(pki_dir, ca_cert, ca_key, conf)
    assert "server: https://[2606:4700::1111]/api/cp" in conf.read_text(encoding="utf-8")
