"""spec.networking.ipv6.bootServerIp：必填与约束、生效 SAN 派生（443/4443/HTTP 重定向）。"""

import ipaddress

import pytest
import yaml
from cryptography import x509
from pydantic import ValidationError

from control_plane.app.auth import cert_bootstrap
from control_plane.app.core import config
from control_plane.app.core.config_schema import (
    ControlPlaneConfiguration, Ipv6NetworkingSpec, effective_cert_san, effective_config,
    load_config_file, parse_san_entries,
)
from control_plane.app.pki import boot as boot_pki
from control_plane.app.pki import profile as crypto_profile


def _ipv6(**overrides) -> dict:
    block = {
        "subnet": "fd00:80::/64",
        "dhcpRange": "fd00:80::100,fd00:80::200",
        "dns": "fd00:80::53",
        "bootServerIp": "fd00:80::2",
    }
    block.update(overrides)
    return block


def _config_doc(*, san: str = "", ipv6: dict | None = None) -> dict:
    networking = {
        "interface": "enp3s0",
        "ipv4": {
            "subnet": "192.168.80.0/24",
            "dhcpRange": "192.168.80.50,192.168.80.100",
            "gateway": "192.168.80.2",
            "dns": "223.5.5.5",
        },
    }
    if ipv6 is not None:
        networking["ipv6"] = ipv6
    return {
        "apiVersion": "hexchora.io/v1",
        "kind": "ControlPlaneConfiguration",
        "metadata": {"name": "test-cp"},
        "spec": {
            "networking": networking,
            "serverCert": {"san": san},
        },
    }


def test_boot_server_ip_is_required():
    block = _ipv6()
    block.pop("bootServerIp")
    with pytest.raises(ValidationError) as exc:
        ControlPlaneConfiguration.model_validate(_config_doc(ipv6=block))
    assert "bootServerIp" in str(exc.value)


def test_boot_server_ip_accepts_in_subnet_literal():
    cfg = ControlPlaneConfiguration.model_validate(_config_doc(ipv6=_ipv6()))
    assert cfg.spec.networking.ipv6.boot_server_ip == "fd00:80::2"
    assert (effective_config(cfg)["spec"]["networking"]["ipv6"]["bootServerIp"]
            == "fd00:80::2")


@pytest.mark.parametrize("value,needle", [
    ("fd00:80::2/64", "not a CIDR"),
    ("fd00:80::2%eth0", "zone id"),
    ("::ffff:192.168.80.2", "IPv4-mapped"),
    ("fe80::2", "link-local"),
    ("::", "unspecified"),
    ("ff02::1", "multicast"),
    ("::1", "loopback"),
    ("192.168.80.2", "IPv6"),
    ("not-an-ip", "is not an IPv6 address"),
    ("fd00:81::2", "outside subnet"),
    ("fd00:80::", "network address"),
])
def test_boot_server_ip_rejects_invalid_values(value, needle):
    with pytest.raises(ValidationError) as exc:
        ControlPlaneConfiguration.model_validate(_config_doc(ipv6=_ipv6(bootServerIp=value)))
    message = str(exc.value)
    assert "bootServerIp" in message
    assert needle in message


def test_effective_cert_san_appends_boot_server_ip():
    cfg = ControlPlaneConfiguration.model_validate(
        _config_doc(san="IP:192.168.80.1,DNS:cp.example", ipv6=_ipv6()))
    assert effective_cert_san(cfg) == "IP:192.168.80.1,DNS:cp.example,IP:fd00:80::2"
    assert cfg.spec.server_cert.san == "IP:192.168.80.1,DNS:cp.example"


def test_effective_cert_san_keeps_existing_boot_server_ip_without_duplicate():
    declared = "IP:fd00:80:0:0:0:0:0:2,DNS:cp.example"
    cfg = ControlPlaneConfiguration.model_validate(_config_doc(san=declared, ipv6=_ipv6()))
    assert effective_cert_san(cfg) == declared
    entries = [value for kind, value in parse_san_entries(effective_cert_san(cfg))
               if kind == "IP"]
    assert entries.count("fd00:80::2") == 1


