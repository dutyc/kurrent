"""dnsmasq.conf 派生生成：spec.networking 是权威，本模块渲染完整 dnsmasq.conf（幂等写）。

生成时机：控制面启动时（main.py 钩子）。yml 变更 → 重启控制面即覆盖 conf；
dnsmasq 容器挂载本文件（docker-compose.yml
${KURRENT_STATE_DIR}/control-plane/dnsmasq/dnsmasq.conf:/etc/dnsmasq.conf）。
dnsmasq.conf 只在进程启动时读取，改 networking 需重启 dnsmasq 容器；而 hosts 台账
（dhcp-hostsfile）由 dnsmasq 自己监听文件变化，控制面不需要 reload。
"""

import ipaddress
import logging
from pathlib import Path

from ..core.config_schema import Ipv6NetworkingSpec
from ..core.utils import align_owner

log = logging.getLogger("control-plane")

# 固定部分模板（dnsmasq 容器视角路径）：TFTP/架构识别/引导文件分发/hosts 台账/日志
_TEMPLATE = """\
# Generated from control_plane/kurrent.yaml spec.networking when the control plane starts; do not edit.
# Authoritative source: {source}

# Listen on the declared interface (effective with host networking; from spec.networking.interface)
interface={interface}
bind-interfaces
{ipv6_placeholder}
# DHCP pool (from spec.networking: netmask derived from subnet, pool bounds from dhcpRange, lease fixed at 12h)
dhcp-range={dhcp_range},{netmask},12h
dhcp-option=3,{gateway}
dhcp-option=6,{dns}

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

_IPV4_SOURCE = "spec.networking.{interface,subnet,dhcpRange,gateway,dns}"
_IPV4_IPV6_SOURCE = (
    "spec.networking.{interface,subnet,dhcpRange,gateway,dns} and "
    "spec.networking.ipv6.{subnet,dhcpRange,dns}"
)


def render_dnsmasq_conf(
    interface: str,
    subnet: str,
    dhcp_range: str,
    gateway: str,
    dns: str,
    ipv6: Ipv6NetworkingSpec | None = None,
) -> str:
    """按 networking 声明渲染完整 dnsmasq.conf；subnet（CIDR）推导 IPv4 netmask。

    ipv6 为空时保持 IPv4-only 输出；存在 spec.networking.ipv6 时移除 IPv6 占位行，
    生成 enable-ra、DHCPv6 地址池（前缀长度由 ipv6.subnet 推导）与 DHCPv6 DNS。
    """
    netmask = str(ipaddress.ip_network(subnet, strict=False).netmask)
    if ipv6 is None:
        source = _IPV4_SOURCE
        ipv6_placeholder = "dhcp-range=::,static\n"
    else:
        prefixlen = ipaddress.ip_network(ipv6.subnet, strict=False).prefixlen
        v6_range = ",".join(
            str(ipaddress.ip_address(part.strip())) for part in ipv6.dhcp_range.split(",")
        )
        source = _IPV4_IPV6_SOURCE
        ipv6_placeholder = (
            "\n# IPv6 router advertisements and DHCPv6 pool (from spec.networking.ipv6: "
            "prefix length derived from subnet, pool bounds from dhcpRange, lease fixed at 12h)\n"
            "enable-ra\n"
            f"dhcp-range={v6_range},{prefixlen},12h\n"
            f"dhcp-option=option6:dns-server,[{ipv6.dns}]\n"
        )
    return _TEMPLATE.format(
        interface=interface, dhcp_range=dhcp_range, netmask=netmask, gateway=gateway, dns=dns,
        source=source, ipv6_placeholder=ipv6_placeholder,
    )


def ensure_dnsmasq_conf(path: str | Path) -> bool:
    """幂等生成：内容与现文件一致则不写；返回是否发生了写入。"""
    from ..core.config import CONFIG

    net = CONFIG.spec.networking
    rendered = render_dnsmasq_conf(net.interface, net.subnet, net.dhcp_range, net.gateway,
                                   net.dns, ipv6=net.ipv6)
    conf_path = Path(path)
    if conf_path.is_file() and conf_path.read_text(encoding="utf-8") == rendered:
        return False
    conf_path.write_text(rendered, encoding="utf-8")
    align_owner(conf_path)
    log.info("dnsmasq: rendered %s from spec.networking", conf_path)
    return True
