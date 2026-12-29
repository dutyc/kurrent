"""nvmet-host 组件配置加载：与 storager-agent 同源。

读取同一份 storager/hexchora.yaml（节点级单文件权威配置），本组件消费
spec.controlPlane（enroll 入口）；spec.agent 块由 agent 组件消费，此处以
同构模型校验（不消费但节点级配置整体有效——extra="forbid" 语义两侧一致）。
节点身份不在声明里：由 storager/state/agent.id 承载（join 写入，两侧只读挂载）。

镜像构建上下文相互隔离（nvmet-host 镜像无法 COPY agent 代码），模型在此镜像内
保持同构；tests 中的 schema parity 用例锁定两侧 JSON Schema 与校验结果一致。

分层职责：监听地址/盘目录/pki/cp-ca 等部署细节与一次性引导凭据
（bootstrap token 文件）均属部署清单 compose 职责，以模块常量固化。

校验语义与 agent 侧一致：未知字段拒绝（extra="forbid"）、必填缺失报错、默认值注入、
apiVersion/kind 锁定、身份/路径/NQN 语义校验。
"""

import ipaddress
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from pydantic import (BaseModel, ConfigDict, Field, ValidationError,
                      field_validator, model_validator)

from .node_id import DEFAULT_NODE_ID_FILE, load_node_id

# compose 卷挂载路径（storager/hexchora.yaml → 容器内，只读）
DEFAULT_CONFIG_FILE = "/etc/hexchora/hexchora.yaml"

# ── 部署细节常量（docker-compose.yml 职责，不在 yml 声明）──
# 管理面只经共享卷 UDS 暴露（与 agent 同机固定拓扑）：无 TCP 监听，局域网不可达。
DEFAULT_HOST_SOCKET = "/run/hexchora/nvmet/nvmet-host.sock"
DEFAULT_HOST_DISK_DIR = "/srv/nvmet-disks"   # compose: 宿主盘目录 → 本路径（device_path 重拼前缀）
DEFAULT_PKI_DIR = "/etc/hexchora/pki"         # compose: ${HEXCHORA_NODE_STATE_DIR}/pki/nvmet-${HEXCHORA_AGENT_ID} → 本路径
DEFAULT_CP_CA = "/etc/hexchora/cp-ca.crt"     # compose: ${HEXCHORA_CP_CA_FILE} → 本路径:ro
DEFAULT_BOOTSTRAP_TOKEN_FILE = "/etc/hexchora/bootstrap/nvmet-host.token"  # nvmet-host 派生引导凭据（agent enroll 按能力
                                                                           # 签发并落盘；compose: ${HEXCHORA_NODE_STATE_DIR}/bootstrap → 本目录:ro）

CONFIG_API_VERSION = "hexchora.io/v1"
_NQN_BASE_RE = re.compile(r"^nqn\.[0-9]{4}-[0-9]{2}\.[A-Za-z0-9][A-Za-z0-9.-]{0,222}$")
_HOSTNAME_LABEL_RE = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOSTNAME_RE = re.compile(rf"^(?:{_HOSTNAME_LABEL_RE}\.)*{_HOSTNAME_LABEL_RE}\.?$")

BackendType = Literal["nvmet", "stgt", "lio"]


def _parse_data_plane_ip(
    value: str, field: str = "storagerIp",
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """校验节点数据面/上报地址字面量（拒绝 zone id、mapped 与保留地址）。"""
    raw = value.strip()
    if "%" in raw:
        raise ValueError(f"{field} must not include a zone id")
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        raise ValueError(
            f"{field} must be an IPv4 or IPv6 address literal, e.g. 192.168.1.10",
        ) from None
    if addr.version == 6 and addr.ipv4_mapped is not None:
        raise ValueError(f"{field} must not be an IPv4-mapped IPv6 address")
    if addr.is_loopback:
        raise ValueError(f"{field} must not be the loopback address")
    if addr.is_unspecified:
        raise ValueError(f"{field} must not be the unspecified address")
    if addr.is_link_local:
        raise ValueError(f"{field} must not be a link-local address")
    if addr.is_multicast:
        raise ValueError(f"{field} must not be a multicast address")
    return addr


def _check_url(value: str, field: str) -> str:
    """校验绝对 http(s) URL：必须有主机；拒绝 userinfo/query/fragment/空端口/非法主机名/zone/mapped。"""
    if any(ch.isspace() or ord(ch) < 0x20 for ch in value):
        raise ValueError(f"{field} must not contain whitespace")
    try:
        parsed = urlparse(value)
    except ValueError:
        raise ValueError(
            f"{field} must be an http(s) URL with a host; IPv6 hosts must be bracketed, "
            "e.g. https://[fd00:80::2]") from None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"{field} must be an http(s) URL with a host, e.g. https://192.168.1.10")
    netloc = parsed.netloc
    if "@" in netloc or parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field} must not include userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{field} must not contain a query string or fragment")
    bracketed = netloc.startswith("[")
    if bracketed:
        end = netloc.find("]")
        if end < 0:
            raise ValueError(f"{field} must use a bracketed IPv6 host literal")
        host = netloc[1:end]
        suffix = netloc[end + 1:]
        if suffix and not suffix.startswith(":"):
            raise ValueError(f"{field} must use a bracketed IPv6 host literal")
        if suffix == ":":
            raise ValueError(f"{field} has an invalid port: ''")
        port_text = suffix[1:] if suffix else ""
        if "%" in host:
            raise ValueError(f"{field} must not include a zone id")
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            raise ValueError(f"{field} must use a bracketed IPv6 host literal") from None
        if addr.version != 6:
            raise ValueError(f"{field} must use a bracketed IPv6 host literal")
        if addr.ipv4_mapped is not None:
            raise ValueError(f"{field} must not use an IPv4-mapped IPv6 address")
    else:
        if "[" in netloc or "]" in netloc:
            raise ValueError(f"{field} must use a bracketed IPv6 host literal")
        if netloc.count(":") > 1:
            raise ValueError(
                f"{field} must bracket IPv6 host literals, e.g. https://[fd00:80::2]")
        host_text, sep, port_text = netloc.partition(":")
        if sep and not port_text:
            raise ValueError(f"{field} has an invalid port: ''")
        if not host_text:
            raise ValueError(
                f"{field} must be an http(s) URL with a host, e.g. https://192.168.1.10")
        if "%" in host_text:
            raise ValueError(f"{field} must not include a zone id")
        try:
            addr = ipaddress.ip_address(host_text)
        except ValueError:
            if not _HOSTNAME_RE.fullmatch(host_text) or len(host_text.rstrip(".")) > 253:
                raise ValueError(f"{field} has an invalid host: {host_text}") from None
        else:
            if addr.version == 6:
                raise ValueError(
                    f"{field} must bracket IPv6 host literals, e.g. https://[fd00:80::2]")
            if addr.is_unspecified or addr.is_multicast:
                raise ValueError(f"{field} host must not be the unspecified or multicast address")
    if port_text:
        if not port_text.isascii() or not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise ValueError(f"{field} has an invalid port")
    return value


