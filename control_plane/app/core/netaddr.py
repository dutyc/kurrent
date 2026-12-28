"""共享 IP/URL 校验规则：配置声明、组件 URL、数据面与引导地址共用。

所有规则严格对齐 Go CLI（cli/internal/validate 与 hostcheck）：
- URL 只接受带 host 的绝对 http(s) URL，不接受 userinfo、query、fragment；
- IPv6 字面量主机在 URL 中必须加方括号，拒绝 zone id 与 IPv4-mapped IPv6；
- 网络声明与数据面/引导地址拒绝 loopback、link-local、multicast 与 unspecified；
- 裸 IP 字面量拒绝方括号、空白、CIDR 后缀与 zone id。
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

_RESERVED_TEXT = {
    "loopback": "the IPv{version} loopback address",
    "unspecified": "the IPv{version} unspecified address",
    "link-local": "a link-local IPv{version} address",
    "multicast": "a multicast IPv{version} address",
}
_HOSTNAME_LABEL_RE = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOSTNAME_RE = re.compile(
    rf"^(?:{_HOSTNAME_LABEL_RE}\.)*{_HOSTNAME_LABEL_RE}\.?$"
)
# 与保留地址前缀重叠的网段（网络声明不得落入或覆盖这些范围）
_RESERVED_PREFIXES = {
    4: (
        ("loopback", "127.0.0.0/8"),
        ("unspecified", "0.0.0.0/8"),
        ("link-local", "169.254.0.0/16"),
        ("multicast", "224.0.0.0/4"),
    ),
    6: (
        ("unspecified", "::/128"),
        ("loopback", "::1/128"),
        ("multicast", "ff00::/8"),
        ("link-local", "fe80::/10"),
    ),
}
_MAPPED_V6_NETWORK = ipaddress.ip_network("::ffff:0:0/96")


def _addr(value) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(value, str):
        return ipaddress.ip_address(value)
    return value


def is_ipv4_mapped(addr) -> bool:
    addr = _addr(addr)
    return isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None


def reserved_reason(addr) -> str | None:
    """返回 loopback/unspecified/link-local/multicast 原因；IPv4-mapped 不在此判定。"""
    addr = _addr(addr)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return None
    if addr.is_loopback:
        return "loopback"
    if addr.is_unspecified:
        return "unspecified"
    if addr.is_link_local:
        return "link-local"
    if addr.is_multicast:
        return "multicast"
    return None


def reserved_text(addr, reason: str) -> str:
    return _RESERVED_TEXT[reason].format(version=addr.version)


def ipv6_reserved_reason(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address | str,
) -> str | None:
    """返回 IPv6 保留地址原因（loopback/unspecified/link-local/multicast），否则 None。"""
    addr = _addr(addr)
    if not isinstance(addr, ipaddress.IPv6Address) or addr.ipv4_mapped is not None:
        return None
    return reserved_reason(addr)


def ensure_ipv6_not_reserved(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address | str,
    *,
    field: str,
    value: str | None = None,
) -> None:
    """保留 IPv6 地址抛 ValueError；错误文本带字段名与原因关键词。"""
    reason = ipv6_reserved_reason(addr)
    if reason is None:
        return
    parsed = _addr(addr)
    shown = value if value is not None else str(parsed)
    raise ValueError(f"{field} must not be {reserved_text(parsed, reason)}: {shown}")


def ensure_address_not_reserved(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address | str,
    *,
    field: str,
    value: str | None = None,
) -> None:
    """任一地址族的保留地址抛 ValueError。"""
    parsed = _addr(addr)
    reason = reserved_reason(parsed)
    if reason is None:
        return
    shown = value if value is not None else str(parsed)
    raise ValueError(f"{field} must not be {reserved_text(parsed, reason)}: {shown}")


def parse_bare_ip(
    value: str,
    *,
    field: str,
    version: int | None = None,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """解析裸 IP 字面量：拒绝空白、方括号、CIDR、zone id 与 IPv4-mapped IPv6。"""
    if not isinstance(value, str) or not value:
        kind = f"IPv{version}" if version else "IPv4 or IPv6"
        raise ValueError(f"{field} must be a {kind} address literal")
    if value != value.strip() or any(ch.isspace() for ch in value):
        raise ValueError(f"{field} must be an IP address literal without whitespace: {value!r}")
    if "%" in value:
        raise ValueError(f"{field} must not include a zone id: {value}")
    if "/" in value:
        raise ValueError(f"{field} must be an IP address, not a CIDR: {value}")
    if "[" in value or "]" in value:
        raise ValueError(f"{field} must be a bare IP address without brackets: {value}")
    try:
        addr = ipaddress.ip_address(value)
    except ValueError as exc:
        kind = f"IPv{version}" if version else "IP"
        raise ValueError(f"{field} is not an {kind} address: {value}") from exc
    if version is not None and addr.version != version:
        if addr.version == 6 and addr.ipv4_mapped is not None:
            raise ValueError(f"{field} must not be an IPv4-mapped IPv6 address: {value}")
        raise ValueError(f"{field} must be IPv{version}: {value}")
    if addr.version == 6 and addr.ipv4_mapped is not None:
        raise ValueError(f"{field} must not be an IPv4-mapped IPv6 address: {value}")
    return addr


def parse_network_cidr(
    value: str,
    *,
    field: str,
    version: int,
) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    """解析网络声明 CIDR：校验地址族、zone id、mapped 与保留前缀重叠。"""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field} must be an IPv{version} CIDR")
    if "%" in value:
        raise ValueError(f"{field} must not include a zone id: {value}")
    if "/" not in value:
        try:
            ipaddress.ip_address(value)
        except ValueError:
            raise ValueError(f"{field} must be an IPv{version} CIDR such as "
                             f"fd00:80::/64 or 192.168.80.0/24") from None
        raise ValueError(f"{field} must be a CIDR prefix: {value}")
    try:
        network = ipaddress.ip_network(value, strict=False)
    except ValueError as exc:
        raise ValueError(f"{field} must be an IPv{version} CIDR such as "
                         f"fd00:80::/64 or 192.168.80.0/24") from exc
    if network.version == 6 and network.overlaps(_MAPPED_V6_NETWORK):
        raise ValueError(f"{field} must not cover the IPv4-mapped IPv6 range")
    if network.version != version:
        raise ValueError(f"{field} must be IPv{version}")
    for reason, prefix in _RESERVED_PREFIXES[version]:
        reserved = ipaddress.ip_network(prefix)
        if network.overlaps(reserved):
            raise ValueError(f"{field} must not be or overlap a {reason} IPv{version} network: {value}")
    return network


def parse_dhcp_range(
    value: str,
    *,
    field: str,
    version: int,
) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address,
           ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """解析 start,end 地址对：校验同族、mapped、zone 与起止顺序。"""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a start,end IPv{version} address pair")
    parts = [part.strip() for part in value.split(",")]
    if len(parts) != 2:
        raise ValueError(f"{field} must be a start,end IPv{version} address pair")
    if any("%" in part for part in parts):
        raise ValueError(f"{field} must not include a zone id")
    addrs = []
    for part in parts:
        try:
            addr = ipaddress.ip_address(part)
        except ValueError as exc:
            raise ValueError(f"{field} must be a start,end IPv{version} address pair") from exc
        if addr.version == 6 and addr.ipv4_mapped is not None:
            raise ValueError(f"{field} must not include IPv4-mapped IPv6 addresses")
        if addr.version != version:
            raise ValueError(f"{field} must be IPv{version}")
        addrs.append(addr)
    start, end = addrs
    if start > end:
        raise ValueError(f"{field} start must not exceed end")
    return start, end


@dataclass(frozen=True)
class ParsedHTTPURL:
    """校验后的 http(s) URL 组成部分（host 为裸 IP 或小写 DNS 名）。"""
    text: str
    scheme: str
    host: str
    port: int | None
    host_kind: str  # "ipv4" | "ipv6" | "dns"
    path: str = ""

    def uri_host(self) -> str:
        return f"[{self.host}]" if self.host_kind == "ipv6" else self.host


def parse_http_url(value: str, *, field: str = "url") -> ParsedHTTPURL:
    """校验绝对 http(s) URL：无 userinfo/query/fragment；IPv6 主机必须加方括号。"""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an absolute http(s) URL")
    raw = value.strip()
    if not raw:
        raise ValueError(f"{field} must be an absolute http(s) URL")
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise ValueError(f"{field} must not contain whitespace or control characters")
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise ValueError(f"{field} must be an absolute http(s) URL") from exc
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"{field} must be an absolute http(s) URL")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError(f"{field} must not contain userinfo")
    if parts.query or parts.fragment:
        raise ValueError(f"{field} must not contain a query string or fragment")
    netloc = parts.netloc
    if netloc.startswith("["):
        close = netloc.find("]")
        if close < 0:
            raise ValueError(f"{field} has an unterminated IPv6 host")
        host_literal = netloc[1:close]
        rest = netloc[close + 1:]
        if rest and not rest.startswith(":"):
            raise ValueError(f"{field} has an invalid host: {raw}")
        if rest == ":":
            raise ValueError(f"{field} has an invalid port: ''")
        port_text = rest[1:] if rest.startswith(":") else ""
        if "%" in host_literal:
            raise ValueError(f"{field} host must not include a zone id")
        try:
            addr = ipaddress.ip_address(host_literal)
        except ValueError as exc:
            raise ValueError(f"{field} host must be a valid IPv6 literal") from exc
        if addr.version != 6:
            raise ValueError(f"{field} bracketed host must be an IPv6 address")
        if addr.ipv4_mapped is not None:
            raise ValueError(f"{field} host must not be an IPv4-mapped IPv6 address")
        host = str(addr)
        host_kind = "ipv6"
    else:
        if "[" in netloc or "]" in netloc:
            raise ValueError(f"{field} has an invalid host: {raw}")
        if netloc.count(":") > 1:
            raise ValueError(
                f"{field} must bracket IPv6 literal hosts (e.g. https://[fd00::1]): {raw}")
        if ":" in netloc:
            host_text, port_text = netloc.split(":", 1)
            if not port_text:
                raise ValueError(f"{field} has an invalid port: ''")
        else:
            host_text, port_text = netloc, ""
        if not host_text:
            raise ValueError(f"{field} must include a host")
        if "%" in host_text:
            raise ValueError(f"{field} host must not include a zone id")
        try:
            addr = ipaddress.ip_address(host_text)
        except ValueError:
            if not _HOSTNAME_RE.fullmatch(host_text) or len(host_text.rstrip(".")) > 253:
                raise ValueError(f"{field} has an invalid host: {host_text}") from None
            host = host_text.lower()
            host_kind = "dns"
        else:
            if addr.version == 6:
                raise ValueError(
                    f"{field} must bracket IPv6 literal hosts (e.g. https://[fd00::1]): {raw}")
            if addr.is_unspecified or addr.is_multicast:
                raise ValueError(f"{field} host must not be {reserved_text(addr, reserved_reason(addr))}")
            host = str(addr)
            host_kind = "ipv4"
    if port_text:
        if not port_text.isascii() or not port_text.isdigit():
            raise ValueError(f"{field} has an invalid port: {port_text!r}")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError(f"{field} has an invalid port: {port}")
    else:
        port = None
    return ParsedHTTPURL(text=raw, scheme=parts.scheme, host=host, port=port,
                         host_kind=host_kind, path=parts.path)


def validate_data_plane_ip(value: str, *, field: str = "storager_ip") -> str:
    """数据面/引导地址：裸 IP，拒绝保留地址、zone、mapped 与 CIDR；返回规范字符串。"""
    addr = parse_bare_ip(value, field=field)
    ensure_address_not_reserved(addr, field=field, value=value)
    return str(addr)

