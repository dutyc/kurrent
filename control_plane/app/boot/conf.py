"""dnsmasq.conf 派生生成：spec.networking 是权威，本模块渲染完整 dnsmasq.conf（幂等写）。

生成时机：控制面启动时（main.py 钩子）。yml 变更 → 重启控制面即覆盖 conf；
dnsmasq 容器挂载本文件（docker-compose.yml
${HEXCHORA_STATE_DIR}/control-plane/dnsmasq/dnsmasq.conf:/etc/dnsmasq.conf）。
dnsmasq.conf 只在进程启动时读取，改 networking 需重启 dnsmasq 容器；而 hosts 台账
（dhcp-hostsfile）由 dnsmasq 自己监听文件变化，控制面不需要 reload。

按地址族对称渲染：仅声明 ipv4 时只输出 DHCPv4/gateway/DNS/dhcp-boot；仅声明 ipv6 时
只输出 RA/DHCPv6/RDNSS/option 59，不出现 IPv4 指令；双栈同时输出两者。
"""

import ipaddress
import logging
from pathlib import Path

from ..core.config_schema import Ipv4NetworkingSpec, Ipv6NetworkingSpec
from ..core.netaddr import ensure_ipv6_not_reserved, parse_dhcp_range
from ..core.utils import align_owner

log = logging.getLogger("control-plane")

_HEADER = """\
# Generated from control_plane/hexchora.yaml spec.networking when the control plane starts; do not edit.
# Authoritative source: {source}

# Listen on the declared interface (effective with host networking; from spec.networking.interface)
interface={interface}
bind-interfaces
"""

_IPV4_POOL = """
# DHCP pool (from spec.networking.ipv4: netmask derived from subnet, pool bounds from dhcpRange, lease fixed at 12h)
dhcp-range={dhcp_range},{netmask},12h
dhcp-option=3,{gateway}
dhcp-option=6,{dns}
"""

_IPV4_ONLY_PLACEHOLDER = "dhcp-range=::,static\n"

_IPV6_POOL = """
# IPv6 router advertisements and DHCPv6 pool (from spec.networking.ipv6: prefix length derived from subnet, pool bounds from dhcpRange, lease fixed at 12h)
enable-ra
dhcp-range={v6_range},{prefixlen},12h
dhcp-option=option6:dns-server,[{dns}]
"""

_TFTP_COMMON = """
# Enable TFTP
enable-tftp
tftp-root=/var/tftp
"""

_IPV4_BOOT = """
# Architecture detection (PXE Client Architecture Option 93): UEFI x64 only
dhcp-match=set:efi64,option:client-arch,7       # UEFI x64 (EFI BC)
dhcp-match=set:efi64,option:client-arch,9       # UEFI x64 (EFI x86_64)

# Boot file dispatch (one request may match several lines; dnsmasq uses the last match, so keep specific ones later)
dhcp-boot=tag:efi64,snponly.efi                    # UEFI -> snponly.efi
dhcp-boot=tag:full,ipxe.efi                        # all-driver devices (dhcp-host set:full) -> ipxe.efi

# Detect the UEFI iPXE second request and serve the next-stage boot file boot.ipxe
dhcp-userclass=set:ipxe,iPXE
dhcp-boot=tag:ipxe,boot.ipxe
"""

_IPXE_USERCLASS_ONLY = """
# Detect the iPXE user class for DHCPv6 option 59 dispatch
dhcp-userclass=set:ipxe,iPXE
"""

_IPV6_OPTION59 = """
# DHCPv6 bootfile URL (option 59): default UEFI PXE over TFTP, tag:full all-driver over TFTP,
# iPXE user class over HTTPS /boot/ipxe; tags are mutually exclusive per request
dhcp-option=tag:!ipxe,tag:!full,option6:bootfile-url,tftp://{boot_host}/snponly.efi
dhcp-option=tag:!ipxe,tag:full,option6:bootfile-url,tftp://{boot_host}/ipxe.efi
dhcp-option=tag:ipxe,option6:bootfile-url,https://{boot_host}:{port}/boot/ipxe
"""

_FOOTER = """
# Static hostname assignment (used for dynamic iSCSI IQN generation)
# Extra host file to read
dhcp-hostsfile=/etc/dnsmasq.d/dhcp-hosts.conf
dhcp-leasefile=/var/lib/misc/dnsmasq.leases

# Logging (debugging)
log-dhcp
log-queries
"""

_IPV4_SOURCE = "spec.networking.{interface,ipv4}"
_IPV6_SOURCE = "spec.networking.{interface,ipv6}"
_DUAL_SOURCE = "spec.networking.{interface,ipv4,ipv6}"