class AgentSpec(BaseModel):
    """spec.agent：数据面服务配置（后端/存储路径/命名空间/上报地址）。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    backend: BackendType = Field("nvmet", alias="backend")
    advertise_url: str = Field("", alias="advertiseUrl", max_length=2048)
    storager_ip: str = Field("", alias="storagerIp", max_length=64)
    disk_dir: str = Field(alias="diskDir", min_length=1, max_length=4096)
    nqn_base: str = Field(alias="nqnBase", min_length=1, max_length=256)

    @field_validator("advertise_url")
    @classmethod
    def _check_advertise_url(cls, value: str) -> str:
        value = value.strip()
        return value if not value else _check_url(value, "advertiseUrl")

    @field_validator("storager_ip")
    @classmethod
    def _check_storager_ip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return value
        _parse_data_plane_ip(value, "storagerIp")
        return value

    @model_validator(mode="after")
    def _check_backend_address(self) -> "AgentSpec":
        if self.backend == "nvmet" and not self.storager_ip:
            raise ValueError("storagerIp is required when backend is nvmet")
        return self

    @field_validator("disk_dir")
    @classmethod
    def _check_disk_dir(cls, value: str) -> str:
        value = value.strip()
        if not Path(value).is_absolute():
            raise ValueError("diskDir must be an absolute host path, e.g. /data/storager_img")
        if "\x00" in value or "\n" in value:
            raise ValueError("diskDir must not contain control characters")
        return value

    @field_validator("nqn_base")
    @classmethod
    def _check_nqn_base(cls, value: str) -> str:
        value = value.strip()
        if not _NQN_BASE_RE.fullmatch(value):
            raise ValueError(
                "nqnBase must look like nqn.<yyyy-mm>.<reverse-domain>, e.g. nqn.2026-12.com.hexchora")
        return value


class ControlPlaneSpec(BaseModel):
    """spec.controlPlane：控制面入口（enroll/renew 的 mTLS 连接目标）。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    url: str = Field(alias="url", min_length=1, max_length=2048)

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return _check_url(value.strip(), "url")


class NodeSpec(BaseModel):
    """spec：agent / controlPlane 子块（一次性 token 在独立凭据文件）。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    agent: AgentSpec
    control_plane: ControlPlaneSpec = Field(alias="controlPlane")


class NodeConfiguration(BaseModel):
    """节点级配置根（apiVersion/kind/spec）。"""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    api_version: Literal["hexchora.io/v1"] = Field(CONFIG_API_VERSION, alias="apiVersion")
    kind: Literal["NodeConfiguration"] = "NodeConfiguration"
    spec: NodeSpec


def load_config(path: str | None = None) -> NodeConfiguration:
    """加载并校验节点配置；文件缺失/校验失败抛错阻断启动（启动即失败）。"""
    cfg_path = Path(path or os.environ.get("HEXCHORA_CONFIG_FILE") or DEFAULT_CONFIG_FILE)
    if not cfg_path.is_file():
        raise RuntimeError(
            f"missing node configuration: {cfg_path} "
            "(run 'hexchora join' to generate storager/hexchora.yaml)")
    try:
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RuntimeError(f"invalid node configuration {cfg_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(
            f"invalid node configuration {cfg_path}: root must be a YAML mapping")
    try:
        return NodeConfiguration.model_validate(data)
    except ValidationError as exc:
        raise RuntimeError(f"invalid node configuration {cfg_path}: {exc}") from exc


# 模块级单例：import app.config 即加载（main.py / pki_client.py 共同消费）
CONFIG = load_config()
NODE_ID = load_node_id()
