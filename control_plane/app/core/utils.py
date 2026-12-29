"""通用纯工具：命名规范化、时间、客户端地址、宽松解析、worker 台账纯函数。

不依赖任何业务状态（store/agents/devices/dnsmasq），可被任意模块引用。
"""

import datetime as _dt
import ipaddress
import os
import re
import secrets
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

from ..boot.dnsmasq import normalize_mac
from .netaddr import reserved_reason

# Worker 身份：12 位小写 hex，由控制面分配；人类可读信息只进 hostname。
WORKER_ID_RE = re.compile(r"^[0-9a-f]{12}$")
# 节点身份（agent_id）= 机器身份：12 位小写 hex（与盘 os_tag / Docker 容器短 ID 同构）。
# 人类可读信息只进 remark，不得占用身份字符集。
AGENT_ID_RE = re.compile(r"^[0-9a-f]{12}$")
HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
OS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
OS_VERSION_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
OS_TAG_RE = re.compile(r"^[0-9a-f]{12}$")
HEX_MAC_RE = re.compile(r"^[0-9a-f]{12}$")
# 节点 NQN 命名空间（spec.agent.nqnBase）：控制面不信任节点自报，建盘前按此校验
NQN_BASE_RE = re.compile(r"^nqn\.[0-9]{4}-[0-9]{2}\.[A-Za-z0-9][A-Za-z0-9.-]{0,222}$")


def align_owner(path: Path, ref: Path | None = None) -> None:
    """把文件属主对齐参考目录（缺省为所在目录）。

    容器以 root 写入宿主挂载的状态根时，目录属于操作员、新文件却归 root；
    不对齐会让宿主侧的备份/迁移无法读取。bind mount 的单文件（session.key 等）父目录
    是镜像内的 root 目录，必须显式传状态根作参考。同属主时不做任何事。
    """
    path = Path(path)
    anchor = Path(ref) if ref is not None else path.parent
    try:
        st = anchor.stat()
        current = path.stat()
        if current.st_uid == st.st_uid and current.st_gid == st.st_gid:
            return
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass


def align_tree(root: Path) -> None:
    """递归把状态树内的属主对齐根目录（容器启动时修正历史 root 属主）。"""
    root = Path(root)
    try:
        anchor = root.stat()
    except OSError:
        return
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            target = Path(dirpath) / name
            try:
                st = target.stat()
                if st.st_uid != anchor.st_uid or st.st_gid != anchor.st_gid:
                    os.chown(target, anchor.st_uid, anchor.st_gid)
            except OSError:
                pass


def canonical_id(value: str) -> str:
    worker_id = value.strip().lower()
    if not WORKER_ID_RE.match(worker_id):
        raise HTTPException(
            400,
            f"invalid worker_id: {value} (expected 12 lowercase hex characters)",
        )
    return worker_id


def canonical_agent_id(value: str) -> str:
    agent_id = value.strip()
    if not AGENT_ID_RE.match(agent_id):
        raise HTTPException(
            400,
            f"invalid agent id: {value} (expected 12 lowercase hex characters; "
            f"put human-readable labels in remark)",
        )
    return agent_id


def canonical_hostname(value: str) -> str:
    hostname = value.strip().lower()
    if not HOSTNAME_RE.match(hostname):
        raise HTTPException(400, f"invalid hostname: {value}")
    return hostname


def canonical_storager_ip(value: str | None) -> str | None:
    """数据面地址：合法 IP 或点分主机名；直接进 iPXE 启动脚本，拒绝其他字符。"""
    cleaned = (value or "").strip()
    if not cleaned:
        return None
    if "%" not in cleaned:
        try:
            addr = ipaddress.ip_address(cleaned)
        except ValueError:
            pass
        else:
            if (addr.version == 6 and addr.ipv4_mapped is not None) \
                    or reserved_reason(addr) is not None:
                raise HTTPException(400, f"invalid storager_ip: {value}")
            return str(addr)
    host = cleaned.lower()
    if len(host) <= 253 and all(HOSTNAME_RE.fullmatch(part) for part in host.split(".")):
        return host
    raise HTTPException(400, f"invalid storager_ip: {value}")


