"""nvmet 宿主管理服务（NVMe-oF 存储接入 C4：宿主原生 nvmet + Agent HTTP 调用）。

运行形态：容器 `hexchora-nvmet-host`（`storager/nvmeof/docker-compose.yml`）——host 网络模式，
管理面只监听共享卷 UDS（`config.DEFAULT_HOST_SOCKET`，无 TCP 面），提供 mTLS（nodes CA，与 agent 同构：派生
bootstrap token 引导 + 证书轮换 + 客户端证书鉴权；token 绑 agent_id、TTL 内可复用）；因 Ubuntu
docker-default AppArmor 会拒绝 configfs 写入，容器需豁免 AppArmor（见 nvmet-host README）。
直接操作内核 configfs（/sys/kernel/config/nvmet）——subsystem/namespace/port/hosts(dhchap_key)。
数据面默认端口：NVMe/TCP TLS 1.3（默认 4421，`addr_tsas=tls1.3`，内核同时把 `treq` 置
required）——默认全链路加密，固件段（iPXE sanboot）与内核段（GRUB 之后）共用本口；
该端口受保护并由启动流程确保；监听地址族由节点声明 `spec.agent.storagerIp` 决定
（IPv4 → `ipv4`/`0.0.0.0`，IPv6 → `ipv6`/`::`）。附加端口经 API 创建，同样强制 TLS 1.3 且拒绝明文。
历史明文口（4420）已撤除，升级时由启动清理收敛。
TLS 端不需要 configfs 侧密钥配置，只需把 psk key 注入内核全局 `.nvme` keyring（见 NvmePskKeyring）。
Agent 是唯一调用方（持有 nodes CA 签发的 client cert，经共享卷 UDS 访问）。
盘文件的创建/管理归 Agent（本服务不建盘、不删盘），但**必须能看见同一份盘目录**——
configfs 的 device_path 由写入进程（本容器）所在挂载命名空间解析，故 compose 把宿主盘目录
挂到 `/srv/nvmet-disks`，device_path 按该前缀重拼（`config.DEFAULT_HOST_DISK_DIR`）。
契约：.local/blueprint/nvmeof-credential-design.md 第 6 节。

configfs 语义要点（Linux v7.x nvmet）：
- host 条目是全局的：mkdir 顶层 hosts/<HOSTNQN>（默认 SHA256）；DH-HMAC-CHAP 认证 =
  hosts/<HOSTNQN>/dhchap_key 写 DHHC-1 明文（固件契约格式），写 key 即启用认证（无独立 control 属性）
- attr_allow_any_host=0（严格）：host 准入 = 在 subsystems/<NQN>/allowed_hosts/ 下 symlink
  挂载全局 hosts/<HOSTNQN>（target 必须是 nvmet_host_type，否则 EINVAL）；
  symlink 目标由内核按进程 cwd 解析，须用绝对路径
- 删除子系统前须先摘除 port 挂载（symlink），否则 EBUSY
- 全局 hosts/<hostnqn> 被多个子系统 allowed_hosts 引用时 rmdir 返回 EBUSY（实测）；
  回收仅在无引用者时执行（_gc_host）——多盘同 worker 逐个摘链接的中间态须保留条目
"""

import ctypes
import errno
import ipaddress
import logging
import os
import re
import stat
import struct
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, model_validator

from .config import (  # noqa: E402
    CONFIG, DEFAULT_BOOTSTRAP_TOKEN_FILE, DEFAULT_HOST_DISK_DIR,
    DEFAULT_HOST_SOCKET, DEFAULT_PKI_DIR, NODE_ID, _parse_data_plane_ip,
)
from .pki_client import build_client, ensure_pki
from .ownership import align_tree
from . import security

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def _derive_data_plane_addr(storager_ip: str) -> tuple[str, str]:
    """由节点 storagerIp 推导受保护数据面端口的地址族与通配监听地址（单族，fail-closed）。"""
    raw = (storager_ip or "").strip() if isinstance(storager_ip, str) else ""
    if not raw:
        raise RuntimeError(
            "invalid node configuration: spec.agent.storagerIp is required "
            "to derive the data-plane listen address")
    try:
        ip = _parse_data_plane_ip(raw, "spec.agent.storagerIp")
    except ValueError as exc:
        raise RuntimeError(f"invalid node configuration: {exc}") from None
    return ("ipv6", "::") if ip.version == 6 else ("ipv4", "0.0.0.0")


# 数据面地址族由 storagerIp 决定（单族）：缺失/非法在启动阶段阻断，不回退 IPv4
TLS_ADRFAM, TLS_TRADDR = _derive_data_plane_addr(CONFIG.spec.agent.storager_ip)

# 组件 PKI 引导/轮换：证书未就绪抛错阻断启动（与 storager-agent 同语义）
ensure_pki()
for _mount in (DEFAULT_PKI_DIR, Path(DEFAULT_BOOTSTRAP_TOKEN_FILE).parent):
    align_tree(_mount)

log = logging.getLogger("nvmet-host")

CONFIGFS_NVMET = os.getenv("NVMET_CONFIGFS", "/sys/kernel/config/nvmet")
# 默认数据面端口（受保护）：NVMe/TCP TLS 1.3。默认全链路加密——固件段与内核段共用本口；
# 附加端口可经 API 创建。空字符串 = 关闭数据面（联调用；控制面会因端口未就绪拒绝引导）。
TLS_PORT_ID = os.getenv("NVMET_TLS_PORT_ID", "2")
TLS_TRSVCID = os.getenv("NVMET_TLS_TRSVCID", "4421")
# 历史明文口（4420）：不再创建、不再挂载；启动时清理残留（拆除挂载并删口），仅作迁移用。
LEGACY_PLAIN_PORT_ID = os.getenv("NVMET_PLAIN_PORT_ID", "1")
LEGACY_PLAIN_TRSVCID = os.getenv("NVMET_PLAIN_TRSVCID", "4420")
KEYS_FILE = os.getenv("NVMET_KEYS_FILE", "/proc/keys")
# 容器内磁盘目录：configfs 的 device_path 由写入进程（本容器）所在挂载命名空间解析，
# 必须指向本容器可见路径；Agent 传入的 backing 是其容器内路径（如 /home/iscsi_img/xxx.img），
# 本服务按 basename 重拼到 DEFAULT_HOST_DISK_DIR（compose 挂载目标，部署清单职责）。
HOST_DISK_DIR = DEFAULT_HOST_DISK_DIR


class InvalidInput(ValueError):
    """标识/路径/参数未通过白名单校验（路由层映射 400）。"""


class NotFound(ValueError):
    """目标资源不存在（路由层映射 404）。"""


class Conflict(ValueError):
    """资源状态冲突（已存在/受保护/仍被引用，路由层映射 409）。"""


class OperationError(RuntimeError):
    """内核/configfs 操作失败（路由层映射 500）。"""


_SAFE_NQN_RE = re.compile(r"^nqn\.[a-z0-9._:-]+$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._:-]*$")
_SAFE_PORT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _safe_nqn(value: str, field: str = "nqn") -> str:
    """NQN 白名单：不允许路径分隔符、`..`、空字节；configfs 路径拼接与 keyring identity 共用。"""
    v = (value or "").strip().lower()
    if (not v or len(v) > 300 or "/" in v or "\\" in v or ".." in v
            or "\x00" in v or not _SAFE_NQN_RE.fullmatch(v)):
        raise InvalidInput(f"invalid {field}")
    return v


def _safe_name(value: str, field: str) -> str:
    v = (value or "").strip()
    if (not v or len(v) > 255 or v in (".", "..") or ".." in v
            or "/" in v or "\\" in v or "\x00" in v
            or not _SAFE_NAME_RE.fullmatch(v)):
        raise InvalidInput(f"invalid {field}")
    return v


def _safe_port_id(value: str) -> str:
    v = (value or "").strip() if isinstance(value, str) else ""
    if (not v or len(v) > 64 or v in (".", "..") or ".." in v
            or "/" in v or "\\" in v or "\x00" in v
            or not _SAFE_PORT_ID_RE.fullmatch(v)):
        raise InvalidInput("invalid port_id")
    return v


def _safe_trsvcid(value: Any) -> str:
    if isinstance(value, bool):
        raise InvalidInput("invalid trsvcid")
    if isinstance(value, int):
        v = str(value)
    elif isinstance(value, str):
        v = value.strip()
    else:
        raise InvalidInput("invalid trsvcid")
    if not v.isdigit() or len(v) > 5 or not (1 <= int(v) <= 65535):
        raise InvalidInput("invalid trsvcid")
    return v


