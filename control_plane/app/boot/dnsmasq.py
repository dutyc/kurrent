import functools
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path

MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
IGNORE = "ignore"

# 多路由模块各自实例化 DnsmasqHosts；模块级可重入锁覆盖读改写全过程，
# 防止并发读改写丢更新或读到半写文件（_write_lines 原地截断以保持 bind mount inode）。
_HOSTS_LOCK = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _HOSTS_LOCK:
            return fn(*args, **kwargs)
    return wrapper


@dataclass(frozen=True)
class HostBinding:
    mac: str
    hostname: str
    tag: str | None = None


class DnsmasqHosts:
    """dhcp-hostsfile 台账。dnsmasq 自己 inotify 监听该文件（man: re-read when it changes），
    控制面只负责原子地改内容，不再经 docker.sock 向容器发 SIGHUP。"""

    def __init__(self, hosts_file: Path):
        self.hosts_file = hosts_file

    @_locked
    def list_bindings(self) -> list[HostBinding]:
        return [_parse_binding(line) for line in self._read_lines() if _parse_binding(line) is not None]

    @_locked
    def find_mac(self, hostname: str) -> str | None:
        for binding in self.list_bindings():
            if binding.hostname == hostname:
                return binding.mac
        return None

    @_locked
    def ensure_free(self, mac: str, hostname: str) -> None:
        mac = normalize_mac(mac)
        for binding in self.list_bindings():
            if binding.mac == mac:
                raise ValueError(f"mac already bound: {mac}")
            if binding.hostname == hostname:
                raise ValueError(f"hostname already bound in dnsmasq: {hostname}")

    @_locked
    def add_binding(self, mac: str, hostname: str, tag: str | None = None) -> None:
        mac = normalize_mac(mac)
        self.ensure_free(mac, hostname)
        lines = _drop_mac(self._read_lines(), mac)
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(_format_binding(mac, hostname, tag))
        self._write_lines(lines)

    @_locked
    def block(self, mac: str) -> None:
        """吊销设备在 DHCP 层不再拿租约：移除该 MAC 的绑定，写入 `MAC,ignore`。"""
        mac = normalize_mac(mac)
        lines = _drop_mac(self._read_lines(), mac)
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"{mac},{IGNORE}")
        self._write_lines(lines)

    @_locked
    def unblock(self, mac: str) -> bool:
        """解除 DHCP 封禁（设备清除/重新登记时）；只移除 `MAC,ignore`，不碰真实绑定。"""
        mac = normalize_mac(mac)
        lines = self._read_lines()
        kept = [line for line in lines if not _is_ignore_line(line, mac)]
        removed = len(kept) != len(lines)
        if removed:
            self._write_lines(kept)
        return removed

    @_locked
    def remove_hostname(self, hostname: str) -> bool:
        lines = self._read_lines()
        kept: list[str] = []
        removed = False
        for line in lines:
            binding = _parse_binding(line)
            if binding and binding.hostname == hostname:
                removed = True
                continue
            kept.append(line)
        if removed:
            self._write_lines(kept)
        return removed

    @_locked
    def set_binding(self, mac: str, hostname: str, tag: str | None = None) -> str | None:
        """设置 hostname → mac 绑定（单次写入的幂等 upsert）：已有该 hostname 绑定则替换，
        缺失则新增；同时清除该 mac 的历史 ignore 行。mac 已被其他 hostname 占用时抛
        ValueError（不写入）。返回被替换的旧 mac（此前无绑定返回 None）。tag 非空时写入
        `MAC,set:<tag>,hostname`，对应 dnsmasq 的 dhcp-host 标签匹配（按设备选择首跳固件）。"""
        mac = normalize_mac(mac)
        lines = self._read_lines()
        old_mac: str | None = None
        new_lines: list[str] = []
        for line in lines:
            binding = _parse_binding(line)
            if binding and binding.hostname == hostname:
                old_mac = binding.mac
                continue
            if binding and binding.mac == mac:
                raise ValueError(f"mac already bound to {binding.hostname}: {mac}")
            if _is_ignore_line(line, mac):
                continue
            new_lines.append(line)
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        new_lines.append(_format_binding(mac, hostname, tag))
        self._write_lines(new_lines)
        return old_mac

    @_locked
    def rebuild_from(self, devices: dict[str, dict], workers: dict[str, dict]) -> None:
        """按设备与 Worker 台账全量重写投影：已吊销设备写 ignore，已绑定设备写 hostname 绑定，
        其余不产生行。启动时调用，dhcp-hosts.conf 丢失或漂移可由台账自愈。"""
        lines: list[str] = []
        for mac, dev in sorted(devices.items()):
            if dev.get("state") == "revoked":
                lines.append(f"{mac},{IGNORE}")
                continue
            worker_id = dev.get("bound_worker_id")
            if dev.get("state") != "bound" or not worker_id:
                continue
            hostname = str((workers.get(worker_id) or {}).get("hostname") or "")
            if not hostname:
                continue
            tag = "full" if dev.get("boot_firmware") == "full" else None
            lines.append(_format_binding(mac, hostname, tag))
        self._write_lines(lines)

    @_locked
    def _read_lines(self) -> list[str]:
        self.hosts_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.hosts_file.exists():
            return []
        return self.hosts_file.read_text(encoding="utf-8").splitlines()

    @_locked
    def _write_lines(self, lines: list[str]) -> None:
        text = "\n".join(lines).rstrip() + "\n" if lines else ""
        # 直接截断写原文件，保持 inode 不变（不用 rename 原子替换）：
        # dhcp-hosts.conf 以文件级 bind mount 挂载进 dnsmasq 容器，rename 会更换 inode，
        # 容器内仍指向旧 inode，导致 dnsmasq 永远读不到新绑定（重建容器才生效）。
        self.hosts_file.parent.mkdir(parents=True, exist_ok=True)
        with self.hosts_file.open("w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())


def normalize_mac(mac: str) -> str:
    normalized = mac.strip().lower()
    if not MAC_RE.match(normalized):
        raise ValueError(f"invalid mac address: {mac}")
    return normalized


def _parse_binding(line: str) -> HostBinding | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    parts = [part.strip() for part in stripped.split(",")]
    if len(parts) < 2:
        return None
    mac = parts[0].lower()
    if not MAC_RE.match(mac):
        return None
    tag: str | None = None
    hostname: str | None = None
    for part in parts[1:]:
        if part.lower().startswith("set:"):
            tag = part[4:]
            continue
        if part and hostname is None:
            hostname = part
    if not hostname or hostname.lower() == IGNORE:
        return None
    return HostBinding(mac=mac, hostname=hostname, tag=tag)


def _format_binding(mac: str, hostname: str, tag: str | None = None) -> str:
    if tag:
        return f"{mac},set:{tag},{hostname}"
    return f"{mac},{hostname}"


def _is_ignore_line(line: str, mac: str) -> bool:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return False
    parts = [part.strip() for part in stripped.split(",")]
    return len(parts) >= 2 and parts[0].lower() == mac and parts[1].lower() == IGNORE


def _drop_mac(lines: list[str], mac: str) -> list[str]:
    kept: list[str] = []
    for line in lines:
        binding = _parse_binding(line)
        if binding and binding.mac == mac:
            continue
        if _is_ignore_line(line, mac):
            continue
        kept.append(line)
    return kept

