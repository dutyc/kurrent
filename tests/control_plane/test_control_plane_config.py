"""控制面声明式配置（hexchora.yaml）校验与 dnsmasq.conf 派生生成测试（pydantic v2）。

覆盖：未知字段拒绝（extra="forbid"）、必填缺失报错、默认值注入、networking 五键声明、
dnsmasq.conf 渲染（subnet CIDR → netmask 推导）与幂等写。
"""

import pytest
from pydantic import ValidationError

from control_plane.app.core.config import ControlPlaneConfiguration, load_config
from control_plane.app.core.config_schema import (
    Ipv4NetworkingSpec, Ipv6NetworkingSpec, NetworkingSpec, config_hash,
    effective_cert_san, effective_config,
)
from control_plane.app.boot.conf import ensure_dnsmasq_conf, render_dnsmasq_conf

MINIMAL = """apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: test-cp
spec:
  networking:
    interface: enp3s0
    ipv4:
      subnet: 192.168.80.0/24
      dhcpRange: 192.168.80.50,192.168.80.100
      gateway: 192.168.80.2
      dns: 223.5.5.5
"""


IPV6_BLOCK = """    ipv6:
      subnet: fd00:80::/64
      dhcpRange: fd00:80::100,fd00:80::200
      dns: fd00:80::1
      bootServerIp: fd00:80::2
"""


def _ipv4() -> Ipv4NetworkingSpec:
    return Ipv4NetworkingSpec.model_validate({
        "subnet": "192.168.80.0/24",
        "dhcpRange": "192.168.80.50,192.168.80.100",
        "gateway": "192.168.80.2",
        "dns": "223.5.5.5",
    })


def _ipv6() -> Ipv6NetworkingSpec:
    return Ipv6NetworkingSpec.model_validate({
        "subnet": "fd00:80::/64",
        "dhcpRange": "fd00:80::100,fd00:80::200",
        "dns": "fd00:80::1",
        "bootServerIp": "fd00:80::2",
    })


def _load(tmp_path, body: str) -> ControlPlaneConfiguration:
    f = tmp_path / "hexchora.yaml"
    f.write_text(body, encoding="utf-8")
    return load_config(f)


def test_minimal_accepts_and_injects_defaults(tmp_path):
    cfg = _load(tmp_path, MINIMAL)
    assert cfg.kind == "ControlPlaneConfiguration"
    assert cfg.metadata.name == "test-cp"
    assert cfg.spec.networking.interface == "enp3s0"
    ipv4 = cfg.spec.networking.ipv4
    assert ipv4 is not None and cfg.spec.networking.ipv6 is None
    assert ipv4.subnet == "192.168.80.0/24"
    assert ipv4.dhcp_range == "192.168.80.50,192.168.80.100"
    assert ipv4.gateway == "192.168.80.2"
    assert ipv4.dns == "223.5.5.5"
    # 默认值注入（PKI 策略 / 服务器证书 / 引导行为 / 数据面参数）
    assert cfg.spec.pki.bootstrap_token_ttl_minutes == 60
    assert cfg.spec.pki.component_cert_days == 90
    assert cfg.spec.pki.renew_threshold == 0.2
    assert cfg.spec.server_cert.san == ""
    assert effective_cert_san(cfg) == "IP:127.0.0.1,DNS:localhost"
    assert cfg.spec.server_cert.days == 3650
    assert cfg.spec.boot.default_arch == "x86_64"
    assert cfg.spec.boot.menu_timeout_ms == 5000
    assert cfg.spec.boot.auto_boot_timeout_ms == 1
    assert cfg.spec.agent_timeout_sec == 10
    # 新增策略块默认值
    assert cfg.spec.pki.bootstrap_token_max_ttl_minutes == 1440
    assert cfg.spec.pki.bootstrap_token_max_uses == 100
    assert cfg.spec.pki.crl_refresh_hours == 12
    assert cfg.spec.server_cert.rotate_on_change is False
    assert cfg.spec.auth.session_ttl_hours == 12
    assert cfg.spec.auth.admin_cert_days == 365
    assert cfg.spec.auth.user_cert_days_max == 3650
    assert cfg.spec.auth.token_ttl_hours == 24
    assert cfg.spec.auth.token_max_ttl_hours == 720
    assert cfg.spec.registration.window_max_ttl_minutes == 60
    assert cfg.spec.registration.window_max_devices == 1000
    assert cfg.spec.credentials.rotation_hours == 24
    assert cfg.spec.credentials.reconcile_interval_seconds == 60


def test_unknown_field_rejected(tmp_path):
    with pytest.raises(RuntimeError, match="invalid control plane configuration"):
        _load(tmp_path, MINIMAL + "  unknownField: 1\n")