def test_effective_cert_san_without_ipv6_is_declared_value():
    cfg = ControlPlaneConfiguration.model_validate(_config_doc(san="IP:10.0.0.1,DNS:cp"))
    assert effective_cert_san(cfg) == "IP:10.0.0.1,DNS:cp"


def test_effective_cert_san_does_not_mutate_declaration_file(tmp_path):
    path = tmp_path / "hexchora.yaml"
    original = yaml.safe_dump(
        _config_doc(san="IP:192.168.80.1,DNS:cp.example", ipv6=_ipv6()),
        sort_keys=False)
    path.write_text(original, encoding="utf-8")
    cfg = load_config_file(path)
    assert effective_cert_san(cfg).endswith(",IP:fd00:80::2")
    assert path.read_text(encoding="utf-8") == original
    assert cfg.spec.server_cert.san == "IP:192.168.80.1,DNS:cp.example"
    assert (effective_config(cfg)["spec"]["serverCert"]["san"]
            == "IP:192.168.80.1,DNS:cp.example")


def _san_values(cert_path) -> tuple[list, list]:
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return (list(san.get_values_for_type(x509.IPAddress)),
            list(san.get_values_for_type(x509.DNSName)))


def test_443_and_4443_certs_and_redirect_include_boot_server_ip(tmp_path, monkeypatch):
    declared_san = "IP:192.168.80.1,DNS:cp.example"
    monkeypatch.setattr(config.CONFIG.spec.server_cert, "san", declared_san)
    monkeypatch.setattr(config.CONFIG.spec.networking, "ipv6",
                        Ipv6NetworkingSpec.model_validate(_ipv6()))
    effective_san = config.settings.cert_san
    assert effective_san == f"{declared_san},IP:fd00:80::2"

    # 443 TOFU 管理证书
    cert_dir = tmp_path / "certs"
    cert_bootstrap.ensure_server_cert(cert_dir, effective_san, 3650, False)
    ips, dns = _san_values(cert_dir / cert_bootstrap.CERT_FILENAME)
    assert ipaddress.ip_address("fd00:80::2") in ips
    assert ipaddress.ip_address("192.168.80.1") in ips
    assert dns == ["cp.example"]
    assert [str(ip) for ip in ips].count("fd00:80::2") == 1

    # 4443 Secure Boot 引导叶证书
    pki_dir, boot_dir = tmp_path / "pki", tmp_path / "boot-certs"
    boot_pki.ensure_boot_pki(pki_dir, boot_dir, effective_san)
    boot_ips, boot_dns = _san_values(boot_dir / boot_pki.SERVER_CERT_FILENAME)
    assert ipaddress.ip_address("fd00:80::2") in boot_ips
    assert ipaddress.ip_address("192.168.80.1") in boot_ips
    assert boot_dns == ["cp.example"]
    assert [str(ip) for ip in boot_ips].count("fd00:80::2") == 1

    # HTTP→HTTPS 重定向允许列表
    redirect = crypto_profile.render_http_redirect_snippet(effective_san, 443)
    assert 'if ($host = "192.168.80.1")' in redirect
    assert 'if ($host = "cp.example")' in redirect
    assert (r'if ($host ~* "^\[?fd00:80::2\]?$") '
            "{ return 301 https://[fd00:80::2]$request_uri; }") in redirect


