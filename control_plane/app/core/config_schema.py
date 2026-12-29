"""控制面声明式配置模型：唯一权威 schema（运行时加载与 CLI 校验共用）。

本模块只定义模型与校验，不读取环境、不落盘；运行时单例在 config.py，
`python -m app.core.config_tool validate|show` 在控制面镜像内复用同一模型——
CLI 不再维护第二套字段白名单。

校验语义：
- 未知字段拒绝（extra="forbid"）、默认值注入、apiVersion/kind 锁定；
- networking 是部署事实（必填）且做网段/池/网关的跨字段校验，错误在
  hexchora init 之前暴露，而不是等控制面容器崩溃；
- 协议契约与安全边界（nonce TTL、超时等）留在代码，不进入声明。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import (BaseModel, ConfigDict, Field, ValidationError,
                      field_validator, model_validator)

from .netaddr import (
    ensure_address_not_reserved, ensure_ipv6_not_reserved, parse_bare_ip,
    parse_dhcp_range, parse_network_cidr,
)

CONFIG_API_VERSION = "hexchora.io/v1"

# DNS SAN：允许主机名、localhost 与通配符（nginx 服务器名场景）
_DNS_RE = re.compile(
    r"^(?:\*\.)?(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)
_METADATA_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")


def parse_san_entries(spec: str) -> list[tuple[str, str]]:
    """解析 spec.serverCert.san（逗号分隔的 IP:/DNS: 条目）。

    非法条目直接拒绝（声明期失败优于启动时静默忽略）；返回去重后的
    (kind, value) 列表，供证书生成与漂移比较共用。
    """
    entries: list[tuple[str, str]] = []
    for raw in (part.strip() for part in spec.split(",")):
        if not raw:
            continue
        kind, sep, value = raw.partition(":")
        kind, value = kind.strip().upper(), value.strip()
        if not sep or not value:
            raise ValueError(f"invalid san entry {raw!r}: expected IP:<addr> or DNS:<name>")
        if kind == "IP":
            if "%" in value:
                raise ValueError(f"invalid san IP {raw!r}: zone id is not allowed")
            try:
                addr = ipaddress.ip_address(value)
            except ValueError as exc:
                raise ValueError(f"invalid san IP {raw!r}") from exc
            if addr.version == 6 and addr.ipv4_mapped is not None:
                raise ValueError(f"invalid san IP {raw!r}: IPv4-mapped IPv6 addresses are not allowed")
            value = str(addr)
        elif kind == "DNS":
            if not _DNS_RE.fullmatch(value):
                raise ValueError(f"invalid san DNS name {raw!r}")
        else:
            raise ValueError(f"invalid san entry {raw!r}: kind must be IP or DNS")
        if (kind, value) in entries:
            raise ValueError(f"duplicate san entry {raw!r}")
        entries.append((kind, value))
    if not entries:
        raise ValueError("san must contain at least one IP: or DNS: entry")
    return entries


class Ipv4NetworkingSpec(BaseModel):
    """spec.networking.ipv4：同接口的 DHCPv4 网络声明。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    subnet: str = Field(alias="subnet")
    dhcp_range: str = Field(alias="dhcpRange")
    gateway: str = Field(alias="gateway")
    dns: str = Field(alias="dns")

    @field_validator("subnet")
    @classmethod
    def _check_subnet(cls, value: str) -> str:
        parse_network_cidr(value, field="ipv4.subnet", version=4)
        return value

    @field_validator("gateway", "dns")
    @classmethod
    def _check_address(cls, value: str, info) -> str:
        field = f"ipv4.{info.field_name}"
        addr = parse_bare_ip(value, field=field, version=4)
        ensure_address_not_reserved(addr, field=field, value=value)
        return value

    @field_validator("dhcp_range")
    @classmethod
    def _check_range_syntax(cls, value: str) -> str:
        start, end = parse_dhcp_range(value, field="ipv4.dhcpRange", version=4)
        return f"{start},{end}"

    @model_validator(mode="after")
    def _check_network_consistency(self) -> "Ipv4NetworkingSpec":
        network = ipaddress.ip_network(self.subnet, strict=False)
        gateway = ipaddress.ip_address(self.gateway)
        if gateway not in network:
            raise ValueError(f"ipv4.gateway {self.gateway} is outside subnet {self.subnet}")
        if gateway in (network.network_address, network.broadcast_address):
            raise ValueError("ipv4.gateway must not be the subnet network or broadcast address")
        start, end = parse_dhcp_range(self.dhcp_range, field="ipv4.dhcpRange", version=4)
        if start not in network or end not in network:
            raise ValueError(f"ipv4.dhcpRange {self.dhcp_range} is outside subnet {self.subnet}")
        if start in (network.network_address, network.broadcast_address) \
                or end in (network.network_address, network.broadcast_address):
            raise ValueError("ipv4.dhcpRange must not include the subnet network or broadcast address")
        for addr in (start, end):
            ensure_address_not_reserved(addr, field="ipv4.dhcpRange", value=str(addr))
        return self