def test_missing_networking_rejected(tmp_path):
    body = """apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: test-cp
spec:
  pki:
    bootstrapTokenTtlMinutes: 60
"""
    with pytest.raises(RuntimeError, match="invalid control plane configuration"):
        _load(tmp_path, body)


def test_networking_partial_rejected(tmp_path):
    body = MINIMAL.replace("      dns: 223.5.5.5\n", "")
    with pytest.raises(RuntimeError, match="invalid control plane configuration"):
        _load(tmp_path, body)


def test_wrong_kind_rejected(tmp_path):
    body = MINIMAL.replace("kind: ControlPlaneConfiguration", "kind: NodeConfiguration")
    with pytest.raises(RuntimeError, match="invalid control plane configuration"):
        _load(tmp_path, body)


def test_unknown_field_inside_subblock_rejected(tmp_path):
    body = MINIMAL + "  boot:\n    unknownKey: 1\n"
    with pytest.raises(RuntimeError, match="invalid control plane configuration"):
        _load(tmp_path, body)


def test_renew_threshold_bounds(tmp_path):
    body = MINIMAL + "  pki:\n    renewThreshold: 1.5\n"
    with pytest.raises(RuntimeError, match="invalid control plane configuration"):
        _load(tmp_path, body)


def test_render_dnsmasq_conf():
    rendered = render_dnsmasq_conf("enp3s0", ipv4=_ipv4())
    assert rendered == """\
# Generated from control_plane/hexchora.yaml spec.networking when the control plane starts; do not edit.
# Authoritative source: spec.networking.{interface,ipv4}

# Listen on the declared interface (effective with host networking; from spec.networking.interface)
interface=enp3s0
bind-interfaces

# DHCP pool (from spec.networking.ipv4: netmask derived from subnet, pool bounds from dhcpRange, lease fixed at 12h)
dhcp-range=192.168.80.50,192.168.80.100,255.255.255.0,12h
dhcp-option=3,192.168.80.2
dhcp-option=6,223.5.5.5
dhcp-range=::,static

# Enable TFTP
enable-tftp
tftp-root=/var/tftp

# Architecture detection (PXE Client Architecture Option 93): UEFI x64 only
dhcp-match=set:efi64,option:client-arch,7       # UEFI x64 (EFI BC)
dhcp-match=set:efi64,option:client-arch,9       # UEFI x64 (EFI x86_64)

# Boot file dispatch (one request may match several lines; dnsmasq uses the last match, so keep specific ones later)
dhcp-boot=tag:efi64,snponly.efi                    # UEFI -> snponly.efi
dhcp-boot=tag:full,ipxe.efi                        # all-driver devices (dhcp-host set:full) -> ipxe.efi

# Detect the UEFI iPXE second request and serve the next-stage boot file boot.ipxe
dhcp-userclass=set:ipxe,iPXE
dhcp-boot=tag:ipxe,boot.ipxe

# Static hostname assignment (used for dynamic iSCSI IQN generation)
# Extra host file to read
dhcp-hostsfile=/etc/dnsmasq.d/dhcp-hosts.conf
dhcp-leasefile=/var/lib/misc/dnsmasq.leases

# Logging (debugging)
log-dhcp
log-queries
"""
    # subnet CIDR → netmask 推导
    assert "dhcp-range=192.168.80.50,192.168.80.100,255.255.255.0,12h" in rendered
    assert "dhcp-option=3,192.168.80.2" in rendered
    assert "dhcp-option=6,223.5.5.5" in rendered
    assert "enable-tftp" in rendered
    assert "dhcp-boot=tag:ipxe,boot.ipxe" in rendered
    # 同一次请求可同时命中 efi64 与 full；dnsmasq 取最后一条匹配，
    # 所以 full 必须排在 efi64 之后，iPXE 二次请求的 ipxe 规则排最后。
    assert (rendered.index("dhcp-boot=tag:efi64")
            < rendered.index("dhcp-boot=tag:full")
            < rendered.index("dhcp-boot=tag:ipxe"))
    assert "dhcp-hostsfile=/etc/dnsmasq.d/dhcp-hosts.conf" in rendered