def test_cert_sans_do_not_duplicate_when_boot_ip_already_declared(tmp_path, monkeypatch):
    declared_san = "IP:127.0.0.1,IP:fd00:80::2,DNS:localhost"
    monkeypatch.setattr(config.CONFIG.spec.server_cert, "san", declared_san)
    monkeypatch.setattr(config.CONFIG.spec.networking, "ipv6",
                        Ipv6NetworkingSpec.model_validate(_ipv6()))
    effective_san = config.settings.cert_san
    assert effective_san == declared_san
    assert [value for kind, value in parse_san_entries(effective_san)
            if kind == "IP"].count("fd00:80::2") == 1

    cert_dir = tmp_path / "certs"
    cert_bootstrap.ensure_server_cert(cert_dir, effective_san, 3650, False)
    ips, _ = _san_values(cert_dir / cert_bootstrap.CERT_FILENAME)
    assert [str(ip) for ip in ips].count("fd00:80::2") == 1

    pki_dir, boot_dir = tmp_path / "pki", tmp_path / "boot-certs"
    boot_pki.ensure_boot_pki(pki_dir, boot_dir, effective_san)
    boot_ips, _ = _san_values(boot_dir / boot_pki.SERVER_CERT_FILENAME)
    assert [str(ip) for ip in boot_ips].count("fd00:80::2") == 1


def test_boot_leaf_reissues_when_effective_san_adds_boot_server_ip(tmp_path, monkeypatch):
    declared_san = "IP:192.168.80.1,DNS:cp.example"
    pki_dir, boot_dir = tmp_path / "pki", tmp_path / "boot-certs"
    first = boot_pki.ensure_boot_pki(pki_dir, boot_dir, declared_san)

    monkeypatch.setattr(config.CONFIG.spec.server_cert, "san", declared_san)
    monkeypatch.setattr(config.CONFIG.spec.networking, "ipv6",
                        Ipv6NetworkingSpec.model_validate(_ipv6()))
    effective_san = config.settings.cert_san
    assert effective_san == f"{declared_san},IP:fd00:80::2"

    second = boot_pki.ensure_boot_pki(pki_dir, boot_dir, effective_san)
    assert second["cert_reissued"] is True
    assert second["ca_sha256"] == first["ca_sha256"]
    boot_ips, boot_dns = _san_values(boot_dir / boot_pki.SERVER_CERT_FILENAME)
    assert ipaddress.ip_address("fd00:80::2") in boot_ips
    assert ipaddress.ip_address("192.168.80.1") in boot_ips
    assert boot_dns == ["cp.example"]


def _networking_doc(*, ipv4: bool = False, ipv6: bool = False) -> dict:
    networking = {"interface": "enp3s0"}
    if ipv4:
        networking["ipv4"] = {
            "subnet": "192.168.80.0/24",
            "dhcpRange": "192.168.80.50,192.168.80.100",
            "gateway": "192.168.80.2",
            "dns": "223.5.5.5",
        }
    if ipv6:
        networking["ipv6"] = _ipv6()
    from control_plane.app.core.config_schema import NetworkingSpec

    return NetworkingSpec.model_validate(networking)


def test_render_listen_snippet_only_declared_families():
    v4_only = crypto_profile.render_listen_snippet(80, False, ipv4=True, ipv6=False)
    assert "listen 80;" in v4_only
    assert "[::]" not in v4_only
    v6_only = crypto_profile.render_listen_snippet(443, True, ipv4=False, ipv6=True)
    assert v6_only.splitlines()[-1] == "listen [::]:443 ssl ipv6only=on;"
    assert "listen 443 ssl;" not in v6_only
    both = crypto_profile.render_listen_snippet(4443, True, ipv4=True, ipv6=True)
    assert "listen 4443 ssl;" in both
    assert "listen [::]:4443 ssl ipv6only=on;" in both
    with pytest.raises(ValueError, match="at least one address family"):
        crypto_profile.render_listen_snippet(443, True, ipv4=False, ipv6=False)
    with pytest.raises(ValueError, match="port"):
        crypto_profile.render_listen_snippet(70000, True, ipv4=True, ipv6=False)


