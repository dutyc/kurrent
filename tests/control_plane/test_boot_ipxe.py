"""IPv6 首跳引导脚本端点 GET /boot/ipxe：取值来源、括号形式、404 与无秘密。"""

from types import SimpleNamespace

import pytest

from control_plane.app.auth import audit
from control_plane.app.core import config as cfg
from control_plane.app.core import ratelimit

SCRIPT = """\
#!ipxe
set controller_ip fd00:80::2
set https-port 443
set https-url https://[fd00:80::2]:443/
chain --autofree ${https-url}tftp/boot.ipxe.cfg ||
isset ${menu-url} && chain --replace --autofree ${menu-url} ||
"""


def _configure(monkeypatch, boot_server_ip, *, port: int | None = None):
    ipv6 = None if boot_server_ip is None else SimpleNamespace(
        boot_server_ip=boot_server_ip)
    monkeypatch.setattr(
        cfg.CONFIG.spec, "networking", SimpleNamespace(ipv6=ipv6))
    if port is None:
        monkeypatch.delenv("HEXCHORA_HTTPS_PORT", raising=False)
    else:
        monkeypatch.setenv("HEXCHORA_HTTPS_PORT", str(port))


def test_boot_ipxe_renders_script_from_config_and_default_port(client, monkeypatch):
    _configure(monkeypatch, "fd00:80::2")
    res = client.get("/boot/ipxe")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/plain")
    assert res.text == SCRIPT


def test_boot_ipxe_uses_configured_https_port_and_brackets(client, monkeypatch):
    _configure(monkeypatch, "fd00:80::2", port=8443)
    res = client.get("/boot/ipxe")
    assert res.status_code == 200
    assert "set controller_ip fd00:80::2\n" in res.text
    assert "set https-port 8443\n" in res.text
    assert "set https-url https://[fd00:80::2]:8443/\n" in res.text
    # 只接受配置与端口，不接受请求参数覆盖
    assert "evil" not in client.get(
        "/boot/ipxe", params={"ip": "evil", "port": "1"}).text


def test_boot_ipxe_returns_404_without_ipv6_config(client, monkeypatch):
    _configure(monkeypatch, None)
    res = client.get("/boot/ipxe")
    assert res.status_code == 404
    assert res.json()["detail"] == "ipv6 boot is not configured"


@pytest.mark.parametrize("bad_ip", [
    "192.168.80.2",
    "fd00:80::2\nset injected 1",
    "fd00:80::2%eth0",
    "::ffff:192.168.80.2",
    "",
])
def test_boot_ipxe_rejects_invalid_literal_without_injection(
        client, monkeypatch, bad_ip):
    _configure(monkeypatch, bad_ip)
    res = client.get("/boot/ipxe")
    assert res.status_code == 404
    assert res.json()["detail"] == "ipv6 boot is not configured"
    assert "injected" not in res.text


def test_boot_ipxe_script_contains_no_secrets(client, monkeypatch):
    _configure(monkeypatch, "fd00:80::2")
    res = client.get("/boot/ipxe")
    assert res.status_code == 200
    for token in ("secret", "psk", "password", "token", "BEGIN ",
                  "DHHC-1:", "Authorization", "nonce"):
        assert token not in res.text


def test_boot_ipxe_is_rate_limited_per_source(client, monkeypatch):
    _configure(monkeypatch, "fd00:80::2")
    monkeypatch.setenv("HEXCHORA_CP_RATE_LIMIT_BOOT_IPXE", "1")
    ratelimit.reset()
    src = {"X-Real-IP": "10.0.0.21"}
    assert client.get("/boot/ipxe", headers=src).status_code == 200
    res = client.get("/boot/ipxe", headers=src)
    assert res.status_code == 429
    assert int(res.headers["Retry-After"]) >= 1


def test_boot_ipxe_has_default_rate_limit(monkeypatch):
    monkeypatch.delenv("HEXCHORA_CP_RATE_LIMIT_BOOT_IPXE", raising=False)
    assert ratelimit.limit_for("boot_ipxe") == 240


def test_boot_ipxe_stays_out_of_audit_and_survives_audit_failure(
        client, monkeypatch):
    _configure(monkeypatch, "fd00:80::2")

    def _broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(audit, "emit", _broken)
    assert client.get("/boot/ipxe").status_code == 200