def test_render_dnsmasq_conf_ipv6_only_has_no_ipv4_directives():
    rendered = render_dnsmasq_conf("enp3s0", ipv6=_ipv6(), https_port=443)
    assert "Authoritative source: spec.networking.{interface,ipv6}" in rendered
    assert "dhcp-range=::,static" not in rendered
    assert "enable-ra" in rendered
    assert "dhcp-range=fd00:80::100,fd00:80::200,64,12h" in rendered
    assert "dhcp-option=option6:dns-server,[fd00:80::1]" in rendered
    # DHCPv6 option 59：默认 snponly、tag:full ipxe.efi、iPXE 用户类走 HTTPS /boot/ipxe
    assert ("dhcp-option=tag:!ipxe,tag:!full,option6:bootfile-url,"
            "tftp://[fd00:80::2]/snponly.efi") in rendered
    assert ("dhcp-option=tag:!ipxe,tag:full,option6:bootfile-url,"
            "tftp://[fd00:80::2]/ipxe.efi") in rendered
    assert ("dhcp-option=tag:ipxe,option6:bootfile-url,"
            "https://[fd00:80::2]:443/boot/ipxe") in rendered
    assert "dhcp-userclass=set:ipxe,iPXE" in rendered
    # 不生成任何 IPv4 指令（DHCPv4 池/gateway/DNS/dhcp-boot）
    for ipv4_line in ("dhcp-range=192.168", "dhcp-option=3,", "dhcp-option=6,",
                      "dhcp-boot=", "dhcp-match=", "255.255.255.0"):
        assert ipv4_line not in rendered, ipv4_line
    assert "enable-tftp" in rendered


def test_render_dnsmasq_conf_dual_stack_keeps_both_families():
    rendered = render_dnsmasq_conf("enp3s0", ipv4=_ipv4(), ipv6=_ipv6(), https_port=443)
    assert "Authoritative source: spec.networking.{interface,ipv4,ipv6}" in rendered
    assert "dhcp-range=::,static" not in rendered
    assert "dhcp-range=192.168.80.50,192.168.80.100,255.255.255.0,12h" in rendered
    assert "dhcp-option=3,192.168.80.2" in rendered
    assert "dhcp-option=6,223.5.5.5" in rendered
    assert "dhcp-boot=tag:efi64,snponly.efi" in rendered
    assert "dhcp-boot=tag:full,ipxe.efi" in rendered
    assert "dhcp-boot=tag:ipxe,boot.ipxe" in rendered
    assert "enable-ra" in rendered
    assert "dhcp-range=fd00:80::100,fd00:80::200,64,12h" in rendered
    assert "dhcp-option=tag:!ipxe,tag:!full,option6:bootfile-url," in rendered
    assert "dhcp-option=tag:!ipxe,tag:full,option6:bootfile-url," in rendered
    assert "dhcp-option=tag:ipxe,option6:bootfile-url," in rendered
    assert rendered.count("dhcp-userclass=set:ipxe,iPXE") == 1
    # option 59 由独立标签互斥选择，iPXE 规则排在最后
    assert (rendered.index("tag:!ipxe,tag:!full")
            < rendered.index("tag:!ipxe,tag:full")
            < rendered.index("dhcp-option=tag:ipxe,option6:bootfile-url"))


def test_render_dnsmasq_conf_ipv6_uses_https_port():
    rendered = render_dnsmasq_conf("enp3s0", ipv4=_ipv4(), ipv6=_ipv6(), https_port=8443)
    assert ("dhcp-option=tag:ipxe,option6:bootfile-url,"
            "https://[fd00:80::2]:8443/boot/ipxe") in rendered
    assert ("dhcp-option=tag:!ipxe,tag:!full,option6:bootfile-url,"
            "tftp://[fd00:80::2]/snponly.efi") in rendered


def test_render_dnsmasq_conf_rejects_invalid_ipv6_boot_values():
    from types import SimpleNamespace

    ipv6 = SimpleNamespace(
        subnet="fd00:80::/64",
        dhcp_range="fd00:80::100,fd00:80::200",
        dns="fd00:80::1",
        boot_server_ip="fd00:80::2\nset injected 1",
    )
    with pytest.raises(ValueError, match="bootServerIp"):
        render_dnsmasq_conf("enp3s0", ipv4=_ipv4(), ipv6=ipv6)
    ipv6.boot_server_ip = "fd00:80::2"
    with pytest.raises(ValueError, match="https_port"):
        render_dnsmasq_conf("enp3s0", ipv4=_ipv4(), ipv6=ipv6, https_port=70000)


def test_render_dnsmasq_conf_requires_a_family():
    with pytest.raises(ValueError, match="at least one of ipv4 or ipv6"):
        render_dnsmasq_conf("enp3s0")


def test_render_netmask_derivation_for_16():
    ipv4 = Ipv4NetworkingSpec.model_validate({
        "subnet": "10.0.0.0/16",
        "dhcpRange": "10.0.0.50,10.0.0.100",
        "gateway": "10.0.0.1",
        "dns": "223.5.5.5",
    })
    rendered = render_dnsmasq_conf("enp3s0", ipv4=ipv4)
    assert "dhcp-range=10.0.0.50,10.0.0.100,255.255.0.0,12h" in rendered