def canonical_os(value: str) -> str:
    os_name = value.strip().lower()
    if not OS_RE.match(os_name):
        raise HTTPException(400, f"invalid os: {value}")
    return os_name


def canonical_os_version(value: str) -> str:
    """系统版本归一：小写原样保留（备注性质，不设枚举）；空值 → ''（库表形态：无版本）。"""
    version = value.strip().lower()
    if not version:
        return ""
    if not OS_VERSION_RE.match(version):
        raise HTTPException(400, f"invalid os_version: {value}")
    return version


def canonical_os_tag(value: str) -> str:
    """盘标识（os_tag）：12 位十六进制随机串，盘级引用键（默认启动/删盘用）。"""
    tag = value.strip().lower()
    if not OS_TAG_RE.match(tag):
        raise HTTPException(400, f"invalid os_tag: {value}")
    return tag


def gen_os_tag() -> str:
    """随机盘标识：docker 容器 ID 短形式（12 hex），唯一性由随机性保证，碰撞重试即可。"""
    return secrets.token_hex(6)


def gen_worker_id() -> str:
    """控制面分配的 Worker 身份：12 位小写 hex，碰撞由调用方在台账内重试。"""
    return secrets.token_hex(6)


def canonical_mac(value: str) -> str:
    try:
        return normalize_mac(value)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def normalize_boot_mac(value: str) -> str | None:
    compact = value.strip().lower().replace(":", "").replace("-", "").replace(".", "")
    if not HEX_MAC_RE.match(compact):
        return None
    return ":".join(compact[i:i + 2] for i in range(0, 12, 2))


def client_host(request: Request) -> str:
    """管理操作客户端地址：控制面只经 nginx UDS 访问，socket 对端恒为 nginx，
    因此以 nginx 覆盖写入的 X-Real-IP 为准；缺失时回落 socket 对端（测试/直连）。"""
    return (request.headers.get("x-real-ip", "").strip()
            or (request.client.host if request.client else "unknown"))


def client_source(request: Request) -> str:
    """来源 IP：控制面只接受 nginx 的 unix socket 连接，TCP 对端恒为 nginx，
    因此以 nginx 覆盖写入的 X-Real-IP 为准；缺失时回落到 socket 对端（测试/直连）。"""
    return (request.headers.get("x-real-ip", "").strip()
            or (request.client.host if request.client else ""))


def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat()