def test_write_listen_snippets_ipv6_only_has_no_ipv4_listen(tmp_path, monkeypatch):
    monkeypatch.setattr(config.CONFIG.spec, "networking", _networking_doc(ipv6=True))
    monkeypatch.setenv("HEXCHORA_HTTPS_PORT", "8443")
    monkeypatch.setenv("HEXCHORA_BOOT_HTTPS_PORT", "9443")
    written = crypto_profile.write_listen_snippets(tmp_path)
    assert set(written) == {"http", "https", "boot"}
    assert written["http"].name == "listen-http.conf"
    assert written["https"].name == "listen-https.conf"
    assert written["boot"].name == "listen-boot.conf"
    http = written["http"].read_text(encoding="utf-8")
    https = written["https"].read_text(encoding="utf-8")
    boot = written["boot"].read_text(encoding="utf-8")
    assert "listen [::]:80 ipv6only=on;" in http
    assert "listen [::]:8443 ssl ipv6only=on;" in https
    assert "listen [::]:9443 ssl ipv6only=on;" in boot
    for text in (http, https, boot):
        assert "listen 80;" not in text
        assert "listen 8443 ssl;" not in text
        assert "listen 9443 ssl;" not in text


def test_write_listen_snippets_ipv4_only_has_no_ipv6_listen(tmp_path, monkeypatch):
    monkeypatch.setattr(config.CONFIG.spec, "networking", _networking_doc(ipv4=True))
    monkeypatch.setenv("HEXCHORA_HTTPS_PORT", "443")
    monkeypatch.setenv("HEXCHORA_BOOT_HTTPS_PORT", "4443")
    written = crypto_profile.write_listen_snippets(tmp_path)
    assert "listen 80;" in written["http"].read_text(encoding="utf-8")
    assert "listen 443 ssl;" in written["https"].read_text(encoding="utf-8")
    assert "listen 4443 ssl;" in written["boot"].read_text(encoding="utf-8")
    for path in written.values():
        assert "[::]" not in path.read_text(encoding="utf-8")


def test_write_listen_snippets_dual_stack_writes_both(tmp_path, monkeypatch):
    monkeypatch.setattr(config.CONFIG.spec, "networking", _networking_doc(ipv4=True, ipv6=True))
    monkeypatch.setenv("HEXCHORA_HTTPS_PORT", "443")
    monkeypatch.setenv("HEXCHORA_BOOT_HTTPS_PORT", "4443")
    written = crypto_profile.write_listen_snippets(tmp_path)
    https = written["https"].read_text(encoding="utf-8")
    assert "listen 443 ssl;" in https
    assert "listen [::]:443 ssl ipv6only=on;" in https


def test_ipv6_only_http_redirect_uses_effective_san_without_loopback():
    cfg = ControlPlaneConfiguration.model_validate({
        "apiVersion": "hexchora.io/v1",
        "kind": "ControlPlaneConfiguration",
        "metadata": {"name": "test-cp"},
        "spec": {
            "networking": {"interface": "enp3s0", "ipv6": _ipv6()},
            "serverCert": {"san": ""},
        },
    })
    effective = effective_cert_san(cfg)
    assert effective == "IP:fd00:80::2"
    redirect = crypto_profile.render_http_redirect_snippet(effective, 443)
    assert "127.0.0.1" not in redirect
    assert "https://[fd00:80::2]$request_uri" in redirect


def test_boot_probe_base_uses_declared_address(monkeypatch):
    monkeypatch.setenv("HEXCHORA_HTTPS_PORT", "8443")
    monkeypatch.setattr(config.CONFIG.spec, "networking", _networking_doc(ipv4=True))
    assert config.settings.boot_probe_base == "https://127.0.0.1:8443"
    monkeypatch.setattr(config.CONFIG.spec, "networking", _networking_doc(ipv6=True))
    assert config.settings.boot_probe_base == "https://[fd00:80::2]:8443"
    assert "hexchora-nginx" not in config.settings.boot_probe_base


def test_parse_http_url_rejects_empty_port():
    from control_plane.app.core.netaddr import parse_http_url

    for raw in ("https://[fd00:80::2]:", "https://example.com:", "https://example.com:/x",
                "https://192.168.1.1:"):
        with pytest.raises(ValueError, match="port"):
            parse_http_url(raw)
    assert parse_http_url("https://[fd00:80::2]:443").port == 443