def _validated_https_port(https_port: int) -> int:
    if isinstance(https_port, bool) or not isinstance(https_port, int) \
            or not 1 <= https_port <= 65535:
        raise ValueError("https_port must be an integer in 1..65535")
    return https_port


def _validated_boot_server_ip(value: str | None) -> str:
    """校验并规范化 bootServerIp；非法值直接拒绝，杜绝换行/命令注入。"""
    if not isinstance(value, str) or not value or value != value.strip() \
            or "%" in value or any(ch.isspace() for ch in value):
        raise ValueError("ipv6.bootServerIp must be an IPv6 address literal")
    try:
        addr = ipaddress.ip_address(value)
    except ValueError as exc:
        raise ValueError("ipv6.bootServerIp must be an IPv6 address literal") from exc
    if addr.version != 6 or addr.ipv4_mapped is not None:
        raise ValueError("ipv6.bootServerIp must be an IPv6 address literal")
    ensure_ipv6_not_reserved(addr, field="ipv6.bootServerIp", value=value)
    return str(addr)


def render_dnsmasq_conf(
    interface: str,
    *,
    ipv4: Ipv4NetworkingSpec | None = None,
    ipv6: Ipv6NetworkingSpec | None = None,
    https_port: int | None = None,
) -> str:
    """按 networking 声明渲染完整 dnsmasq.conf；缺失的地址族不生成对应指令。

    ipv4 存在时输出 DHCPv4 地址池、gateway、DNS 与 IPv4 dhcp-boot 派发；
    ipv6 存在时输出 enable-ra、DHCPv6 地址池、RDNSS 与 option 59 引导 URL
    （默认 snponly.efi、tag:full 为 ipxe.efi、iPXE 用户类走 HTTPS /boot/ipxe）。
    仅声明 ipv4 时保留历史 `dhcp-range=::,static` 占位以禁用动态 DHCPv6。
    """
    if not isinstance(interface, str) or interface != interface.strip() \
            or not interface or any(ch.isspace() for ch in interface):
        raise ValueError("interface must be a non-empty name without whitespace")
    if ipv4 is None and ipv6 is None:
        raise ValueError("at least one of ipv4 or ipv6 is required")

    parts = [_HEADER.format(source=_source_label(ipv4, ipv6), interface=interface)]
    if ipv4 is not None:
        netmask = str(ipaddress.ip_network(ipv4.subnet, strict=False).netmask)
        v4_start, v4_end = parse_dhcp_range(
            ipv4.dhcp_range, field="ipv4.dhcpRange", version=4)
        parts.append(_IPV4_POOL.format(
            dhcp_range=f"{v4_start},{v4_end}", netmask=netmask,
            gateway=ipv4.gateway, dns=ipv4.dns))
        if ipv6 is None:
            parts.append(_IPV4_ONLY_PLACEHOLDER)
    if ipv6 is not None:
        prefixlen = ipaddress.ip_network(ipv6.subnet, strict=False).prefixlen
        v6_start, v6_end = parse_dhcp_range(
            ipv6.dhcp_range, field="ipv6.dhcpRange", version=6)
        parts.append(_IPV6_POOL.format(
            v6_range=f"{v6_start},{v6_end}", prefixlen=prefixlen, dns=ipv6.dns))
        if https_port is None:
            from ..core.config import settings

            https_port = settings.https_port
        port = _validated_https_port(https_port)
        boot_host = f"[{_validated_boot_server_ip(ipv6.boot_server_ip)}]"
        if ipv4 is None:
            parts.append(_IPXE_USERCLASS_ONLY)
        parts.append(_IPV6_OPTION59.format(boot_host=boot_host, port=port))
    parts.append(_TFTP_COMMON)
    if ipv4 is not None:
        parts.append(_IPV4_BOOT)
    parts.append(_FOOTER)
    return "".join(parts)


def _source_label(ipv4: Ipv4NetworkingSpec | None, ipv6: Ipv6NetworkingSpec | None) -> str:
    if ipv4 is not None and ipv6 is not None:
        return _DUAL_SOURCE
    if ipv6 is not None:
        return _IPV6_SOURCE
    return _IPV4_SOURCE


def ensure_dnsmasq_conf(path: str | Path) -> bool:
    """幂等生成：内容与现文件一致则不写；返回是否发生了写入。"""
    from ..core.config import CONFIG, settings

    net = CONFIG.spec.networking
    rendered = render_dnsmasq_conf(
        net.interface, ipv4=net.ipv4, ipv6=net.ipv6, https_port=settings.https_port)
    conf_path = Path(path)
    if conf_path.is_file() and conf_path.read_text(encoding="utf-8") == rendered:
        return False
    conf_path.write_text(rendered, encoding="utf-8")
    align_owner(conf_path)
    log.info("dnsmasq: rendered %s from spec.networking", conf_path)
    return True