class Ipv6NetworkingSpec(BaseModel):
    """spec.networking.ipv6：同接口的 DHCPv6/RA 网络声明。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    subnet: str = Field(alias="subnet")
    dhcp_range: str = Field(alias="dhcpRange")
    dns: str = Field(alias="dns")
    boot_server_ip: str = Field(alias="bootServerIp")

    @field_validator("subnet")
    @classmethod
    def _check_subnet(cls, value: str) -> str:
        parse_network_cidr(value, field="ipv6.subnet", version=6)
        return value

    @field_validator("dns")
    @classmethod
    def _check_dns(cls, value: str) -> str:
        if "%" in value:
            raise ValueError("ipv6.dns must not include a zone id")
        addr = parse_bare_ip(value, field="ipv6.dns", version=6)
        ensure_ipv6_not_reserved(addr, field="ipv6.dns", value=value)
        return value

    @field_validator("boot_server_ip")
    @classmethod
    def _check_boot_server_ip(cls, value: str) -> str:
        if "%" in value:
            raise ValueError("ipv6.bootServerIp must not include a zone id")
        addr = parse_bare_ip(value, field="ipv6.bootServerIp", version=6)
        ensure_ipv6_not_reserved(addr, field="ipv6.bootServerIp", value=value)
        return value

    @field_validator("dhcp_range")
    @classmethod
    def _check_range_syntax(cls, value: str) -> str:
        start, end = parse_dhcp_range(value, field="ipv6.dhcpRange", version=6)
        return f"{start},{end}"

    @model_validator(mode="after")
    def _check_network_consistency(self) -> "Ipv6NetworkingSpec":
        network = ipaddress.ip_network(self.subnet, strict=False)
        boot_server_ip = ipaddress.ip_address(self.boot_server_ip)
        if boot_server_ip not in network:
            raise ValueError(
                f"ipv6.bootServerIp {self.boot_server_ip} is outside subnet {self.subnet}")
        if boot_server_ip == network.network_address:
            raise ValueError("ipv6.bootServerIp must not be the subnet network address")
        start, end = parse_dhcp_range(self.dhcp_range, field="ipv6.dhcpRange", version=6)
        if start not in network or end not in network:
            raise ValueError(f"ipv6.dhcpRange {self.dhcp_range} is outside subnet {self.subnet}")
        for addr in (start, end):
            if addr == network.network_address:
                raise ValueError("ipv6.dhcpRange must not include the subnet network address")
            ensure_ipv6_not_reserved(addr, field="ipv6.dhcpRange", value=str(addr))
        if start <= boot_server_ip <= end:
            raise ValueError(
                "ipv6.bootServerIp must not be inside the DHCP range "
                f"{self.dhcp_range}: {self.boot_server_ip}")
        return self


class NetworkingSpec(BaseModel):
    """spec.networking：PXE 部署网络声明（dnsmasq.conf 的唯一权威来源）。

    interface 必填；ipv4/ipv6 至少声明一个，缺失的地址族不生成配置。
    旧平铺 IPv4 字段（subnet/dhcpRange/gateway/dns）由 extra="forbid" 拒绝。
    """
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    interface: str = Field(alias="interface", min_length=1, max_length=15)
    ipv4: Ipv4NetworkingSpec | None = Field(None, alias="ipv4")
    ipv6: Ipv6NetworkingSpec | None = Field(None, alias="ipv6")

    @field_validator("interface")
    @classmethod
    def _check_interface(cls, value: str) -> str:
        if not value or any(ch.isspace() for ch in value):
            raise ValueError("interface must be a non-empty name without whitespace")
        return value

    @field_validator("ipv4", "ipv6", mode="before")
    @classmethod
    def _require_mapping_when_present(cls, value, info):
        if value is None or not isinstance(value, dict):
            raise ValueError(f"{info.field_name} must be a mapping when present")
        return value

    @model_validator(mode="after")
    def _check_family_present(self) -> "NetworkingSpec":
        if self.ipv4 is None and self.ipv6 is None:
            raise ValueError("networking must declare at least one of ipv4 or ipv6")
        return self


class PkiSpec(BaseModel):
    """spec.pki：组件 PKI 与 bootstrap token 策略。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    bootstrap_token_ttl_minutes: int = Field(60, alias="bootstrapTokenTtlMinutes", ge=1, le=1440)
    bootstrap_token_max_ttl_minutes: int = Field(1440, alias="bootstrapTokenMaxTtlMinutes", ge=1, le=1440)
    bootstrap_token_max_uses: int = Field(100, alias="bootstrapTokenMaxUses", ge=1, le=1000)
    component_cert_days: int = Field(90, alias="componentCertDays", ge=1, le=3650)
    renew_threshold: float = Field(0.2, alias="renewThreshold", gt=0, le=1)
    # 必须小于 clients.crl 的 nextUpdate（7 天）；重签后 nginx reload 生效
    crl_refresh_hours: int = Field(12, alias="crlRefreshHours", ge=1, le=167)

    @model_validator(mode="after")
    def _check_token_ttl(self) -> "PkiSpec":
        if self.bootstrap_token_ttl_minutes > self.bootstrap_token_max_ttl_minutes:
            raise ValueError("bootstrapTokenTtlMinutes must not exceed bootstrapTokenMaxTtlMinutes")
        return self


