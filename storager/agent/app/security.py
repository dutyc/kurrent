"""入站安全：peer cert 注入、CN/issuer 白名单与 CRL 校验。

Python/OpenSSL 不支持在运行中的 SSLContext 热加载 CRL（实测：对已握手过的
上下文再调 load_verify_locations 不生效），所以入站吊销在应用层按序列号校验；
出站客户端每次新建上下文，仍由 TLS 层校 CRL（见 nvmet.py）。

peer cert 从 uvicorn 的 transport 注入 ASGI scope（scope["extensions"]["tls"]）；
uvicorn 当前不向 ASGI 暴露客户端证书（Kludex/uvicorn#745），因此这里对
RequestResponseCycle 做一个版本相关的 hook，uvicorn 已锁定 0.54.0。
"""

import functools
import hashlib
import inspect
import logging
import os
import re
import secrets
import ssl
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.x509.oid import NameOID
from fastapi import HTTPException

log = logging.getLogger("agent.security")


def _align_owner(path: Path, ref: Path) -> None:
    """把 CRL 属主对齐所在状态目录（容器写宿主挂载时文件会归 root）。"""
    try:
        st = ref.stat()
        current = path.stat()
        if current.st_uid == st.st_uid and current.st_gid == st.st_gid:
            return
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass

CONTROL_PLANE_CN = "control-plane"
CRL_CA_FILES = {"nodes": "ca-nodes.crt", "control": "ca-control.crt"}
INSECURE_ENV = "HEXCHORA_COMPONENT_INSECURE"
REFRESH_ENV = "HEXCHORA_COMPONENT_CRL_REFRESH_SECONDS"
DEFAULT_REFRESH_SECONDS = 60


@dataclass(frozen=True)
class PeerIdentity:
    cn: str
    issuer_cn: str
    serial: int


@dataclass(frozen=True)
class CrlSnapshot:
    revoked: frozenset[int]
    next_update: datetime
    fetched_at: datetime


def install_peer_cert_hook() -> None:
    """把 TLS peer cert 注入 ASGI scope（幂等）。"""
    from uvicorn.protocols.http import h11_impl

    if getattr(h11_impl.RequestResponseCycle, "_hexchora_peer_cert", False):
        return
    original = h11_impl.RequestResponseCycle.__init__
    if "transport" not in inspect.signature(original).parameters:
        raise RuntimeError("uvicorn RequestResponseCycle signature changed; update peer cert hook")

    def _init(self, scope, conn, transport, *args, **kwargs):
        original(self, scope, conn, transport, *args, **kwargs)
        scope.setdefault("extensions", {})["tls"] = {
            "peercert": transport.get_extra_info("peercert"),
        }

    h11_impl.RequestResponseCycle.__init__ = _init
    h11_impl.RequestResponseCycle._hexchora_peer_cert = True


def _name_cn(name) -> str:
    """兼容两种形态：ssl getpeercert 的 dict 元组与 cryptography 的 x509.Name。"""
    if hasattr(name, "get_attributes_for_oid"):
        attrs = name.get_attributes_for_oid(NameOID.COMMON_NAME)
        return attrs[0].value if attrs else ""
    for rdn in name or ():
        for key, value in rdn:
            if key in ("commonName", "CN"):
                return str(value)
    return ""


@functools.lru_cache(maxsize=8)
def ca_subject_cn(ca_file: str) -> str:
    """信任锚的主体 CN：兼容遗留单 CA（hexchora-ca）与三分根（hexchora-ca-nodes）。"""
    cert = x509.load_pem_x509_certificate(Path(ca_file).read_bytes())
    return _name_cn(cert.subject)


def peer_identity(scope) -> PeerIdentity | None:
    cert = (scope.get("extensions") or {}).get("tls", {}).get("peercert")
    if not cert:
        return None
    try:
        serial = int(str(cert.get("serialNumber") or "0"), 16)
    except ValueError:
        return None
    return PeerIdentity(
        cn=_name_cn(cert.get("subject")),
        issuer_cn=_name_cn(cert.get("issuer")),
        serial=serial,
    )