def _safe_addr(adrfam: str, traddr: str) -> tuple[str, str]:
    fam = (adrfam or "").strip().lower() if isinstance(adrfam, str) else ""
    addr = (traddr or "").strip() if isinstance(traddr, str) else ""
    if fam not in ("ipv4", "ipv6"):
        raise InvalidInput("invalid adrfam")
    if "%" in addr:
        raise InvalidInput("invalid traddr")
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        raise InvalidInput("invalid traddr") from None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        raise InvalidInput("invalid traddr")
    if (fam == "ipv4" and ip.version != 4) or (fam == "ipv6" and ip.version != 6):
        raise InvalidInput("traddr does not match adrfam")
    return fam, str(ip)


def _safe_nsid(value: Any, field: str = "nsid") -> int:
    if isinstance(value, bool):
        raise InvalidInput(f"invalid {field}")
    if isinstance(value, int):
        n = value
    elif isinstance(value, str):
        s = value.strip()
        if not s.isdigit():
            raise InvalidInput(f"invalid {field}")
        n = int(s)
    else:
        raise InvalidInput(f"invalid {field}")
    if n <= 0 or n > 0xFFFFFFFF:
        raise InvalidInput(f"invalid {field}")
    return n


def _safe_secret(value: str) -> str:
    v = value if isinstance(value, str) else ""
    if (not v or not v.strip() or len(v) > 4096
            or "\x00" in v or "\r" in v or "\n" in v):
        raise InvalidInput("invalid secret")
    return v


def _host_disk_path(backing: str) -> str:
    """Agent 容器内 backing 路径 → 本容器盘目录路径（按 basename 重拼 + realpath 限定在根内）。"""
    raw = (backing or "").strip()
    if not raw or "\x00" in raw or ".." in raw.split("/") or not os.path.isabs(raw):
        raise InvalidInput("invalid backing")
    name = _safe_name(os.path.basename(raw), "backing")
    root = os.path.realpath(HOST_DISK_DIR)
    path = os.path.realpath(os.path.join(root, name))
    if not path.startswith(root + os.sep):
        raise InvalidInput("backing escapes disk directory")
    return path


def _gpt_layout(path: str) -> str:
    """GPT 扇区布局：'4k' | '512' | 'none'（判据与 Agent 的 disk_gpt_layout 一致）。"""
    try:
        with open(path, "rb") as f:
            for offset, layout in ((4096, "4k"), (512, "512")):
                f.seek(offset)
                if f.read(8) == b"EFI PART":
                    return layout
    except OSError:
        return "none"
    return "none"


# ===================== TLS-PSK 目标端供给（内核全局 .nvme keyring） =====================