class ServerCertSpec(BaseModel):
    """spec.serverCert：TOFU 引导链自签服务器证书（nginx 443 使用）。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    san: str = Field("", alias="san")
    days: int = Field(3650, alias="days", ge=1, le=36500)
    # 声明变化时是否自动重签：默认关闭——轮换会改变 TOFU 指纹，须显式开启
    rotate_on_change: bool = Field(False, alias="rotateOnChange")

    @field_validator("san")
    @classmethod
    def _check_san(cls, value: str) -> str:
        if not value.strip():
            return ""
        parse_san_entries(value)
        return value


class BootSpec(BaseModel):
    """spec.boot：iPXE 引导行为。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    default_arch: str = Field("x86_64", alias="defaultArch", min_length=1, max_length=32)
    menu_timeout_ms: int = Field(5000, alias="menuTimeoutMs", ge=0)
    auto_boot_timeout_ms: int = Field(1, alias="autoBootTimeoutMs", ge=0)

    @field_validator("default_arch")
    @classmethod
    def _check_arch(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_]+", value):
            raise ValueError("defaultArch must use letters, digits or underscore")
        return value


class AuthSpec(BaseModel):
    """spec.auth：管理面证书与会话/自动化 token 策略。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    session_ttl_hours: int = Field(12, alias="sessionTtlHours", ge=1, le=168)
    admin_cert_days: int = Field(365, alias="adminCertDays", ge=1, le=3650)
    user_cert_days_max: int = Field(3650, alias="userCertDaysMax", ge=1, le=36500)
    token_ttl_hours: int = Field(24, alias="tokenTtlHours", ge=1, le=8760)
    token_max_ttl_hours: int = Field(720, alias="tokenMaxTtlHours", ge=1, le=8760)

    @model_validator(mode="after")
    def _check_cert_and_token_bounds(self) -> "AuthSpec":
        if self.admin_cert_days > self.user_cert_days_max:
            raise ValueError("adminCertDays must not exceed userCertDaysMax")
        if self.token_ttl_hours > self.token_max_ttl_hours:
            raise ValueError("tokenTtlHours must not exceed tokenMaxTtlHours")
        return self


class RegistrationSpec(BaseModel):
    """spec.registration：设备注册窗口上限（TTL 下限 1 分钟是协议语义，不入声明）。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    window_max_ttl_minutes: int = Field(60, alias="windowMaxTtlMinutes", ge=1, le=1440)
    window_max_devices: int = Field(1000, alias="windowMaxDevices", ge=1, le=100000)


