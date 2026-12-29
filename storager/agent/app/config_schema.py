"""节点声明式配置模型：唯一权威 schema（agent/nvmet-host 同构校验）。

nvmet-host 镜像无法复用本文件，镜像内保留同构副本（config.py）；
tests 中的 schema parity 用例锁定两侧 JSON Schema 与校验结果一致，修改本文件须同步该副本。

本模块只定义模型与校验，不读取环境；运行态单例在 config.py，
`python -m app.config_tool validate|show` 在组件镜像内复用同一模型。

校验语义：
- 未知字段拒绝（extra="forbid"）、默认值注入、apiVersion/kind 锁定；
- 节点身份不在声明里：它是节点状态，由 storager/state/agent.id 承载；
- diskDir 必须是宿主绝对路径；nqnBase 必须是合法 NQN 命名域；
- 容器内路径/监听/内部通讯地址属 compose 职责，不在声明中（出现即拒绝）。
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from pydantic import (BaseModel, ConfigDict, Field, ValidationError,
                      field_validator, model_validator)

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


def load_config_file(path: str | Path) -> NodeConfiguration:
    """加载并校验指定文件；缺失/语法/校验失败抛 RuntimeError（启动即失败）。"""
    cfg_path = Path(path)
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


def effective_config(cfg: NodeConfiguration) -> dict:
    """生效配置（默认值已注入；camelCase alias），供 config show 展示。"""
    return cfg.model_dump(by_alias=True, mode="json", exclude_none=True)