class NvmePskKeyring:
    """把 TLS-PSK 注入内核全局 `.nvme` keyring（目标端供给）。

    机制（v7.0 内核 + ktls-utils >= 1.5.0 实测，见 .local/blueprint/nvme-tcp-tls-in-kernel.md §5）：
    - nvmet 建 port 时即取该 keyring（`port->keyring`），所以目标端**无需任何 configfs 配置**，
      只要把 psk key 放进去；tlshd 握手时用 ClientHello 里的 identity 在 keyring 里搜同名 key。
    - 一条 psk key：**description == PSK identity**，**payload == PSK 字节**（两端共用同一条）。
    - identity = `NVMe0R01 <hostnqn> <subsysnqn>`：ver 0 不带 digest，内核按**前缀**匹配，
      省掉 digest 计算（发起端用同一条，见 initramfs-nvmeof）。
    - `.nvme` 是**独立 keyring、不挂任何 session**（按名字搜不到），只能读 /proc/keys 取 serial；
      `add_key`/`keyctl` 无 libkeyutils 也可，直接内核 syscall。

    容器前置（compose 的 `security_opt`，缺一即静默失败，故列明）：
    - `seccomp=unconfined`：Docker 默认 seccomp 拒 `add_key`/`keyctl`（EPERM）。
    - `systempaths=unconfined`：`/proc/keys` 被默认 MaskedPaths 屏蔽成 /dev/null（0 字节省略报错）。
    """

    _SYS_ADD_KEY = 248  # x86_64
    _SYS_KEYCTL = 250
    _KEYCTL_DESCRIBE = 6
    _KEYCTL_UNLINK = 9
    _KEYCTL_READ = 11
    _KEY_TYPE = "psk"

    def __init__(self, keys_file: str = KEYS_FILE, keyring_name: str = ".nvme"):
        self.keys_file = keys_file
        self.keyring_name = keyring_name
        self._libc = ctypes.CDLL(None, use_errno=True)

    @staticmethod
    def identity(hostnqn: str, subsysnqn: str) -> str:
        return f"NVMe0R01 {hostnqn} {subsysnqn}"

    def _entries(self) -> list[tuple[int, str, str]]:
        """解析 /proc/keys → [(serial, type, description)]。

        行格式：`<serial> <flags> <usage> perm <perms> <uid> <gid> <type> <desc>[: <n>]`；
        description 可含空格（NQN），故前 8 列用正则切，尾部 `: <n>`（keyring 为 key 数、
        其他类型为 datalen）单独剥离。

        空 keyring 的尾部是 `: empty` 而非数字（如 `.nvme: empty`）——必须一并剥离，
        否则 host 重启后 `.nvme` 被 nvme-keyring 重建为空时 keyring_serial() 会找不到它，
        `PUT /subsystems/{nqn}/tls` 恒定 500，reconcile 再也无法把 PSK 注回去。"""
        out: list[tuple[int, str, str]] = []
        with open(self.keys_file, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(
                    r"^([0-9a-f]+)\s+\S+\s+\d+\s+perm\s+\S+\s+\d+\s+\d+\s+(\S+)\s+(.*)$",
                    line.rstrip("\n"),
                )
                if m:
                    out.append((int(m.group(1), 16), m.group(2),
                                re.sub(r": (?:\d+|empty)$", "", m.group(3))))
        return out

    def keyring_serial(self) -> int:
        for serial, ktype, desc in self._entries():
            if ktype == "keyring" and desc == self.keyring_name:
                return serial
        raise RuntimeError(
            f"kernel keyring '{self.keyring_name}' not found in {self.keys_file}"
            " (the host needs the nvme-keyring module, loaded automatically with nvmet-tcp; "
            "the container needs security_opt systempaths=unconfined to read /proc/keys)")

    def _linked_serials(self, keyring: int) -> list[int]:
        """KEYCTL_READ 一个 keyring → 其中挂载的 key serial（每项 4 字节小端）。

        判定「key 是否真在 .nvme 里」只能靠它：/proc/keys 列出的是**进程可见的所有
        key**（含其它 keyring 里的同名条目），按它找 key 会命中不在 .nvme 的条目，
        UNLINK 得 ENOENT（实测）；而 TLS 查找只认 .nvme，故淘汰也必须只认 .nvme。"""
        buf = ctypes.create_string_buffer(4096)
        ctypes.set_errno(0)
        n = self._libc.syscall(self._SYS_KEYCTL, self._KEYCTL_READ, keyring, buf, len(buf))
        if n < 0:
            err = ctypes.get_errno()
            raise OSError(err, f"keyctl(READ keyring) failed: {os.strerror(err)}")
        return [struct.unpack("<i", buf.raw[i:i + 4])[0] for i in range(0, n, 4)]

    def _describe(self, serial: int) -> str | None:
        """KEYCTL_DESCRIBE 一条 key → description；失败（含 psk 不允许读）→ None。

        /proc/keys 是每进程可见视图；长跑服务看不到旧进程写入的 key，必须用 DESCRIBE
        枚举 .nvme 内 linked key，否则 unlink 漏删、add_key 复用旧 key。"""
        buf = ctypes.create_string_buffer(4096)
        ctypes.set_errno(0)
        n = self._libc.syscall(self._SYS_KEYCTL, self._KEYCTL_DESCRIBE, serial, buf, len(buf))
        if n < 0:
            return None
        raw = buf.raw[:n].split(b"\x00", 1)[0].decode("utf-8", "replace")
        parts = raw.split(";", 4)
        return parts[4] if len(parts) == 5 else None

    def _key_serials(self, identity: str) -> list[int]:
        """.nvme 里 description == identity 的全部 key serial（历史重复可能不止一条）。"""
        desc = {s: d for s, ktype, d in self._entries() if ktype == self._KEY_TYPE}
        return [s for s in self._linked_serials(self.keyring_serial())
                if (self._describe(s) or desc.get(s)) == identity]

    def key_status(self, hostnqn: str, subsysnqn: str) -> dict:
        """目标端 key 是否在位（只读）：供 Agent/控制面判断轮换或重启后是否需要重推。"""
        serials = self._key_serials(self.identity(hostnqn, subsysnqn))
        return {"present": bool(serials), "serials": serials}

    def delete_keys_for_subsystem(self, subsysnqn: str) -> list[str]:
        """删除 .nvme 中属于某子系统的全部 psk key，返回被清理的 hostnqn。

        删除子系统时 hostnqn 集合可能已不可从 configfs 还原（allowed_hosts 先被摘除），
        因此按 identity 第三段反查，而不是依赖调用方逐个提供 hostnqn。"""
        keyring = self.keyring_serial()
        removed: list[str] = []
        for serial in self._linked_serials(keyring):
            desc = self._describe(serial)
            if not desc:
                continue
            parts = desc.split()
            if len(parts) == 3 and parts[0] == "NVMe0R01" and parts[2] == subsysnqn:
                self._unlink(serial, keyring)
                removed.append(parts[1])
        return removed

    def set_key(self, hostnqn: str, subsysnqn: str, psk: bytes) -> int:
        """写入/更新 psk key（幂等），返回 key serial。

        psk key 的 possessor 权限不含 Write，`add_key` 无法就地更新同名 key（实测每次
        都新建一条），故须先摘除 .nvme 里同 identity 的旧 key 再新增——一条 identity
        只留一条，否则内核查找结果不确定。"""
        if not psk:
            raise ValueError("empty PSK")
        identity = self.identity(hostnqn, subsysnqn)
        kr = self.keyring_serial()
        for old in self._key_serials(identity):
            self._unlink(old, kr)
        ctypes.set_errno(0)
        serial = self._libc.syscall(self._SYS_ADD_KEY, self._KEY_TYPE.encode(),
                                    identity.encode(), psk, len(psk), kr)
        if serial < 0:
            err = ctypes.get_errno()
            raise OSError(err, f"add_key({self._KEY_TYPE}) failed: {os.strerror(err)}")
        return int(serial)

    def delete_key(self, hostnqn: str, subsysnqn: str) -> bool:
        """删除 .nvme 里该 identity 的 psk key；无则返回 False。"""
        identity = self.identity(hostnqn, subsysnqn)
        kr = self.keyring_serial()
        serials = self._key_serials(identity)
        for serial in serials:
            self._unlink(serial, kr)
        return bool(serials)

    def _unlink(self, serial: int, keyring: int) -> None:
        ctypes.set_errno(0)
        if self._libc.syscall(self._SYS_KEYCTL, self._KEYCTL_UNLINK, serial, keyring) < 0:
            err = ctypes.get_errno()
            if err in (errno.ENOENT, errno.ENOKEY):
                return  # 并发下已被摘除：语义即「确保不在」，视为成功
            raise OSError(err, f"keyctl(UNLINK) failed: {os.strerror(err)}")


# ============================ configfs 操作封装 ============================


class NvmetManager:
    """configfs nvmet 操作：全部路径基于 self.root（默认 /sys/kernel/config/nvmet），
    测试可注入临时目录模拟 configfs 布局。"""

    def __init__(self, root: str = CONFIGFS_NVMET, tls_port_id: str = TLS_PORT_ID,
                 tls_trsvcid: str = TLS_TRSVCID,
                 tls_adrfam: str = "ipv4", tls_traddr: str = "0.0.0.0",
                 legacy_plain_port_id: str = LEGACY_PLAIN_PORT_ID,
                 legacy_plain_trsvcid: str = LEGACY_PLAIN_TRSVCID,
                 keyring: "NvmePskKeyring | None" = None):
        self.root = root
        self.tls_port_id = tls_port_id
        self.tls_trsvcid = tls_trsvcid
        self.tls_adrfam, self.tls_traddr = _safe_addr(tls_adrfam, tls_traddr)
        self.legacy_plain_port_id = legacy_plain_port_id
        self.legacy_plain_trsvcid = legacy_plain_trsvcid
        self.keyring = keyring if keyring is not None else NvmePskKeyring()
        # 默认数据面端口是否就绪：由 ensure_tls_port() 置位（失败则不置位，
        # /capabilities 如实报 false，控制面据此拒绝引导）
        self.tls_ready = False

    @property
    def tls_enabled(self) -> bool:
        return bool(self.tls_port_id)

    def ready(self) -> bool:
        return os.path.isdir(os.path.join(self.root, "subsystems"))

    def exists(self, nqn: str) -> bool:
        return os.path.isdir(self._sub_path(nqn))

    # ---------------------------- 路径与校验 ----------------------------

    def _sub_path(self, nqn: str) -> str:
        base = os.path.join(self.root, "subsystems")
        path = os.path.join(base, _safe_nqn(nqn))
        if not path.startswith(base + os.sep):
            raise InvalidInput("invalid nqn")
        return path

    def _port_path(self, port_id: str) -> str:
        base = os.path.join(self.root, "ports")
        pid = _safe_port_id(port_id)
        path = os.path.join(base, pid)
        if not path.startswith(base + os.sep):
            raise InvalidInput("invalid port_id")
        return path

    def _namespace_path(self, sub: str, nsid: int | str) -> tuple[int, str]:
        n = _safe_nsid(nsid)
        base = os.path.join(sub, "namespaces")
        path = os.path.join(base, str(n))
        if not path.startswith(base + os.sep):
            raise InvalidInput("invalid nsid")
        return n, path

    # ------------------------------ 端口 ------------------------------

    def _read_port_attrs(self, port_id: str) -> dict[str, str]:
        port = self._port_path(port_id)
        return {
            "trtype": self._read(os.path.join(port, "addr_trtype")) or "",
            "adrfam": self._read(os.path.join(port, "addr_adrfam")) or "",
            "traddr": self._read(os.path.join(port, "addr_traddr")) or "",
            "trsvcid": self._read(os.path.join(port, "addr_trsvcid")) or "",
            "tsas": self._read(os.path.join(port, "addr_tsas")) or "",
        }

    @staticmethod
    def _port_ready(attrs: dict[str, str]) -> bool:
        return (attrs["trtype"] == "tcp" and attrs["tsas"] == "tls1.3"
                and bool(attrs["adrfam"]) and bool(attrs["traddr"])
                and bool(attrs["trsvcid"]))

    def _port_subsystems(self, port_id: str) -> list[str]:
        base = os.path.join(self._port_path(port_id), "subsystems")
        if not os.path.isdir(base):
            return []
        return sorted(name for name in os.listdir(base)
                      if os.path.islink(os.path.join(base, name)))

    def _port_summary(self, port_id: str) -> dict[str, Any]:
        attrs = self._read_port_attrs(port_id)
        return {
            "port_id": port_id,
            "trtype": attrs["trtype"],
            "adrfam": attrs["adrfam"],
            "traddr": attrs["traddr"],
            "trsvcid": attrs["trsvcid"],
            "tsas": attrs["tsas"] or "none",
            "ready": self._port_ready(attrs),
            "protected": bool(self.tls_port_id and port_id == self.tls_port_id),
            "subsystems": self._port_subsystems(port_id),
        }

    def _configure_tls_port(self, port_id: str, trsvcid: str, traddr: str,
                            adrfam: str) -> dict[str, str]:
        """写入 TLS 1.3 TCP 端口属性；失败时清理端口目录，避免留下无 tsas 的明文入口。"""
        port = self._port_path(port_id)
        os.makedirs(port, exist_ok=True)
        try:
            self._write(port, "addr_trsvcid", trsvcid)
            self._write(port, "addr_traddr", traddr)
            self._write(port, "addr_adrfam", adrfam)
            self._write(port, "addr_trtype", "tcp")
            self._write(port, "addr_tsas", "tls1.3")
        except Exception:
            self._remove_dir_best_effort(port)
            raise
        return self._read_port_attrs(port_id)

    def create_port(self, port_id: str, trsvcid: str, traddr: str | None = None,
                    adrfam: str = "ipv4") -> dict[str, Any]:
        """创建附加 TLS 1.3 TCP 端口（同属性幂等，不同属性 409，默认端口受保护）。"""
        pid = _safe_port_id(port_id)
        if self.tls_port_id and pid == self.tls_port_id:
            raise Conflict(f"port {pid} is the protected data-plane port")
        trsvcid = _safe_trsvcid(trsvcid)
        fam = adrfam.strip().lower() if isinstance(adrfam, str) else ""
        if not (traddr or "").strip():
            if fam == "ipv4":
                traddr = "0.0.0.0"
            elif fam == "ipv6":
                traddr = "::"
        adrfam, traddr = _safe_addr(adrfam, traddr)
        desired = {"trtype": "tcp", "adrfam": adrfam, "traddr": traddr,
                   "trsvcid": trsvcid, "tsas": "tls1.3"}
        port = self._port_path(pid)
        already = False
        if os.path.isdir(port):
            actual = self._read_port_attrs(pid)
            if any(actual.values()):
                if actual != desired:
                    raise Conflict(f"port {pid} exists with different attributes")
                already = True
            else:
                self._configure_tls_port(pid, trsvcid, traddr, adrfam)
        else:
            self._configure_tls_port(pid, trsvcid, traddr, adrfam)
        return {**self._port_summary(pid), "already_configured": already}

    def delete_port(self, port_id: str) -> str:
        """删除附加端口；默认端口受保护，仍有子系统挂载时拒绝（409）。"""
        pid = _safe_port_id(port_id)
        if self.tls_port_id and pid == self.tls_port_id:
            raise Conflict(f"port {pid} is the protected data-plane port")
        port = self._port_path(pid)
        if not os.path.isdir(port):
            raise NotFound(f"port not found: {pid}")
        subs = os.path.join(port, "subsystems")
        if os.path.isdir(subs) and os.listdir(subs):
            raise Conflict(f"port {pid} still has attached subsystems")
        self._remove_dir_required(port, f"port {pid}")
        return pid

    def _remove_dir_best_effort(self, path: str) -> None:
        try:
            os.rmdir(path)
        except OSError as exc:
            log.warning("failed to remove incomplete configfs directory %s: %s",
                        path, exc)

    def _remove_dir_required(self, path: str, what: str) -> None:
        if os.path.isdir(path):
            try:
                os.rmdir(path)
            except OSError as exc:
                raise OperationError(f"failed to remove {what}: {exc}") from exc
        if os.path.exists(path):
            raise OperationError(f"failed to remove {what}")

    def _replace_protected_port(self, pid: str, trsvcid: str, traddr: str,
                                adrfam: str) -> None:
        """拆除属性不符的受保护端口及其挂载，重建 TLS 1.3 口并恢复挂载。"""
        port = self._port_path(pid)
        subs = self._port_subsystems(pid)
        for nqn in subs:
            link = os.path.join(port, "subsystems", nqn)
            if os.path.islink(link):
                os.unlink(link)
        self._remove_dir_required(port, f"protected port {pid}")
        self._configure_tls_port(pid, trsvcid, traddr, adrfam)
        for nqn in subs:
            if os.path.isdir(self._sub_path(nqn)):
                self.attach_port(nqn, pid)

    def ensure_tls_port(self) -> dict[str, Any]:
        """创建/确认默认数据面端口（NVMe/TCP TLS 1.3）并置位 tls_ready。

        未配置（空 port id）时为 no-op 且不置位——控制面据此拒绝引导。
        属性不符（例如无 tsas 的明文口）时拆除旧挂载与端口并重建 TLS 1.3 口，
        不让明文端口继续生效。"""
        if not self.tls_enabled:
            self.tls_ready = False
            return {"enabled": False, "reason": "NVMET_TLS_PORT_ID is empty"}
        self.tls_ready = False
        pid = _safe_port_id(self.tls_port_id)
        trsvcid = _safe_trsvcid(self.tls_trsvcid)
        port = self._port_path(pid)
        desired = {"trtype": "tcp", "adrfam": self.tls_adrfam, "traddr": self.tls_traddr,
                   "trsvcid": trsvcid, "tsas": "tls1.3"}
        if os.path.isdir(port):
            actual = self._read_port_attrs(pid)
            if any(actual.values()):
                if actual != desired:
                    log.warning("protected port %s has unexpected attributes %s; "
                                "replacing with TLS 1.3", pid, actual)
                    self._replace_protected_port(
                        pid, trsvcid, self.tls_traddr, self.tls_adrfam)
            else:
                self._configure_tls_port(pid, trsvcid, self.tls_traddr, self.tls_adrfam)
        else:
            self._configure_tls_port(pid, trsvcid, self.tls_traddr, self.tls_adrfam)
        actual = self._read_port_attrs(pid)
        self.tls_ready = True
        return {
            "enabled": True,
            "port": pid,
            "port_id": pid,
            "trtype": actual["trtype"],
            "adrfam": actual["adrfam"],
            "traddr": actual["traddr"],
            "trsvcid": actual["trsvcid"],
            "tsas": actual["tsas"] or "none",
            "protected": True,
        }

    def remove_legacy_plain_port(self) -> str | None:
        """拆除历史明文口（4420）：仅处理明文 legacy 口，先摘子系统挂载再删口。

        返回被删除的端口 id，未存在/受保护/属性不符则返回 None。"""
        pid = self.legacy_plain_port_id
        if not pid or pid == self.tls_port_id:
            return None
        try:
            pid = _safe_port_id(pid)
        except InvalidInput:
            return None
        port = self._port_path(pid)
        if not os.path.isdir(port):
            return None
        attrs = self._read_port_attrs(pid)
        if attrs["tsas"] == "tls1.3":
            return None
        if attrs["trtype"] not in ("", "tcp"):
            return None
        if attrs["trsvcid"] and attrs["trsvcid"] != self.legacy_plain_trsvcid:
            return None
        subs = os.path.join(port, "subsystems")
        if os.path.isdir(subs):
            for nqn in os.listdir(subs):
                link = os.path.join(subs, nqn)
                if os.path.islink(link):
                    os.unlink(link)
        self._remove_dir_required(port, f"legacy plaintext port {pid}")
        return pid

    def attach_port(self, nqn: str, port_id: str | None = None) -> None:
        """把子系统挂到端口（symlink），幂等；创建子系统后必须挂载才对外可见。

        configfs 的 symlink 目标由内核 kern_path 按进程 cwd 解析，必须用绝对路径
        （相对路径会相对 uvicorn 的 cwd 解析而 ENOENT）。"""
        pid = port_id or self.tls_port_id
        if not pid:
            raise ValueError("TLS port disabled (NVMET_TLS_PORT_ID is empty)")
        pid = _safe_port_id(pid)
        nqn = _safe_nqn(nqn)
        link = os.path.join(self.root, "ports", pid, "subsystems", nqn)
        os.makedirs(os.path.dirname(link), exist_ok=True)
        if not os.path.islink(link):
            os.symlink(os.path.abspath(os.path.join(self.root, "subsystems", nqn)), link)

    def attach_subsystem(self, nqn: str, port_id: str) -> None:
        """资源化端口挂载：子系统与端口必须存在，且目标端口为就绪的 TLS 1.3 端口。"""
        nqn = _safe_nqn(nqn)
        pid = _safe_port_id(port_id)
        if not os.path.isdir(self._sub_path(nqn)):
            raise NotFound(f"subsystem not found: {nqn}")
        port = self._port_path(pid)
        if not os.path.isdir(port):
            if pid == self.tls_port_id and self.tls_ready and self.tls_enabled:
                self.ensure_tls_port()
            else:
                raise NotFound(f"port not found: {pid}")
        attrs = self._read_port_attrs(pid)
        if not self._port_ready(attrs) and pid == self.tls_port_id \
                and self.tls_ready and self.tls_enabled:
            self.ensure_tls_port()
            attrs = self._read_port_attrs(pid)
        if not self._port_ready(attrs):
            raise Conflict(f"port {pid} is not a ready TLS 1.3 port")
        self.attach_port(nqn, pid)

    def detach_subsystem(self, nqn: str, port_id: str) -> None:
        nqn = _safe_nqn(nqn)
        pid = _safe_port_id(port_id)
        if not os.path.isdir(self._sub_path(nqn)):
            raise NotFound(f"subsystem not found: {nqn}")
        self.detach_port(nqn, pid)

    def detach_port(self, nqn: str, port_id: str | None = None) -> None:
        """从端口摘除子系统挂载（幂等）。"""
        pid = port_id or self.tls_port_id
        if not pid:
            return
        pid = _safe_port_id(pid)
        nqn = _safe_nqn(nqn)
        link = os.path.join(self.root, "ports", pid, "subsystems", nqn)
        if os.path.islink(link):
            os.unlink(link)

    def _detach_all_ports(self, nqn: str) -> None:
        ports_dir = os.path.join(self.root, "ports")
        if not os.path.isdir(ports_dir):
            return
        for pid in sorted(os.listdir(ports_dir)):
            link = os.path.join(ports_dir, pid, "subsystems", nqn)
            if os.path.islink(link):
                os.unlink(link)

    def _subsystem_ports(self, nqn: str) -> list[str]:
        ports_dir = os.path.join(self.root, "ports")
        if not os.path.isdir(ports_dir):
            return []
        return sorted(
            pid for pid in os.listdir(ports_dir)
            if os.path.islink(os.path.join(ports_dir, pid, "subsystems", nqn))
        )

    def kick_subsystem(self, nqn: str) -> list[str]:
        """踢断子系统的既有数据面连接：对每个已挂载端口做 detach + attach。

        内核 nvmet 对 TCP 没有 per-host 断开接口；摘除端口挂载会终止该子系统的
        全部已建立连接，再挂回使后续通过认证的新连接可用。子系统即单盘，不会
        影响同端口上的其他 Worker。返回被踢的端口 id 列表（无挂载端口 → 空）。"""
        nqn = _safe_nqn(nqn)
        if not os.path.isdir(self._sub_path(nqn)):
            raise NotFound(f"subsystem not found: {nqn}")
        ports_dir = os.path.join(self.root, "ports")
        if not os.path.isdir(ports_dir):
            return []
        kicked: list[str] = []
        for pid in sorted(os.listdir(ports_dir)):
            link = os.path.join(ports_dir, pid, "subsystems", nqn)
            if not os.path.islink(link):
                continue
            os.unlink(link)
            self.attach_port(nqn, pid)
            kicked.append(pid)
        return kicked

    # ------------------------------ 子系统 ------------------------------

    def create_subsystem(self, nqn: str) -> None:
        """仅创建严格模式子系统（attr_allow_any_host=0），不带 namespace。"""
        nqn = _safe_nqn(nqn)
        sub = self._sub_path(nqn)
        if os.path.isdir(sub):
            raise Conflict(f"subsystem exists: {nqn}")
        os.makedirs(sub, exist_ok=True)
        try:
            self._write(sub, "attr_allow_any_host", "0")
        except Exception:
            self._remove_dir_best_effort(sub)
            raise

    def ensure_strict(self, nqn: str) -> None:
        """确保已有子系统关闭 allow_any_host（严格 host ACL 漂移修复）。"""
        nqn = _safe_nqn(nqn)
        sub = self._sub_path(nqn)
        if not os.path.isdir(sub):
            raise NotFound(f"subsystem not found: {nqn}")
        self._write(sub, "attr_allow_any_host", "0")

    def delete_subsystem(self, nqn: str) -> None:
        """删除子系统：清 PSK → 摘全部端口 → 禁用并删除 namespace → 摘 host 准入
        → 删本体 → 回收无引用的全局 host 条目。"""
        nqn = _safe_nqn(nqn)
        sub = self._sub_path(nqn)
        if not os.path.isdir(sub):
            raise NotFound(f"subsystem not found: {nqn}")
        self._delete_subsystem_keys(nqn)
        self._detach_all_ports(nqn)
        self._remove_namespaces(sub)
        host_names = self._revoke_subsystem_hosts(sub)
        try:
            self._remove_dir_required(sub, f"subsystem {nqn}")
        finally:
            for name in host_names:
                self._gc_host(name)

    def _delete_subsystem_keys(self, nqn: str) -> None:
        try:
            self.keyring.delete_keys_for_subsystem(nqn)
        except (OSError, RuntimeError) as exc:
            # 子系统仍须删除；key 残留由启动 GC 清理，不能因 keyring 异常卡住盘删除
            log.warning("tls key cleanup failed for %s: %s", nqn, exc)

    def _remove_namespaces(self, sub: str) -> None:
        ns_base = os.path.join(sub, "namespaces")
        if not os.path.isdir(ns_base):
            return
        for name in sorted(os.listdir(ns_base)):
            ns = os.path.join(ns_base, name)
            if not os.path.isdir(ns):
                continue
            self._disable_namespace(ns)
            self._remove_dir_required(ns, f"namespace {os.path.basename(ns)}")

    def _revoke_subsystem_hosts(self, sub: str) -> list[str]:
        allowed = os.path.join(sub, "allowed_hosts")
        host_names: list[str] = []
        if os.path.isdir(allowed):
            for name in sorted(os.listdir(allowed)):
                link = os.path.join(allowed, name)
                if os.path.islink(link):
                    os.unlink(link)
                host_names.append(name)
        return host_names

    def list_subsystems(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        base = os.path.join(self.root, "subsystems")
        if not os.path.isdir(base):
            return result
        for nqn in sorted(os.listdir(base)):
            sub = os.path.join(base, nqn)
            if not os.path.isdir(sub):
                continue
            namespaces = []
            ns_base = os.path.join(sub, "namespaces")
            if os.path.isdir(ns_base):
                for name in sorted(os.listdir(ns_base)):
                    ns = os.path.join(ns_base, name)
                    if not os.path.isdir(ns):
                        continue
                    try:
                        nsid = int(name)
                    except ValueError:
                        continue
                    namespaces.append({
                        "nsid": nsid,
                        "device_path": self._read(os.path.join(ns, "device_path")),
                    })
                namespaces.sort(key=lambda item: item["nsid"])
            hosts = []
            allowed_base = os.path.join(sub, "allowed_hosts")
            if os.path.isdir(allowed_base):
                hosts = sorted(os.listdir(allowed_base))
            controllers = []
            controllers_base = os.path.join(sub, "controllers")
            if os.path.isdir(controllers_base):
                controllers = sorted(os.listdir(controllers_base))
            result.append({"nqn": nqn, "namespaces": namespaces, "hosts": hosts,
                           "controllers": controllers,
                           "ports": self._subsystem_ports(nqn)})
        return result

    # ------------------------------ namespace ------------------------------

    def create_namespace(self, nqn: str, nsid: int | str, backing: str) -> dict[str, Any]:
        """创建 namespace/<nsid> 并写入 device_path + enable=1。"""
        nqn = _safe_nqn(nqn)
        nsid = _safe_nsid(nsid)
        device_path = _host_disk_path(backing)
        if _gpt_layout(device_path) == "512":
            raise InvalidInput(
                f"backing GPT is 512-byte-sector layout: {os.path.basename(device_path)}; "
                "nvmet file backend exports 4K logical blocks and guests cannot read that "
                "partition table; rebuild the GPT with 4096-byte sectors "
                "(e.g. losetup --sector-size 4096 then sgdisk/parted)"
            )
        sub = self._sub_path(nqn)
        if not os.path.isdir(sub):
            raise NotFound(f"subsystem not found: {nqn}")
        _, ns = self._namespace_path(sub, nsid)
        if os.path.isdir(ns):
            raise Conflict(f"namespace exists: {nqn}/{nsid}")
        os.makedirs(ns, exist_ok=True)
        try:
            self._write(ns, "device_path", device_path)
            self._write(ns, "enable", "1")
        except Exception:
            self._remove_dir_best_effort(ns)
            raise
        return {"nsid": nsid, "device_path": device_path, "enable": True}

    def _disable_namespace(self, ns: str) -> None:
        enable = os.path.join(ns, "enable")
        if os.path.exists(enable) and self._read(enable) != "0":
            self._write(ns, "enable", "0")

    def enable_namespace(self, nqn: str, nsid: int | str) -> dict[str, Any]:
        """把已有 namespace 置为 enable=1（漂移修复）；不存在返回 NotFound。"""
        nqn = _safe_nqn(nqn)
        sub = self._sub_path(nqn)
        if not os.path.isdir(sub):
            raise NotFound(f"subsystem not found: {nqn}")
        n, ns = self._namespace_path(sub, nsid)
        if not os.path.isdir(ns):
            raise NotFound(f"namespace not found: {nqn}/{n}")
        self._write(ns, "enable", "1")
        return {"nqn": nqn, "nsid": n, "enable": True}

    def delete_namespace(self, nqn: str, nsid: int | str) -> None:
        """禁用并删除 namespace；子系统或 namespace 不存在返回 NotFound。"""
        nqn = _safe_nqn(nqn)
        sub = self._sub_path(nqn)
        if not os.path.isdir(sub):
            raise NotFound(f"subsystem not found: {nqn}")
        nsid, ns = self._namespace_path(sub, nsid)
        if not os.path.isdir(ns):
            raise NotFound(f"namespace not found: {nqn}/{nsid}")
        self._disable_namespace(ns)
        self._remove_dir_required(ns, f"namespace {nqn}/{nsid}")

    # ------------------------------ 全局 host ------------------------------

    def set_host_key(self, hostnqn: str, secret: str) -> None:
        """创建/更新全局 host 的 dhchap_key（密钥只写不回显），不授予任何子系统。"""
        hostnqn = _safe_nqn(hostnqn, "hostnqn")
        secret = _safe_secret(secret)
        host_dir = os.path.join(self.root, "hosts", hostnqn)
        created = not os.path.isdir(host_dir)
        os.makedirs(host_dir, exist_ok=True)
        try:
            self._write(host_dir, "dhchap_key", secret, newline=False)
        except Exception:
            if created:
                self._remove_dir_best_effort(host_dir)
            raise

    def grant_host(self, nqn: str, hostnqn: str) -> None:
        """把已配置的全局 host 挂到子系统 allowed_hosts（严格模式 + 绝对路径 symlink）。"""
        nqn = _safe_nqn(nqn)
        hostnqn = _safe_nqn(hostnqn, "hostnqn")
        sub = self._sub_path(nqn)
        if not os.path.isdir(sub):
            raise NotFound(f"subsystem not found: {nqn}")
        host_dir = os.path.join(self.root, "hosts", hostnqn)
        if not os.path.isdir(host_dir):
            raise NotFound(
                f"host not found: {hostnqn}; configure it with POST /hosts before granting")
        self._write(sub, "attr_allow_any_host", "0")
        allowed = os.path.join(sub, "allowed_hosts")
        os.makedirs(allowed, exist_ok=True)
        link = os.path.join(allowed, hostnqn)
        if not os.path.lexists(link):
            os.symlink(os.path.abspath(host_dir), link)

    def revoke_host(self, nqn: str, hostnqn: str) -> None:
        """仅摘除子系统的 allowed_hosts 挂载，不删除全局 host 条目。"""
        nqn = _safe_nqn(nqn)
        hostnqn = _safe_nqn(hostnqn, "hostnqn")
        sub = self._sub_path(nqn)
        if not os.path.isdir(sub):
            raise NotFound(f"subsystem not found: {nqn}")
        link = os.path.join(sub, "allowed_hosts", hostnqn)
        if os.path.islink(link):
            os.unlink(link)

    def delete_host(self, hostnqn: str) -> bool:
        """删除全局 host 密钥目录；仍被 allowed_hosts 引用时拒绝（409），不存在幂等返回 False。"""
        hostnqn = _safe_nqn(hostnqn, "hostnqn")
        host_dir = os.path.join(self.root, "hosts", hostnqn)
        if not os.path.isdir(host_dir):
            return False
        refs = self._referencing_subsystems(hostnqn)
        if refs:
            raise Conflict(
                f"host {hostnqn} is still granted to subsystems: {', '.join(refs)}")
        self._remove_dir_required(host_dir, f"host {hostnqn}")
        return True

    def _gc_host(self, hostnqn: str) -> None:
        """全局 host 目录回收：无任何子系统引用时才删。

        多盘同 worker 共用一个 hostnqn（一个子系统一块盘）：逐个摘链接期间全局
        条目必须留着——实测内核 configfs 对仍被 allowed_hosts symlink 引用的目录
        rmdir 返回 EBUSY；若此处强行删/报错，吊销会卡在第一个子系统（链接已摘、
        目录删不掉），其余盘的旧密钥原样留存。"""
        host_dir = os.path.join(self.root, "hosts", hostnqn)
        if not os.path.isdir(host_dir) or self._host_referenced(hostnqn):
            return
        try:
            os.rmdir(host_dir)
        except OSError as exc:
            # 竞态处理：扫描与删除之间若出现新链接（EBUSY）；未引用的残留条目本身无效果
            log.warning("host gc skipped (%s): %s", hostnqn, exc)

    def _referencing_subsystems(self, hostnqn: str) -> list[str]:
        base = os.path.join(self.root, "subsystems")
        if not os.path.isdir(base):
            return []
        refs: list[str] = []
        for nqn in sorted(os.listdir(base)):
            sub = os.path.join(base, nqn)
            if not os.path.isdir(sub):
                continue
            if os.path.lexists(os.path.join(sub, "allowed_hosts", hostnqn)):
                refs.append(nqn)
        return refs

    def _host_referenced(self, hostnqn: str) -> bool:
        return bool(self._referencing_subsystems(hostnqn))

    def _dhchap_configured(self, hostnqn: str) -> bool:
        """读取 configfs dhchap_key 属性判断是否已配置；仅返回布尔，不记录/返回密钥值。"""
        return bool(self._read(os.path.join(self.root, "hosts", hostnqn, "dhchap_key")))

    def _tls_psk_present(self, hostnqn: str, nqn: str) -> bool:
        try:
            status = self.keyring.key_status(hostnqn, nqn)
        except (OSError, RuntimeError):
            return False
        return bool(status.get("present"))

    # ------------------------------ topology ------------------------------

    def topology(self) -> dict[str, Any]:
        """完整拓扑（端口/子系统/全局 host），只暴露布尔与配置属性，绝不含密钥/PSK。"""
        return {
            "ports": self._topology_ports(),
            "subsystems": self._topology_subsystems(),
            "hosts": self._topology_hosts(),
        }

    def _topology_ports(self) -> list[dict[str, Any]]:
        base = os.path.join(self.root, "ports")
        if not os.path.isdir(base):
            return []
        return [self._port_summary(pid) for pid in sorted(os.listdir(base))
                if os.path.isdir(os.path.join(base, pid))]

    def _topology_subsystems(self) -> list[dict[str, Any]]:
        base = os.path.join(self.root, "subsystems")
        if not os.path.isdir(base):
            return []
        result: list[dict[str, Any]] = []
        for nqn in sorted(os.listdir(base)):
            sub = os.path.join(base, nqn)
            if not os.path.isdir(sub):
                continue
            allow_any = self._read(os.path.join(sub, "attr_allow_any_host")) == "1"
            namespaces = []
            ns_base = os.path.join(sub, "namespaces")
            if os.path.isdir(ns_base):
                for name in sorted(os.listdir(ns_base)):
                    ns = os.path.join(ns_base, name)
                    if not os.path.isdir(ns):
                        continue
                    try:
                        nsid = int(name)
                    except ValueError:
                        continue
                    namespaces.append({
                        "nsid": nsid,
                        "device_path": self._read(os.path.join(ns, "device_path")) or "",
                        "enable": self._read(os.path.join(ns, "enable")) == "1",
                    })
                namespaces.sort(key=lambda item: item["nsid"])
            allowed_base = os.path.join(sub, "allowed_hosts")
            host_names = (sorted(os.listdir(allowed_base))
                          if os.path.isdir(allowed_base) else [])
            hosts = [{
                "hostnqn": hostnqn,
                "dhchap_configured": self._dhchap_configured(hostnqn),
                "tls_psk_present": self._tls_psk_present(hostnqn, nqn),
            } for hostnqn in host_names]
            controllers = []
            controllers_base = os.path.join(sub, "controllers")
            if os.path.isdir(controllers_base):
                controllers = [{"id": name}
                               for name in sorted(os.listdir(controllers_base))]
            result.append({
                "nqn": nqn,
                "allow_any_host": allow_any,
                "namespaces": namespaces,
                "ports": self._subsystem_ports(nqn),
                "hosts": hosts,
                "controllers": controllers,
            })
        return result

    def _topology_hosts(self) -> list[dict[str, Any]]:
        base = os.path.join(self.root, "hosts")
        if not os.path.isdir(base):
            return []
        result: list[dict[str, Any]] = []
        for hostnqn in sorted(os.listdir(base)):
            host_dir = os.path.join(base, hostnqn)
            if not os.path.isdir(host_dir):
                continue
            result.append({
                "hostnqn": hostnqn,
                "dhchap_configured": self._dhchap_configured(hostnqn),
                "allowed_subsystems": self._referencing_subsystems(hostnqn),
            })
        return result

    # ------------------------------ TLS-PSK ------------------------------

    def set_tls_key(self, hostnqn: str, nqn: str, psk: bytes) -> int:
        """登记目标端 PSK（= 该 hostnqn 连该子系统的凭据），返回 key serial。"""
        if not self.tls_enabled:
            raise Conflict("TLS port disabled (NVMET_TLS_PORT_ID is empty)")
        hostnqn = _safe_nqn(hostnqn, "hostnqn")
        nqn = _safe_nqn(nqn)
        return self.keyring.set_key(hostnqn, nqn, psk)

    def delete_tls_key(self, hostnqn: str, nqn: str) -> bool:
        hostnqn = _safe_nqn(hostnqn, "hostnqn")
        nqn = _safe_nqn(nqn)
        return self.keyring.delete_key(hostnqn, nqn)

    def tls_key_status(self, hostnqn: str, nqn: str) -> dict:
        hostnqn = _safe_nqn(hostnqn, "hostnqn")
        nqn = _safe_nqn(nqn)
        return {"nqn": nqn, "hostnqn": hostnqn,
                **self.keyring.key_status(hostnqn, nqn)}

    def gc_orphan_tls_keys(self) -> list[tuple[str, str]]:
        """启动 GC：删除 .nvme 中已无对应 configfs 子系统的 psk key。"""
        base = os.path.join(self.root, "subsystems")
        existing = set(os.listdir(base)) if os.path.isdir(base) else set()
        keyring = self.keyring.keyring_serial()
        removed: list[tuple[str, str]] = []
        for serial in self.keyring._linked_serials(keyring):
            desc = self.keyring._describe(serial)
            if not desc:
                continue
            parts = desc.split()
            if len(parts) != 3 or parts[0] != "NVMe0R01":
                continue
            hostnqn, nqn = parts[1], parts[2]
            if nqn not in existing:
                self.keyring._unlink(serial, keyring)
                removed.append((hostnqn, nqn))
        return removed

    @staticmethod
    def _write(path: str, attr: str, value: str, newline: bool = True) -> None:
        with open(os.path.join(path, attr), "w", encoding="utf-8") as f:
            f.write(value + ("\n" if newline else ""))

    @staticmethod
    def _read(path: str) -> str | None:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return None


manager = NvmetManager(tls_adrfam=TLS_ADRFAM, tls_traddr=TLS_TRADDR)


# ============================ 请求模型 + 鉴权 ============================


class PortCreate(BaseModel):
    """附加 TLS 1.3 TCP 端口；tsas/plaintext 不可由请求覆盖（显式拒绝）。"""
    model_config = ConfigDict(extra="forbid")
    port_id: str
    trsvcid: str
    traddr: str | None = None
    adrfam: str = "ipv4"
    tsas: str | None = None
    plaintext: bool | None = None

    @model_validator(mode="after")
    def _derive_traddr(self) -> "PortCreate":
        if not (self.traddr or "").strip():
            fam = self.adrfam.strip().lower() if isinstance(self.adrfam, str) else ""
            if fam == "ipv4":
                self.traddr = "0.0.0.0"
            elif fam == "ipv6":
                self.traddr = "::"
        return self


class SubsystemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nqn: str


class NamespaceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nsid: int
    backing: str


class HostKeySet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hostnqn: str
    secret: str


class HostGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hostnqn: str


class TlsKeySet(BaseModel):
    """目标端 TLS-PSK 供给：psk 为 32 字节的十六进制（64 字符）。"""
    hostnqn: str
    psk: str


def verify_client_cert(request: Request) -> None:
    """mTLS 客户端证书鉴权（nodes CA 信任模型 + 应用层 CRL/CN）。

    TLS 层强制客户端证书链；应用层校验 issuer、CN（agent-<id>，健康检查自检
    另允许 nvmet-<id>）与 nodes CRL（可热更新，无需重启）。
    """
    allowed = {f"agent-{NODE_ID}", f"nvmet-{NODE_ID}"}
    security.verify_peer(
        request.scope,
        allowed_cns=allowed,
        issuer_cn=security.ca_subject_cn(str(Path(DEFAULT_PKI_DIR) / "ca-nodes.crt")),
        crl_kind="nodes",
        store=security.CRL_STORE,
    )


app = FastAPI(title="nvmet-host")


@app.middleware("http")
async def operation_trace(request: Request, call_next):
    operation_id = request.headers.get("x-hexchora-operation-id", "")
    response = await call_next(request)
    if response.status_code >= 400:
        log.warning("request %s %s failed status=%s operation_id=%s",
                    request.method, request.url.path, response.status_code,
                    operation_id or "-")
    elif operation_id:
        log.info("request %s %s status=%s operation_id=%s",
                 request.method, request.url.path, response.status_code,
                 operation_id)
    if operation_id:
        response.headers["X-Hexchora-Operation-Id"] = operation_id
    return response


@contextmanager
def _http_errors():
    try:
        yield
    except InvalidInput as exc:
        raise HTTPException(400, str(exc)) from exc
    except NotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except OperationError as exc:
        raise HTTPException(500, str(exc)) from exc


@app.get("/healthz")
def healthz():
    """唯一不鉴权端点（探活）：configfs 就绪则 ok；附 CRL 快照供灰度排查。"""
    return {"status": "ok", "configfs": manager.ready(), "crl": security.CRL_STORE.describe()}


@app.get("/capabilities", dependencies=[Depends(verify_client_cert)])
def capabilities():
    return {
        "backend": "nvmet",
        "cd": False,
        "persistent": "host-native configfs (nvmet-host service)",
        "configfs": manager.root,
        "topology": True,
        "port": ({
            "port_id": manager.tls_port_id, "trtype": "tcp",
            "adrfam": manager.tls_adrfam, "traddr": manager.tls_traddr,
            "trsvcid": manager.tls_trsvcid, "tsas": "tls1.3",
            "ready": manager.tls_ready,
        } if manager.tls_enabled else None),
    }


@app.get("/topology", dependencies=[Depends(verify_client_cert)])
def get_topology():
    """完整拓扑快照（端口/子系统/全局 host），不包含密钥或 PSK 值。"""
    return manager.topology()


@app.post("/ports", status_code=201, dependencies=[Depends(verify_client_cert)])
def create_port(req: PortCreate):
    """创建附加 TLS 1.3 TCP 端口；tsas/plaintext 覆盖一律拒绝。"""
    if req.tsas is not None or req.plaintext is not None:
        raise HTTPException(
            400, "plaintext/tsas override is not supported; all ports use TLS 1.3")
    with _http_errors():
        return manager.create_port(req.port_id, req.trsvcid,
                                   traddr=req.traddr, adrfam=req.adrfam)


@app.delete("/ports/{port_id}", dependencies=[Depends(verify_client_cert)])
def delete_port(port_id: str):
    with _http_errors():
        pid = manager.delete_port(port_id)
    return {"deleted": pid}


@app.get("/subsystems", dependencies=[Depends(verify_client_cert)])
def list_subsystems():
    return {"subsystems": manager.list_subsystems()}


@app.post("/subsystems", status_code=201, dependencies=[Depends(verify_client_cert)])
def create_subsystem(req: SubsystemCreate):
    """仅创建严格模式子系统；namespace 通过 /namespaces 单独登记。"""
    with _http_errors():
        nqn = _safe_nqn(req.nqn)
        manager.create_subsystem(nqn)
    return {"nqn": nqn}


@app.put("/subsystems/{nqn}/strict", dependencies=[Depends(verify_client_cert)])
def ensure_strict_subsystem(nqn: str):
    """关闭已有子系统的 allow_any_host（严格 host ACL）。"""
    with _http_errors():
        nqn = _safe_nqn(nqn)
        manager.ensure_strict(nqn)
    return {"nqn": nqn, "allow_any_host": False}


@app.delete("/subsystems/{nqn}", dependencies=[Depends(verify_client_cert)])
def delete_subsystem(nqn: str):
    with _http_errors():
        nqn = _safe_nqn(nqn)
        manager.delete_subsystem(nqn)
    return {"deleted": nqn}


@app.post("/subsystems/{nqn}/namespaces", status_code=201,
          dependencies=[Depends(verify_client_cert)])
def create_namespace(nqn: str, req: NamespaceCreate):
    with _http_errors():
        nqn = _safe_nqn(nqn)
        info = manager.create_namespace(nqn, req.nsid, req.backing)
    return {"nqn": nqn, **info}


@app.put("/subsystems/{nqn}/namespaces/{nsid}/enable",
         dependencies=[Depends(verify_client_cert)])
def enable_namespace(nqn: str, nsid: str):
    with _http_errors():
        return manager.enable_namespace(nqn, nsid)


@app.delete("/subsystems/{nqn}/namespaces/{nsid}",
            dependencies=[Depends(verify_client_cert)])
def delete_namespace(nqn: str, nsid: str):
    with _http_errors():
        nqn = _safe_nqn(nqn)
        nsid_int = _safe_nsid(nsid)
        manager.delete_namespace(nqn, nsid_int)
    return {"nqn": nqn, "nsid": nsid_int, "deleted": True}


@app.post("/hosts", status_code=201, dependencies=[Depends(verify_client_cert)])
def create_host(req: HostKeySet):
    """创建/更新全局 host 的 dhchap_key（secret 只写，响应不回显）。"""
    with _http_errors():
        hostnqn = _safe_nqn(req.hostnqn, "hostnqn")
        manager.set_host_key(hostnqn, req.secret)
    return {"hostnqn": hostnqn, "dhchap_configured": True}


@app.delete("/hosts/{hostnqn}", dependencies=[Depends(verify_client_cert)])
def delete_host(hostnqn: str):
    with _http_errors():
        hostnqn = _safe_nqn(hostnqn, "hostnqn")
        deleted = manager.delete_host(hostnqn)
    return {"hostnqn": hostnqn, "deleted": deleted}


@app.put("/subsystems/{nqn}/hosts", dependencies=[Depends(verify_client_cert)])
def grant_host(nqn: str, req: HostGrant):
    """把已配置的全局 host 授予子系统（严格模式 symlink），不携带密钥。"""
    with _http_errors():
        nqn = _safe_nqn(nqn)
        hostnqn = _safe_nqn(req.hostnqn, "hostnqn")
        manager.grant_host(nqn, hostnqn)
    return {"nqn": nqn, "hostnqn": hostnqn, "granted": True}


@app.put("/subsystems/{nqn}/ports/{port_id}", dependencies=[Depends(verify_client_cert)])
def attach_port(nqn: str, port_id: str):
    """显式把子系统挂到一个端口（port_link）；子系统与端口均须已存在且端口为就绪 TLS 1.3。"""
    with _http_errors():
        nqn = _safe_nqn(nqn)
        pid = _safe_port_id(port_id)
        manager.attach_subsystem(nqn, pid)
    return {"nqn": nqn, "port_id": pid, "attached": True}


@app.delete("/subsystems/{nqn}/ports/{port_id}",
            dependencies=[Depends(verify_client_cert)])
def detach_port(nqn: str, port_id: str):
    """显式摘除子系统与端口的挂载关系（幂等）。"""
    with _http_errors():
        nqn = _safe_nqn(nqn)
        pid = _safe_port_id(port_id)
        manager.detach_subsystem(nqn, pid)
    return {"nqn": nqn, "port_id": pid, "detached": True}


@app.delete("/subsystems/{nqn}/hosts/{hostnqn}",
            dependencies=[Depends(verify_client_cert)])
def revoke_host(nqn: str, hostnqn: str):
    """仅撤销子系统的 host 准入挂载，不删除全局 host 条目。"""
    with _http_errors():
        nqn = _safe_nqn(nqn)
        hostnqn = _safe_nqn(hostnqn, "hostnqn")
        manager.revoke_host(nqn, hostnqn)
    return {"nqn": nqn, "hostnqn": hostnqn, "revoked": True}


@app.post("/subsystems/{nqn}/kick", dependencies=[Depends(verify_client_cert)])
def kick_subsystem(nqn: str):
    """踢断子系统既有连接（换绑围栏）：逐端口 detach + attach，幂等。
    未挂载端口时为空操作；子系统不存在 → 404（调用方视为已踢）。"""
    with _http_errors():
        nqn = _safe_nqn(nqn)
        ports = manager.kick_subsystem(nqn)
    return {"nqn": nqn, "kicked_ports": ports}


@app.put("/subsystems/{nqn}/tls", dependencies=[Depends(verify_client_cert)])
def set_tls_key(nqn: str, req: TlsKeySet):
    """登记目标端 TLS-PSK（psk key 注入内核全局 `.nvme`），并把子系统挂到 TLS 端口。
    Agent 按 worker 凭据同步调用；identity = `NVMe0R01 <hostnqn> <nqn>`。"""
    try:
        nqn = _safe_nqn(nqn)
        hostnqn = _safe_nqn(req.hostnqn, "hostnqn")
    except InvalidInput as exc:
        raise HTTPException(400, str(exc)) from exc
    if not manager.exists(nqn):
        raise HTTPException(404, f"subsystem not found: {nqn}")
    try:
        psk = bytes.fromhex(req.psk)
    except ValueError as exc:
        raise HTTPException(400, f"psk must be hex: {exc}") from exc
    if len(psk) != 32:
        raise HTTPException(400, f"psk must be 32 bytes (64 hex chars): got {len(psk)}")
    try:
        serial = manager.set_tls_key(hostnqn, nqn, psk)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(500, f"keyring inject failed: {exc}") from exc
    return {"nqn": nqn, "hostnqn": hostnqn, "key_serial": serial,
            "tls_port": manager.tls_port_id}


@app.get("/subsystems/{nqn}/tls/{hostnqn}", dependencies=[Depends(verify_client_cert)])
def get_tls_key(nqn: str, hostnqn: str):
    """查询目标端 PSK 是否在位；控制面对账用它识别重启后 keyring 丢失。"""
    try:
        return manager.tls_key_status(hostnqn, nqn)
    except InvalidInput as exc:
        raise HTTPException(400, str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(500, f"keyring query failed: {exc}") from exc


@app.delete("/subsystems/{nqn}/tls/{hostnqn}", dependencies=[Depends(verify_client_cert)])
def delete_tls_key(nqn: str, hostnqn: str):
    try:
        nqn = _safe_nqn(nqn)
        hostnqn = _safe_nqn(hostnqn, "hostnqn")
        removed = manager.delete_tls_key(hostnqn, nqn)
    except InvalidInput as exc:
        raise HTTPException(400, str(exc)) from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(500, f"keyring delete failed: {exc}") from exc
    return {"nqn": nqn, "hostnqn": hostnqn, "deleted": removed}


if __name__ == "__main__":
    import uvicorn

    # 管理面只走共享卷 UDS：无 TCP 监听，局域网不可达；目录 0700 限制同机非 root 访问
    sock = DEFAULT_HOST_SOCKET
    sock_dir = os.path.dirname(sock)
    os.makedirs(sock_dir, mode=0o700, exist_ok=True)
    os.chmod(sock_dir, 0o700)
    if os.path.exists(sock):
        if not stat.S_ISSOCK(os.stat(sock).st_mode):
            raise RuntimeError(f"refusing to replace non-socket path: {sock}")
        os.unlink(sock)
    # 启动即配置数据面端口（幂等）：裸端口不允许挂子系统，须先写全 addr_* 属性。
    # 宿主前置未满足（nvmet 模块/configfs 挂载）时给出可操作报错——宿主侧由
    # nvmeof/host-prepare.sh 就位（见 README）
    try:
        info = manager.ensure_tls_port()
        if info.get("enabled"):
            log.info("data-plane port ready: %s (tsas=tls1.3)", info)
    except (OSError, ValueError, OperationError) as exc:
        # 创建失败不阻断管理面：tls_ready 保持 false，/capabilities 如实上报，
        # 控制面据此拒绝引导（默认全链路加密，不做明文降级）
        manager.tls_ready = False
        log.error("failed to create the data-plane port; the control plane will refuse to boot disks from this node: %s"
                  " (the host needs the nvmet module and nvme-keyring; the latter loads with nvmet-tcp)", exc)
    # 启动 GC：删除已无子系统的 psk key（删盘/崩溃窗口的残留），避免吊销后旧 key 仍可握手
    try:
        orphans = manager.gc_orphan_tls_keys()
        if orphans:
            log.warning("removed orphan TLS keys: %s", ", ".join(f"{h} -> {n}" for h, n in orphans))
    except (OSError, RuntimeError) as exc:
        log.error("failed to clean up orphan TLS keys (the management plane is unaffected): %s", exc)
    # 迁移：拆除历史明文口（4420），使升级后的宿主收敛到单口
    try:
        removed = manager.remove_legacy_plain_port()
        if removed:
            log.warning("removed the legacy plaintext data-plane port ports/%s (trsvcid=%s)",
                        removed, LEGACY_PLAIN_TRSVCID)
    except (OSError, OperationError) as exc:
        log.error("failed to remove the legacy plaintext port (manual fix: detach ports/%s/subsystems/* then rmdir): %s",
                  LEGACY_PLAIN_PORT_ID, exc)
    # mTLS：serving cert + nodes CA 校验客户端证书链（CERT_REQUIRED；只信同伴组件）；
    # issuer/CN 与 nodes CRL 在应用层校验（可热更新，见 security.py）
    security.install_peer_cert_hook()
    if os.environ.get(security.INSECURE_ENV) == "1":
        log.warning("component security disabled: %s=1", security.INSECURE_ENV)
    pki_dir = DEFAULT_PKI_DIR
    context = security.build_server_context(Path(pki_dir), "ca-nodes.crt")
    security.start_refresh_thread(build_client(), Path(pki_dir), security.CRL_STORE,
                                  on_trust_change=security.exec_restart("app.main"))
    uvicorn.run(
        app, uds=sock, http="h11", log_level="info", proxy_headers=False,
        ssl_context_factory=lambda _config, _default: context,
    )