class CredentialsSpec(BaseModel):
    """spec.credentials：DHHC-1 轮换与推送对账（0 = 关闭对应后台任务）。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    rotation_hours: float = Field(24, alias="rotationHours", ge=0, le=8760)
    reconcile_interval_seconds: float = Field(
        60, alias="reconcileIntervalSeconds", ge=0, le=86400)


class TlsFaceSpec(BaseModel):
    """单个 TLS 面的策略：管理面 443 与引导面 4443 各一份。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    min_version: Literal["1.2", "1.3"] = Field("1.2", alias="minVersion")
    # 空列表 = 沿用 OpenSSL 库默认组；非空时渲染为 ssl_conf_command Groups
    kex_groups: list[str] = Field(default_factory=list, alias="kexGroups")
    hybrid_required: bool = Field(False, alias="hybridRequired")

    @field_validator("kex_groups")
    @classmethod
    def _check_groups(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("kexGroups must not contain duplicates")
        for group in value:
            if not re.fullmatch(r"[A-Za-z0-9-]+", group):
                raise ValueError(f"invalid kex group name: {group}")
        return value

    @model_validator(mode="after")
    def _check_hybrid(self) -> "TlsFaceSpec":
        if self.hybrid_required:
            if self.min_version != "1.3":
                raise ValueError("hybridRequired requires minVersion 1.3")
            if not any("MLKEM" in group.upper() for group in self.kex_groups):
                raise ValueError("hybridRequired requires a hybrid group in kexGroups")
        return self


class TlsProfileSpec(BaseModel):
    """spec.crypto.tls：管理面与引导面分档。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    management: TlsFaceSpec = Field(default_factory=TlsFaceSpec)
    boot: TlsFaceSpec = Field(default_factory=TlsFaceSpec)


class DeprecationEntry(BaseModel):
    """算法弃用日期：到期后继续留在允许集里会告警。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    algorithm: str = Field(alias="algorithm", min_length=1, max_length=32)
    at: str = Field(alias="at", min_length=10, max_length=10)

    @field_validator("at")
    @classmethod
    def _check_date(cls, value: str) -> str:
        import datetime as _dt
        try:
            _dt.date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("at must be an ISO date (YYYY-MM-DD)") from exc
        return value


class SignaturePolicySpec(BaseModel):
    """spec.crypto.signatures：签发允许的密钥/摘要集合。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    ca_keys: list[Literal["rsa-3072"]] = Field(default_factory=lambda: ["rsa-3072"], alias="caKeys")
    leaf_keys: list[Literal["rsa-2048", "ecdsa-p256"]] = Field(
        default_factory=lambda: ["rsa-2048", "ecdsa-p256"], alias="leafKeys")
    hashes: list[Literal["sha256", "sha384"]] = Field(
        default_factory=lambda: ["sha256"], alias="hashes")
    deprecate: list[DeprecationEntry] = Field(default_factory=list)

    @field_validator("ca_keys", "leaf_keys", "hashes")
    @classmethod
    def _check_non_empty_unique(cls, value: list[str], info) -> list[str]:
        if not value:
            raise ValueError(f"{info.field_name} must contain at least one value")
        if len(set(value)) != len(value):
            raise ValueError(f"{info.field_name} must not contain duplicates")
        return value

    @model_validator(mode="after")
    def _check_deprecations(self) -> "SignaturePolicySpec":
        allowed = set(self.ca_keys) | set(self.leaf_keys) | set(self.hashes)
        seen: set[str] = set()
        for entry in self.deprecate:
            if entry.algorithm not in allowed:
                raise ValueError(f"deprecate entry names an algorithm outside the allowlists: {entry.algorithm}")
            if entry.algorithm in seen:
                raise ValueError(f"duplicate deprecate entry: {entry.algorithm}")
            seen.add(entry.algorithm)
        return self


class CryptoSpec(BaseModel):
    """spec.crypto：算法允许集与 TLS 策略（默认值等于既有行为）。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    tls: TlsProfileSpec = Field(default_factory=TlsProfileSpec)
    signatures: SignaturePolicySpec = Field(default_factory=SignaturePolicySpec)


class Spec(BaseModel):
    """spec：networking 必填，其余块带默认值；未知字段拒绝。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    networking: NetworkingSpec
    pki: PkiSpec = Field(default_factory=PkiSpec)
    server_cert: ServerCertSpec = Field(default_factory=ServerCertSpec, alias="serverCert")
    boot: BootSpec = Field(default_factory=BootSpec)
    auth: AuthSpec = Field(default_factory=AuthSpec)
    registration: RegistrationSpec = Field(default_factory=RegistrationSpec)
    credentials: CredentialsSpec = Field(default_factory=CredentialsSpec)
    crypto: CryptoSpec = Field(default_factory=CryptoSpec)
    agent_timeout_sec: float = Field(10, alias="agentTimeoutSec", gt=0, le=600)


class MetadataSpec(BaseModel):
    """metadata：控制面名称（声明身份）。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str = Field(alias="name", min_length=1, max_length=63)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not _METADATA_NAME_RE.fullmatch(value):
            raise ValueError("name must use lowercase letters, digits, dot or dash")
        return value


class ControlPlaneConfiguration(BaseModel):
    """控制面配置根（apiVersion/kind/metadata/spec）。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    api_version: Literal["hexchora.io/v1"] = Field(CONFIG_API_VERSION, alias="apiVersion")
    kind: Literal["ControlPlaneConfiguration"] = "ControlPlaneConfiguration"
    metadata: MetadataSpec
    spec: Spec


def effective_cert_san(cfg: ControlPlaneConfiguration) -> str:
    """生效服务器证书 SAN：声明值 + IPv4 默认回退 + IPv6 引导地址并入。

    声明为空且存在 ipv4 时回退为 IP:127.0.0.1,DNS:localhost；存在 ipv6 时
    追加 IP:<bootServerIp>（去重、保持声明顺序），IPv6-only 不添加 127.0.0.1。
    """
    declared = cfg.spec.server_cert.san.strip()
    networking = cfg.spec.networking
    boot_ip = None
    if networking.ipv6 is not None:
        boot_ip = str(ipaddress.ip_address(networking.ipv6.boot_server_ip))
    if declared:
        entries = parse_san_entries(declared)
        if boot_ip is None or ("IP", boot_ip) in entries:
            return declared
        return f"{declared},IP:{boot_ip}"
    parts: list[str] = []
    if networking.ipv4 is not None:
        parts = ["IP:127.0.0.1", "DNS:localhost"]
    if boot_ip is not None:
        parts.append(f"IP:{boot_ip}")
    return ",".join(parts)


def load_config_file(path: str | Path) -> ControlPlaneConfiguration:
    """加载并校验指定文件；缺失/语法/校验失败抛 RuntimeError（启动即失败）。"""
    cfg_path = Path(path)
    if not cfg_path.is_file():
        raise RuntimeError(
            f"missing control plane configuration: {cfg_path} "
            "(copy control_plane/hexchora.yaml.example to control_plane/hexchora.yaml)")
    try:
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RuntimeError(f"invalid control plane configuration {cfg_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(
            f"invalid control plane configuration {cfg_path}: root must be a YAML mapping")
    try:
        return ControlPlaneConfiguration.model_validate(data)
    except ValidationError as exc:
        raise RuntimeError(f"invalid control plane configuration {cfg_path}: {exc}") from exc


def effective_config(cfg: ControlPlaneConfiguration) -> dict:
    """生效配置（默认值已注入；camelCase alias），供 config show/状态端点展示。"""
    return cfg.model_dump(by_alias=True, mode="json", exclude_none=True)


def config_hash(cfg: ControlPlaneConfiguration) -> str:
    """生效配置的规范化 SHA-256（排序键、紧凑 JSON；用于确认运行态加载了哪份声明）。"""
    payload = json.dumps(effective_config(cfg), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