class CrlStore:
    """两份吊销表的内存快照；刷新线程原子替换，请求路径只读。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshots: dict[str, CrlSnapshot] = {}

    def update(self, kind: str, crl) -> None:
        self.update_many(kind, frozenset(entry.serial_number for entry in crl),
                         crl.next_update_utc)

    def update_many(self, kind: str, revoked: frozenset[int], next_update: datetime) -> None:
        snapshot = CrlSnapshot(revoked=revoked, next_update=next_update,
                               fetched_at=datetime.now(timezone.utc))
        with self._lock:
            self._snapshots[kind] = snapshot

    def snapshot(self, kind: str) -> CrlSnapshot | None:
        with self._lock:
            return self._snapshots.get(kind)

    def healthy(self, kind: str, now: datetime | None = None) -> bool:
        snapshot = self.snapshot(kind)
        return bool(snapshot and (now or datetime.now(timezone.utc)) < snapshot.next_update)

    def revoked(self, kind: str, serial: int) -> bool:
        snapshot = self.snapshot(kind)
        return bool(snapshot and serial in snapshot.revoked)

    def describe(self) -> dict:
        with self._lock:
            return {
                kind: {
                    "revoked": len(snapshot.revoked),
                    "next_update": snapshot.next_update.isoformat(),
                    "fetched_at": snapshot.fetched_at.isoformat(),
                }
                for kind, snapshot in self._snapshots.items()
            }


CRL_STORE = CrlStore()


def verify_peer(scope, *, allowed_cns: set[str], issuer_cn: str,
                crl_kind: str, store: CrlStore) -> PeerIdentity | None:
    """CN + issuer + CRL 校验；失败抛 HTTPException。

    开发/单测用 HEXCHORA_COMPONENT_INSECURE=1 跳过（生产不设置该变量）。
    """
    if scope.get("scheme") != "https":
        raise HTTPException(401, "TLS required")
    if os.environ.get(INSECURE_ENV) == "1":
        return None
    ident = peer_identity(scope)
    if ident is None:
        raise HTTPException(401, "client certificate required")
    if ident.issuer_cn != issuer_cn:
        raise HTTPException(403, "client certificate issuer not allowed")
    if ident.cn not in allowed_cns:
        raise HTTPException(403, f"client certificate cn not allowed: {ident.cn!r}")
    if not store.healthy(crl_kind):
        raise HTTPException(503, f"{crl_kind} CRL unavailable or stale")
    if store.revoked(crl_kind, ident.serial):
        raise HTTPException(403, "client certificate revoked")
    return ident


def load_pem_crls(data: bytes) -> list[x509.CertificateRevocationList]:
    """解析拼接的 CRL PEM 包（cryptography 单次加载只读第一张）。"""
    text = data.decode("utf-8", errors="strict")
    blocks = re.findall(r"-----BEGIN X509 CRL-----.*?-----END X509 CRL-----", text, re.S)
    return [x509.load_pem_x509_crl(block.encode()) for block in blocks]


def _load_ca_bundle_data(data: bytes) -> list:
    text = data.decode("utf-8", errors="strict")
    blocks = re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", text, re.S)
    return [x509.load_pem_x509_certificate(block.encode()) for block in blocks]


def _load_local_ca_bundle(path: Path) -> list:
    try:
        return _load_ca_bundle_data(path.read_bytes())
    except (OSError, ValueError):
        return []


def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    """同目录随机临时文件 + O_EXCL/O_NOFOLLOW + replace，拒绝跟随可预测 symlink。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_text(path: Path, text: str, ref: Path) -> None:
    path = Path(path)
    _atomic_write_bytes(path, text.encode("utf-8"), 0o644)
    os.chmod(path, 0o644)
    _align_owner(path, ref)


def write_crls(pki_dir: Path, data: dict, store: CrlStore) -> None:
    """校验信任包与 CRL 后原子落盘，并按全部根合并吊销集合与最早 next_update。"""
    pki_dir = Path(pki_dir)
    ca_bundles: dict[str, tuple[str, list]] = {}
    for kind, field in (("nodes", "ca_nodes_crt"), ("control", "ca_control_crt")):
        pem = str(data.get(field) or "")
        if not pem:
            continue
        certs = _load_ca_bundle_data(pem.encode())
        if not certs:
            raise ValueError(f"ca response has no certificates: {field}")
        ca_bundles[kind] = (pem, certs)

    updates: list[tuple[str, str, frozenset[int], datetime]] = []
    for kind, field in (("nodes", "nodes_crl"), ("control", "control_crl")):
        pem = str(data.get(field) or "")
        if not pem:
            raise ValueError(f"crl response missing {field}")
        crls = load_pem_crls(pem.encode())
        if not crls:
            raise ValueError(f"crl response has no CRLs: {field}")
        ca_path = pki_dir / CRL_CA_FILES[kind]
        certs = list((ca_bundles.get(kind) or ("", []))[1])
        seen = {cert.fingerprint(hashes.SHA256()) for cert in certs}
        for cert in _load_local_ca_bundle(ca_path):
            if cert.fingerprint(hashes.SHA256()) not in seen:
                certs.append(cert)
                seen.add(cert.fingerprint(hashes.SHA256()))
        revoked: set[int] = set()
        next_update = None
        for crl in crls:
            issuer = next((cert for cert in certs
                           if crl.issuer == cert.subject and crl.is_signature_valid(cert.public_key())),
                          None)
            if issuer is None:
                raise ValueError(f"{field} issuer mismatch or signature mismatch")
            revoked.update(entry.serial_number for entry in crl)
            if next_update is None or crl.next_update_utc < next_update:
                next_update = crl.next_update_utc
        updates.append((kind, pem, frozenset(revoked), next_update))

    for kind, (pem, _) in ca_bundles.items():
        _write_text(pki_dir / CRL_CA_FILES[kind], pem, pki_dir)
    for kind, pem, revoked, next_update in updates:
        _write_text(pki_dir / f"{kind}.crl", pem, pki_dir)
        store.update_many(kind, revoked, next_update)