def test_ensure_dnsmasq_conf_idempotent(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from control_plane.app.core import config as cfg

    net = SimpleNamespace(interface="eth-test0", ipv4=_ipv4(), ipv6=None)
    monkeypatch.setattr(cfg.CONFIG.spec, "networking", net)
    conf = tmp_path / "dnsmasq.conf"
    assert ensure_dnsmasq_conf(conf) is True  # 首次生成
    assert ensure_dnsmasq_conf(conf) is False  # 内容一致不重写
    assert "interface=eth-test0" in conf.read_text(encoding="utf-8")


def test_ensure_dnsmasq_conf_ipv6_uses_settings_https_port(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from control_plane.app.core import config as cfg

    net = SimpleNamespace(interface="eth-test0", ipv4=None, ipv6=_ipv6())
    monkeypatch.setattr(cfg.CONFIG.spec, "networking", net)
    monkeypatch.setenv("HEXCHORA_HTTPS_PORT", "8443")
    conf = tmp_path / "dnsmasq.conf"
    assert ensure_dnsmasq_conf(conf) is True
    rendered = conf.read_text(encoding="utf-8")
    assert ("dhcp-option=tag:ipxe,option6:bootfile-url,"
            "https://[fd00:80::2]:8443/boot/ipxe") in rendered
    assert ("dhcp-option=tag:!ipxe,tag:!full,option6:bootfile-url,"
            "tftp://[fd00:80::2]/snponly.efi") in rendered
    assert "dhcp-range=192.168" not in rendered


# ── 声明期语义校验（错误在 hexchora init 之前暴露）──

@pytest.mark.parametrize("old,new,needle", [
    ("192.168.80.2", "10.1.1.1", "outside subnet"),                    # 网关不在服务网段
    ("192.168.80.50,192.168.80.100", "192.168.80.100,192.168.80.50", "start must not exceed end"),
    ("192.168.80.50,192.168.80.100", "192.168.80.0,192.168.80.100", "network or broadcast"),
    ("192.168.80.50,192.168.80.100", "10.0.0.10,10.0.0.20", "outside subnet"),
    ("223.5.5.5", "not-an-ip", "not an IPv4 address"),
])
def test_networking_semantic_errors(tmp_path, old, new, needle):
    with pytest.raises(RuntimeError, match=needle):
        _load(tmp_path, MINIMAL.replace(old, new, 1))


def test_networking_rejects_ipv6_subnet(tmp_path):
    with pytest.raises(RuntimeError, match="IPv4"):
        _load(tmp_path, MINIMAL.replace("192.168.80.0/24", "fd00::/64", 1))


@pytest.mark.parametrize("old,new,needle", [
    ("192.168.80.2", "fd00::1", "gateway must be IPv4"),
    ("223.5.5.5", "fd00::1", "dns must be IPv4"),
    ("192.168.80.50,192.168.80.100", "fd00::100,fd00::200", "dhcpRange must be IPv4"),
])
def test_ipv4_networking_rejects_ipv6_values(tmp_path, old, new, needle):
    with pytest.raises(RuntimeError, match=needle):
        _load(tmp_path, MINIMAL.replace(old, new, 1))


def test_ipv6_networking_block_accepted(tmp_path):
    cfg = _load(tmp_path, MINIMAL + IPV6_BLOCK)
    ipv6 = cfg.spec.networking.ipv6
    assert ipv6 is not None
    assert ipv6.subnet == "fd00:80::/64"
    assert ipv6.dhcp_range == "fd00:80::100,fd00:80::200"
    assert ipv6.dns == "fd00:80::1"
    assert ipv6.boot_server_ip == "fd00:80::2"


def test_ipv6_networking_dns_may_be_outside_subnet(tmp_path):
    cfg = _load(tmp_path, (MINIMAL + IPV6_BLOCK).replace(
        "dns: fd00:80::1", "dns: 2001:db8::53"))
    assert cfg.spec.networking.ipv6 is not None
    assert cfg.spec.networking.ipv6.dns == "2001:db8::53"


def test_effective_config_and_hash_include_ipv6_only_when_declared(tmp_path):
    base = _load(tmp_path, MINIMAL)
    base_net = effective_config(base)["spec"]["networking"]
    assert "ipv6" not in base_net
    assert base_net["ipv4"] == {
        "subnet": "192.168.80.0/24",
        "dhcpRange": "192.168.80.50,192.168.80.100",
        "gateway": "192.168.80.2",
        "dns": "223.5.5.5",
    }
    extended = _load(tmp_path, MINIMAL + IPV6_BLOCK)
    extended_net = effective_config(extended)["spec"]["networking"]
    assert "ipv4" in extended_net
    assert extended_net["ipv6"] == {
        "subnet": "fd00:80::/64",
        "dhcpRange": "fd00:80::100,fd00:80::200",
        "dns": "fd00:80::1",
        "bootServerIp": "fd00:80::2",
    }
    assert config_hash(extended) != config_hash(base)


@pytest.mark.parametrize("old,new,needle", [
    ("fd00:80::/64", "192.168.80.0/24", "ipv6.subnet must be IPv6"),
    ("fd00:80::/64", "not-a-cidr", "ipv6.subnet must be an IPv6 CIDR"),
    ("fd00:80::100,fd00:80::200", "fd00:80::200,fd00:80::100", "start must not exceed end"),
    ("fd00:80::100,fd00:80::200", "fd00:81::10,fd00:81::20", "outside subnet"),
    ("fd00:80::100,fd00:80::200", "fd00:80::,fd00:80::200", "network address"),
    ("fd00:80::100,fd00:80::200", "192.168.80.50,192.168.80.100", "ipv6.dhcpRange must be IPv6"),
    ("fd00:80::100,fd00:80::200", "fd00:80::100", "start,end IPv6 address pair"),
    ("dns: fd00:80::1", "dns: 223.5.5.5", "ipv6.dns must be IPv6"),
    ("dns: fd00:80::1", "dns: not-an-ip", "ipv6.dns is not an IPv6 address"),
])
def test_ipv6_networking_semantic_errors(tmp_path, old, new, needle):
    with pytest.raises(RuntimeError, match=needle):
        _load(tmp_path, (MINIMAL + IPV6_BLOCK).replace(old, new, 1))


def test_ipv6_networking_rejects_explicit_null(tmp_path):
    with pytest.raises(RuntimeError, match="ipv6 must be a mapping when present"):
        _load(tmp_path, MINIMAL + "    ipv6:\n")


def test_ipv6_networking_rejects_ipv4_mapped_values(tmp_path):
    with pytest.raises(RuntimeError, match="IPv4-mapped"):
        _load(tmp_path, (MINIMAL + IPV6_BLOCK).replace(
            "subnet: fd00:80::/64", "subnet: ::ffff:0:0/96", 1))
    with pytest.raises(RuntimeError, match="IPv4-mapped"):
        _load(tmp_path, (MINIMAL + IPV6_BLOCK).replace(
            "dns: fd00:80::1", "dns: ::ffff:192.168.80.1", 1))


def test_ipv6_networking_rejects_zone_ids(tmp_path):
    for old, new in (
        ("subnet: fd00:80::/64", "subnet: fd00:80::/64%eth0"),
        ("dns: fd00:80::1", "dns: fd00:80::1%eth0"),
        ("dhcpRange: fd00:80::100,fd00:80::200", "dhcpRange: fd00:80::100%eth0,fd00:80::200"),
        ("bootServerIp: fd00:80::2", "bootServerIp: fd00:80::2%eth0"),
    ):
        with pytest.raises(RuntimeError, match="zone id"):
            _load(tmp_path, (MINIMAL + IPV6_BLOCK).replace(old, new, 1))


def test_ipv6_boot_server_ip_is_required(tmp_path):
    with pytest.raises(RuntimeError, match="invalid control plane configuration"):
        _load(tmp_path, MINIMAL + IPV6_BLOCK.replace("      bootServerIp: fd00:80::2\n", ""))


def test_ipv6_networking_rejects_multicast_values(tmp_path):
    body = MINIMAL + """    ipv6:
      subnet: ff02::/64
      dhcpRange: ff02::1,ff02::2
      dns: fd00:80::1
      bootServerIp: ff02::2
"""
    with pytest.raises(RuntimeError, match="multicast"):
        _load(tmp_path, body)


@pytest.mark.parametrize("value,needle", [
    ("::", "unspecified"),
    ("::1", "loopback"),
    ("fe80::1", "link-local"),
    ("ff02::1", "multicast"),
])
def test_ipv6_dns_rejects_reserved_addresses(tmp_path, value, needle):
    body = (MINIMAL + IPV6_BLOCK).replace("dns: fd00:80::1", f'dns: "{value}"', 1)
    with pytest.raises(RuntimeError, match=f"ipv6.dns.*{needle}"):
        _load(tmp_path, body)


@pytest.mark.parametrize("value", ["::", "::1", "fe80::1", "ff02::1"])
def test_render_dnsmasq_conf_rejects_reserved_ipv6_boot_server(value):
    from types import SimpleNamespace

    ipv6 = SimpleNamespace(
        subnet="fd00:80::/64",
        dhcp_range="fd00:80::100,fd00:80::200",
        dns="fd00:80::1",
        boot_server_ip=value,
    )
    with pytest.raises(ValueError, match="bootServerIp"):
        render_dnsmasq_conf("enp3s0", ipv4=_ipv4(), ipv6=ipv6, https_port=443)


def test_ipv6_networking_rejects_unknown_field(tmp_path):
    body = MINIMAL + IPV6_BLOCK + "      gateway: fd00:80::2\n"
    with pytest.raises(RuntimeError, match="invalid control plane configuration"):
        _load(tmp_path, body)


def test_api_version_is_locked(tmp_path):
    with pytest.raises(RuntimeError, match="apiVersion"):
        _load(tmp_path, MINIMAL.replace("hexchora.io/v1", "hexchora.io/v2", 1))


def test_server_cert_san_rejected_when_invalid(tmp_path):
    body = MINIMAL + "  serverCert:\n    san: \"IP:not-an-ip,DNS:localhost\"\n"
    with pytest.raises(RuntimeError, match="san"):
        _load(tmp_path, body)


def test_server_cert_san_rejects_zone_id(tmp_path):
    body = MINIMAL + "  serverCert:\n    san: \"IP:fe80::1%eth0,DNS:localhost\"\n"
    with pytest.raises(RuntimeError, match="zone id"):
        _load(tmp_path, body)


def test_bootstrap_default_ttl_must_not_exceed_max(tmp_path):
    body = MINIMAL + "  pki:\n    bootstrapTokenTtlMinutes: 120\n    bootstrapTokenMaxTtlMinutes: 60\n"
    with pytest.raises(RuntimeError, match="bootstrapTokenTtlMinutes"):
        _load(tmp_path, body)


def test_admin_cert_days_must_not_exceed_user_max(tmp_path):
    body = MINIMAL + "  auth:\n    adminCertDays: 4000\n    userCertDaysMax: 365\n"
    with pytest.raises(RuntimeError, match="adminCertDays"):
        _load(tmp_path, body)


def test_token_default_ttl_must_not_exceed_max(tmp_path):
    body = MINIMAL + "  auth:\n    tokenTtlHours: 900\n    tokenMaxTtlHours: 720\n"
    with pytest.raises(RuntimeError, match="tokenTtlHours"):
        _load(tmp_path, body)


def test_crl_refresh_must_be_below_next_update(tmp_path):
    body = MINIMAL + "  pki:\n    crlRefreshHours: 168\n"
    with pytest.raises(RuntimeError, match="crlRefreshHours"):
        _load(tmp_path, body)


def test_credentials_zero_disables(tmp_path):
    body = MINIMAL + "  credentials:\n    rotationHours: 0\n    reconcileIntervalSeconds: 0\n"
    cfg = _load(tmp_path, body)
    assert cfg.spec.credentials.rotation_hours == 0
    assert cfg.spec.credentials.reconcile_interval_seconds == 0


def test_rotation_hours_upper_bound(tmp_path):
    body = MINIMAL + "  credentials:\n    rotationHours: 8761\n"
    with pytest.raises(RuntimeError, match="rotationHours"):
        _load(tmp_path, body)


def test_config_hash_is_stable_and_sensitive(tmp_path):
    from control_plane.app.core.config_schema import config_hash

    first = _load(tmp_path, MINIMAL)
    again = _load(tmp_path, MINIMAL)
    assert config_hash(first) == config_hash(again)
    changed = _load(tmp_path, MINIMAL.replace("enp3s0", "enp4s0", 1))
    assert config_hash(changed) != config_hash(first)


def test_settings_reflect_declaration(tmp_path, monkeypatch):
    from control_plane.app.core import config as cfg

    body = MINIMAL + '''  auth:
    sessionTtlHours: 2
  registration:
    windowMaxTtlMinutes: 15
    windowMaxDevices: 7
  credentials:
    rotationHours: 0
    reconcileIntervalSeconds: 0
'''
    loaded = _load(tmp_path, body)
    monkeypatch.setattr(cfg, "CONFIG", loaded)
    monkeypatch.delenv("HEXCHORA_CP_CREDENTIAL_ROTATION_HOURS", raising=False)
    monkeypatch.delenv("HEXCHORA_CP_CREDENTIAL_RECONCILE_INTERVAL", raising=False)
    assert cfg.settings.session_ttl_seconds == 7200
    assert cfg.settings.registration_window_max_ttl_minutes == 15
    assert cfg.settings.registration_window_max_devices == 7
    assert cfg.settings.credential_rotation_hours == 0
    assert cfg.settings.credential_reconcile_interval == 0


# ── 对称地址族声明与旧平铺字段拒绝 ──

def test_legacy_flat_networking_fields_rejected(tmp_path):
    body = """apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: test-cp
spec:
  networking:
    interface: enp3s0
    subnet: 192.168.80.0/24
    dhcpRange: 192.168.80.50,192.168.80.100
    gateway: 192.168.80.2
    dns: 223.5.5.5
"""
    with pytest.raises(RuntimeError, match="Extra inputs are not permitted"):
        _load(tmp_path, body)


def test_networking_requires_at_least_one_family(tmp_path):
    body = """apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: test-cp
spec:
  networking:
    interface: enp3s0
"""
    with pytest.raises(RuntimeError, match="at least one of ipv4 or ipv6"):
        _load(tmp_path, body)


@pytest.mark.parametrize("block", ["null", "[]", "ipv4-text"])
def test_networking_rejects_null_or_nonmapping_blocks(tmp_path, block):
    body = """apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: test-cp
spec:
  networking:
    interface: enp3s0
    ipv6:
      subnet: fd00:80::/64
      dhcpRange: fd00:80::100,fd00:80::200
      dns: fd00:80::1
      bootServerIp: fd00:80::2
    ipv4: %s
""" % block
    with pytest.raises(RuntimeError, match="ipv4 must be a mapping when present"):
        _load(tmp_path, body)


def test_ipv6_only_default_san_has_no_loopback(tmp_path):
    body = """apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: test-cp
spec:
  networking:
    interface: enp3s0
    ipv6:
      subnet: fd00:80::/64
      dhcpRange: fd00:80::100,fd00:80::200
      dns: fd00:80::1
      bootServerIp: fd00:80::2
"""
    cfg = _load(tmp_path, body)
    assert cfg.spec.networking.ipv4 is None
    assert cfg.spec.server_cert.san == ""
    assert effective_cert_san(cfg) == "IP:fd00:80::2"
    assert "127.0.0.1" not in effective_cert_san(cfg)


def test_dual_stack_default_san_has_loopback_localhost_and_boot_ip(tmp_path):
    cfg = _load(tmp_path, MINIMAL + IPV6_BLOCK)
    assert effective_cert_san(cfg) == "IP:127.0.0.1,DNS:localhost,IP:fd00:80::2"


def test_server_cert_san_empty_is_allowed(tmp_path):
    body = MINIMAL + '  serverCert:\n    san: ""\n'
    cfg = _load(tmp_path, body)
    assert cfg.spec.server_cert.san == ""
    assert effective_cert_san(cfg) == "IP:127.0.0.1,DNS:localhost"


@pytest.mark.parametrize("body_block,needle", [
    ("subnet: 127.0.0.0/24", "loopback"),
    ("subnet: 169.254.0.0/16", "link-local"),
    ("subnet: 224.0.0.0/24", "multicast"),
    ("subnet: 0.0.0.0/8", "unspecified"),
    ("gateway: 127.0.0.1", "loopback"),
    ("gateway: 169.254.1.1", "link-local"),
    ("dns: 224.0.0.1", "multicast"),
    ("dns: 0.0.0.0", "unspecified"),
])
def test_ipv4_networking_rejects_reserved_addresses(tmp_path, body_block, needle):
    field, value = body_block.split(": ", 1)
    original = {
        "subnet": "      subnet: 192.168.80.0/24",
        "gateway": "      gateway: 192.168.80.2",
        "dns": "      dns: 223.5.5.5",
    }[field]
    body = MINIMAL.replace(original, f"      {field}: {value}", 1)
    with pytest.raises(RuntimeError, match=needle):
        _load(tmp_path, body)


def test_ipv4_networking_rejects_zone_and_mapped_values(tmp_path):
    for old, new in (
        ("subnet: 192.168.80.0/24", "subnet: 192.168.80.0/24%eth0"),
        ("gateway: 192.168.80.2", "gateway: 192.168.80.2%eth0"),
        ("dns: 223.5.5.5", "dns: fe80::1%eth0"),
    ):
        with pytest.raises(RuntimeError, match="zone id|must be IPv4"):
            _load(tmp_path, MINIMAL.replace(old, new, 1))
    with pytest.raises(RuntimeError, match="IPv4"):
        _load(tmp_path, MINIMAL.replace(
            "subnet: 192.168.80.0/24", "subnet: ::ffff:192.168.80.0/120", 1))


def test_ipv4_gateway_must_not_be_network_or_broadcast(tmp_path):
    for gateway in ("192.168.80.0", "192.168.80.255"):
        body = MINIMAL.replace("gateway: 192.168.80.2", f"gateway: {gateway}", 1)
        with pytest.raises(RuntimeError, match="network or broadcast"):
            _load(tmp_path, body)


def test_ipv6_boot_server_ip_must_be_outside_dhcp_range(tmp_path):
    body = (MINIMAL + IPV6_BLOCK).replace(
        "dhcpRange: fd00:80::100,fd00:80::200", "dhcpRange: fd00:80::1,fd00:80::3", 1)
    with pytest.raises(RuntimeError, match="bootServerIp must not be inside the DHCP range"):
        _load(tmp_path, body)


def test_ipv6_networking_rejects_boot_server_ip_outside_subnet(tmp_path):
    body = (MINIMAL + IPV6_BLOCK).replace("bootServerIp: fd00:80::2", "bootServerIp: fd00:81::2", 1)
    with pytest.raises(RuntimeError, match="outside subnet"):
        _load(tmp_path, body)


@pytest.mark.parametrize("raw,expected", [
    (" 192.168.80.50,192.168.80.100\n", "192.168.80.50,192.168.80.100"),
    ("\t192.168.80.50 , 192.168.80.100\t", "192.168.80.50,192.168.80.100"),
])
def test_ipv4_dhcp_range_is_normalized(raw, expected):
    ipv4 = Ipv4NetworkingSpec.model_validate({
        "subnet": "192.168.80.0/24",
        "dhcpRange": raw,
        "gateway": "192.168.80.2",
        "dns": "223.5.5.5",
    })
    assert ipv4.dhcp_range == expected
    rendered = render_dnsmasq_conf("enp3s0", ipv4=ipv4)
    assert "\ndhcp-range=192.168.80.50,192.168.80.100,255.255.255.0,12h\n" in rendered
    assert "\n,255.255.255.0,12h" not in rendered


@pytest.mark.parametrize("raw,expected", [
    (" fd00:80::100,fd00:80::200\n", "fd00:80::100,fd00:80::200"),
    ("\tfd00:80::100 , fd00:80::200\t", "fd00:80::100,fd00:80::200"),
])
def test_ipv6_dhcp_range_is_normalized(raw, expected):
    ipv6 = Ipv6NetworkingSpec.model_validate({
        "subnet": "fd00:80::/64",
        "dhcpRange": raw,
        "dns": "fd00:80::1",
        "bootServerIp": "fd00:80::2",
    })
    assert ipv6.dhcp_range == expected
    rendered = render_dnsmasq_conf("enp3s0", ipv6=ipv6, https_port=4443)
    range_lines = [line for line in rendered.splitlines() if line.startswith("dhcp-range=")]
    assert range_lines == ["dhcp-range=fd00:80::100,fd00:80::200,64,12h"]


def test_declared_dhcp_range_whitespace_renders_single_line(tmp_path):
    body = MINIMAL.replace(
        "dhcpRange: 192.168.80.50,192.168.80.100",
        'dhcpRange: " 192.168.80.50,192.168.80.100\\n"', 1)
    cfg = _load(tmp_path, body)
    ipv4 = cfg.spec.networking.ipv4
    assert ipv4 is not None
    assert ipv4.dhcp_range == "192.168.80.50,192.168.80.100"
    rendered = render_dnsmasq_conf(cfg.spec.networking.interface, ipv4=ipv4)
    assert "\ndhcp-range=192.168.80.50,192.168.80.100,255.255.255.0,12h\n" in rendered


@pytest.mark.parametrize("raw", [
    "192.168.80.50,192.168.80.100\n192.168.80.200",
    "192.168.80.50,192.168.80.100,",
    " 192.168.80.100,192.168.80.50 ",
])
def test_ipv4_dhcp_range_normalization_keeps_invalid_rejected(raw):
    with pytest.raises(ValidationError):
        Ipv4NetworkingSpec.model_validate({
            "subnet": "192.168.80.0/24",
            "dhcpRange": raw,
            "gateway": "192.168.80.2",
            "dns": "223.5.5.5",
        })


def test_interface_whitespace_is_rejected_and_valid_name_round_trips():
    ipv4 = {
        "subnet": "192.168.80.0/24",
        "dhcpRange": "192.168.80.50,192.168.80.100",
        "gateway": "192.168.80.2",
        "dns": "223.5.5.5",
    }
    net = NetworkingSpec.model_validate({"interface": "enp3s0", "ipv4": ipv4})
    assert net.interface == "enp3s0"
    rendered = render_dnsmasq_conf(net.interface, ipv4=net.ipv4)
    assert "\ninterface=enp3s0\n" in rendered
    for bad in (" enp3s0", "enp3s0 ", " enp3s0 ", "enp 3s0", "enp3s0\n", "\tenp3s0"):
        with pytest.raises(ValidationError):
            NetworkingSpec.model_validate({"interface": bad, "ipv4": ipv4})


def test_declared_interface_with_outer_whitespace_rejected(tmp_path):
    body = MINIMAL.replace("interface: enp3s0", 'interface: " enp3s0 "', 1)
    with pytest.raises(RuntimeError, match="without whitespace"):
        _load(tmp_path, body)