def clean_str(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def parse_uint(value: str | None) -> int | None:
    """宽松整数解析：兼容 0x hex 与十进制（契约：服务端需同时兼容两种格式）；非法/空 → None。"""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        return int(cleaned, 0)
    except ValueError:
        return None


def worker_disks(record: dict[str, Any]) -> list[dict[str, Any]]:
    """读取 Worker 全部系统盘；兼容旧台账单盘字段 `disk`（自动回退）。"""
    disks = record.get("disks")
    if disks is not None:
        return disks
    legacy = record.get("disk")
    return [legacy] if legacy else []


def add_worker_disk(record: dict[str, Any], disk_record: dict[str, Any]) -> None:
    """写入新系统盘；旧台账若仍是单盘字段 `disk`，先并入 `disks` 完成迁移。
    只有一块盘时它就是默认启动盘（写 default_disk，无需再单独设置）。"""
    disks = record.get("disks")
    if disks is None:
        legacy = record.get("disk")
        disks = [legacy] if legacy else []
        record["disks"] = disks
        record.pop("disk", None)
    disks.append(disk_record)
    if len(disks) == 1 and disk_record.get("os_tag"):
        record["default_disk"] = str(disk_record["os_tag"])


def find_disk_by_os(record: dict[str, Any], os_name: str) -> dict[str, Any] | None:
    """按系统名查找系统盘（os 不区分大小写）；同 os 多版本并存后，仅精确到 os 维度。"""
    os_name = os_name.lower()
    for disk in worker_disks(record):
        if str(disk.get("os", "")).lower() == os_name:
            return disk
    return None


def find_disk_by_os_version(record: dict[str, Any], os_name: str, os_version: str) -> dict[str, Any] | None:
    """按 (os, os_version) 精确查重：同 worker 同系统同版本至多一块（版本空值 '' 也参与唯一键）。"""
    os_name = os_name.lower()
    os_version = os_version.lower()
    for disk in worker_disks(record):
        if str(disk.get("os", "")).lower() == os_name and str(disk.get("os_version", "")).lower() == os_version:
            return disk
    return None


def find_disk_by_tag(record: dict[str, Any], os_tag: str) -> dict[str, Any] | None:
    """按盘标识（os_tag）查找系统盘：盘级引用键（默认启动/删盘），标签唯一。"""
    os_tag = os_tag.lower()
    for disk in worker_disks(record):
        if str(disk.get("os_tag", "")).lower() == os_tag:
            return disk
    return None


def disk_label(disk: dict[str, Any]) -> str:
    """盘的人类可读标签：os[ os_version]（备注性质展示）。"""
    version = str(disk.get("os_version", "") or "").strip()
    return f"{disk.get('os', '')} {version}".strip() if version else str(disk.get("os", ""))


def default_disk_for(record: dict[str, Any]) -> dict[str, Any] | None:
    """默认启动盘：default_disk 指向具体盘（按 os_tag）；未设时取第一块盘。"""
    disks = worker_disks(record)
    if not disks:
        return None
    default_tag = str(record.get("default_disk", "")).lower()
    if default_tag:
        for disk in disks:
            if str(disk.get("os_tag", "")).lower() == default_tag:
                return disk
    return disks[0]


def ensure_hostname_not_in_workers(workers: dict[str, Any], hostname: str) -> None:
    for worker_id, record in workers.items():
        if record.get("hostname") == hostname:
            raise HTTPException(409, f"hostname already used by worker: {worker_id}")


def build_nqn(base_nqn: str, worker_id: str, suffix: str) -> str:
    """由节点 NQN 命名空间生成盘 NQN（盘标识权威，NVMe-oF 首选协议）：
    nqn.2026-12.com.hexchora:worker-01.ubuntu。
    IQN 不参与生成——NQN 不能用 IQN 定义，IQN 由盘 NQN 派生（nqn_to_iqn）。"""
    return f"{base_nqn.rstrip(':')}:{worker_id}.{suffix}".lower()


def nqn_to_iqn(nqn: str) -> str:
    """NVMe NQN → iSCSI IQN（同后缀前缀变换，派生方向：NQN 权威，IQN 自动生成）：
    nqn.2026-12.com.hexchora:worker-01.ubuntu → iqn.2026-12.com.hexchora:worker-01.ubuntu。
    iSCSI 数据面（stgt/lio target、iPXE base-iqn 变量）消费 IQN 形态。"""
    nqn = nqn.strip().lower()
    if nqn.startswith("iqn."):
        return nqn
    if nqn.startswith("nqn."):
        return "iqn." + nqn[4:]
    return "iqn." + nqn


def build_disk_filename(worker_id: str, os_name: str, os_tag: str) -> str:
    """系统盘文件名：worker_id.os.<os_tag>.img（os_tag = 盘级随机标识，数据面唯一键）。"""
    return f"{worker_id}.{os_name}.{os_tag}.img".lower()


def validate_disk(kind: str, name: str | None, size: str | None) -> None:
    if kind == "master" and not name:
        raise HTTPException(400, "disk.name is required when disk.type=master")
    if kind == "empty" and not size:
        raise HTTPException(400, "disk.size is required when disk.type=empty")


def disk_source(kind: str, name: str | None, size: str | None) -> dict[str, str]:
    if kind == "master":
        return {"type": kind, "name": name or ""}
    return {"type": kind, "size": size or ""}