def refresh_once(client, pki_dir: Path, store: CrlStore) -> None:
    write_crls(Path(pki_dir), client.fetch_crls(), store)


def _initial_fetch(client, pki_dir: Path, store: CrlStore,
                   retries: int = 5, delay: float = 2.0) -> bool:
    """初始拉取：短重试吸收控制面/nginx 启动期的 502，仍失败则交周期刷新。

    周期刷新开启时由刷新线程调用：服务先起来（入站 fail-closed），重试不占启动路径，
    避免控制面晚就绪把组件启动阻塞成一次性的永久失败。周期刷新被关闭时没有线程可交棒，
    只能在调用方做一次有界重试。"""
    for attempt in range(1, max(1, retries) + 1):
        try:
            refresh_once(client, pki_dir, store)
            log.info("crl: initial fetch ok (%s)", store.describe())
            return True
        except Exception as exc:
            log.warning("crl: initial fetch %d/%d failed: %s", attempt, retries, exc)
            if attempt < retries and delay > 0:
                threading.Event().wait(delay)
    log.warning("crl: initial fetch failed, inbound fails closed until periodic refresh succeeds")
    return False


def trust_bundle_digest(pki_dir: Path) -> str:
    """两份 CA 信任包的内容摘要；变化意味着入站 TLS 的信任根集合变了。"""
    digest = hashlib.sha256()
    for kind in sorted(CRL_CA_FILES):
        digest.update(kind.encode())
        try:
            digest.update((Path(pki_dir) / CRL_CA_FILES[kind]).read_bytes())
        except FileNotFoundError:
            pass
    return digest.hexdigest()


def exec_restart(module: str):
    """重新执行本进程；入站 SSLContext 只能在启动时加载 CA，故靠进程重建生效。"""
    def _restart() -> None:
        log.warning("trust bundle changed; re-exec %s to load new CA roots", module)
        logging.shutdown()
        os.execv(sys.executable, [sys.executable, "-m", module])
    return _restart


def _watch_trust_digest(pki_dir: Path, state: dict, on_change) -> None:
    current = trust_bundle_digest(pki_dir)
    if current == state["digest"]:
        return
    state["digest"] = current
    if on_change is None:
        log.warning("trust bundle changed; restart required to load new CA roots")
        return
    on_change()


def start_refresh_thread(client, pki_dir: Path, store: CrlStore,
                         on_trust_change=None) -> threading.Thread | None:
    """后台初始重试 + 周期刷新；初始失败不退出（degraded，入站 fail-closed）。

    信任包变化时调用 on_trust_change：运行中的入站 SSLContext 无法热加载 CA，
    组件据此重建进程（见 exec_restart）。CRL 仍由应用层热更新，不触发重建。
    """
    try:
        interval = int(os.environ.get(REFRESH_ENV, DEFAULT_REFRESH_SECONDS))
    except ValueError:
        interval = DEFAULT_REFRESH_SECONDS
    state = {"digest": trust_bundle_digest(pki_dir)}
    if interval <= 0:
        log.warning("crl: refresh disabled (%s=%s)", REFRESH_ENV, interval)
        _initial_fetch(client, pki_dir, store)
        _watch_trust_digest(pki_dir, state, on_trust_change)
        return None

    def _loop() -> None:
        _initial_fetch(client, pki_dir, store)
        _watch_trust_digest(pki_dir, state, on_trust_change)
        while True:
            threading.Event().wait(interval)
            try:
                refresh_once(client, pki_dir, store)
            except Exception as exc:
                log.warning("crl: refresh failed: %s", exc)
            _watch_trust_digest(pki_dir, state, on_trust_change)

    thread = threading.Thread(target=_loop, name="crl-refresh", daemon=True)
    thread.start()
    return thread


def build_server_context(pki_dir: Path, ca_file: str) -> ssl.SSLContext:
    """服务端 mTLS 上下文：强制客户端证书链，CRL 由应用层校验（可热更新）。"""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(Path(pki_dir) / "serving.crt"),
                        str(Path(pki_dir) / "serving.key"))
    ctx.load_verify_locations(str(Path(pki_dir) / ca_file))
    ctx.verify_mode = ssl.CERT_REQUIRED
    # docker-proxy（userland proxy）对 TLS1.3 客户端证书握手有兼容问题，保持 1.2
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    return ctx
