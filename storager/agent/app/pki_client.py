"""组件 PKI 客户端。

职责：首次启动引导（bootstrap token → /enroll 换证书）+ 证书轮换（现有 client cert
mTLS → /renew），并把 CA/证书落盘到 pki_dir。调用时机：uvicorn 起服务前（模块导入
时），证书未就绪则进程退出（无证书不启动）。

证书布局（pki_dir 由容器挂载持久化）：
  ca-control.crt  控制面客户端证书的信任锚（uvicorn --ssl-ca-certs）
  ca-nodes.crt    同伴组件证书的信任锚（agent → nvmet-host）
  client.crt/key   client cert（本组件身份：向 cp renew、向 nvmet-host 认证）
  serving.crt/key  serving cert（本组件 TLS 服务端）

enroll 凭据 = 绑定本 agent_id 的 bootstrap token（独立凭据文件 agent.token）；
nvmet-host 派生凭据随本组件 enroll/renew 响应下发并落盘（nvmet-host.token）；
renew 凭据 = 现有 client cert（mTLS，nginx 按 issuer 判定 class=component）。
"""

import datetime as _dt
import ipaddress
import json
import logging
import os
import re
import secrets
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

log = logging.getLogger("agent")

RENEW_THRESHOLD = 0.2  # 剩余生命周期低于该比例触发轮换（控制面可经 enroll/renew 下发覆盖）
POLICY_FILENAME = "policy.json"  # 控制面下发的组件策略（renew_threshold）
PUBLIC_NODES_CRL_PATH = "/crl/nodes.crl"
CRL_FETCH_TIMEOUT = 3.0
SELF_CHECK_ENV = "HEXCHORA_PKI_SELF_CHECK"

# 后端 ISO 光驱能力（与各 backend capabilities() 的 cd 字段一致）：stgt 支持，lio/nvmet 不支持。
# agent 引导时随 enroll 上报，控制面自动登记据此推导 role.cd 与标签。
BACKEND_CD_CAPABILITY = {"stgt": True, "lio": False, "nvmet": False}


def _load_pem_crls(data: bytes) -> list[x509.CertificateRevocationList]:
    text = data.decode("utf-8", errors="strict")
    blocks = re.findall(r"-----BEGIN X509 CRL-----.*?-----END X509 CRL-----", text, re.S)
    return [x509.load_pem_x509_crl(block.encode()) for block in blocks]


def _load_ca_bundle(path: Path) -> list:
    text = path.read_text(encoding="utf-8")
    blocks = re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", text, re.S)
    return [x509.load_pem_x509_certificate(block.encode()) for block in blocks]


def _san(value: str):
    try:
        return x509.IPAddress(ipaddress.ip_address(value))
    except ValueError:
        return x509.DNSName(value)


def _build_csr(key, cn: str, sans: list[str]) -> bytes:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    builder = x509.CertificateSigningRequestBuilder().subject_name(name)
    if sans:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([_san(s) for s in sans]), critical=False)
    return builder.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)


def _gen_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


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


def _write_pem(path: Path, data: bytes) -> None:
    """原子写 PEM；私钥从创建瞬间就是 0600（不留写后 chmod 的宽权限窗口）。"""
    _atomic_write_bytes(path, data, 0o600)
    os.chmod(path, 0o600 if path.name.endswith(".key") else 0o644)


def _renew_threshold(pki_dir: Path) -> float:
    """控制面下发的轮换阈值（policy.json）；缺失/非法回落内置默认。"""
    try:
        doc = json.loads((Path(pki_dir) / POLICY_FILENAME).read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            return RENEW_THRESHOLD
        value = float(doc.get("renew_threshold"))
    except (OSError, ValueError, TypeError):
        return RENEW_THRESHOLD
    return value if 0 < value <= 1 else RENEW_THRESHOLD


def _cert_remaining_ratio(cert_path: Path) -> float | None:
    """证书剩余生命周期比例；文件缺失/损坏/未生效返回 None。"""
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    except (OSError, ValueError):
        return None
    now = _dt.datetime.now(_dt.timezone.utc)
    if now < cert.not_valid_before_utc or now >= cert.not_valid_after_utc:
        return None
    total = (cert.not_valid_after_utc - cert.not_valid_before_utc).total_seconds()
    left = (cert.not_valid_after_utc - now).total_seconds()
    if total <= 0:
        return None
    return left / total


def _cert_key_matches(cert_path: Path, key_path: Path) -> bool:
    """证书与私钥存在、可解析且公钥一致。"""
    try:
        cert = x509.load_pem_x509_certificate(Path(cert_path).read_bytes())
        key = serialization.load_pem_private_key(Path(key_path).read_bytes(), password=None)
        cert_pub = cert.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        key_pub = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    except Exception:
        return False
    return cert_pub == key_pub


def _cert_key_pair_ready(cert_path: Path, key_path: Path, threshold: float) -> bool:
    ratio = _cert_remaining_ratio(cert_path)
    return (ratio is not None and ratio > threshold
            and _cert_key_matches(cert_path, key_path))


def _serving_san_matches(cert_path: Path, expected: list[str]) -> bool:
    """serving 证书的 SAN 是否覆盖当前期望的身份（空期望表示不约束）。"""
    if not expected:
        return True
    try:
        cert = x509.load_pem_x509_certificate(Path(cert_path).read_bytes())
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except (OSError, ValueError, x509.ExtensionNotFound):
        return False
    dns_names = {name.lower() for name in san.get_values_for_type(x509.DNSName)}
    ip_addrs = set(san.get_values_for_type(x509.IPAddress))
    for value in expected:
        try:
            addr = ipaddress.ip_address(value)
        except ValueError:
            if value.lower() not in dns_names:
                return False
        else:
            if addr not in ip_addrs:
                return False
    return True


class PkiClient:
    """组件证书引导/轮换客户端。cp_base 为控制面 nginx 入口（按声明填写可达管理地址，IPv6 带方括号）。"""

    def __init__(self, agent_id: str, component: str, pki_dir: Path,
                 cp_base: str, cp_ca: Path | None, bootstrap_token: str | None,
                 advertise_url: str | None = None, storager_ip: str | None = None,
                 capabilities: dict | None = None,
                 derived_token_file: Path | None = None):
        self.component = component          # agent | nvmet-host（与控制面 COMPONENT_PREFIX 键一致）
        self.agent_id = agent_id
        # CN 前缀：nvmet-host → nvmet（与控制面 sign_component_certs 的规则一致）
        self.prefix = "nvmet" if component == "nvmet-host" else component
        self.cn = f"{self.prefix}-{agent_id}"
        self.pki_dir = Path(pki_dir)
        self.cp_base = cp_base.rstrip("/")
        self.cp_ca = cp_ca          # nginx 服务器证书（自签，作为信任根）
        self.bootstrap_token = bootstrap_token
        self.advertise_url = (advertise_url or "").strip()  # 自动登记时写入 agents.yml
        self.storager_ip = (storager_ip or "").strip()  # 数据面 IP：自动登记必须可路由
        self.capabilities = capabilities or {}  # 后端能力摘要（backend/cd），自动登记时推导角色/标签
        # nvmet-host 派生凭据落盘路径（仅 agent 组件）：控制面按 backend=nvmet 能力签发
        # 随 enroll/renew 响应下发，本组件写入供 nvmet-host 容器引导（compose 共享目录）
        self.derived_token_file = Path(derived_token_file) if derived_token_file else None

    def _expected_serving_sans(self) -> list[str]:
        """控制面按登记的 base_url 主机名签发 serving SAN；这里以声明地址作本地基线。"""
        if not self.advertise_url:
            return []
        try:
            host = urlsplit(self.advertise_url).hostname or ""
        except ValueError:
            host = ""
        return [host] if host else []

    def ready(self) -> bool:
        """四件套存在、可解析、证书/私钥配对且剩余生命周期高于阈值，SAN 匹配当前身份，并有两个信任锚。"""
        threshold = _renew_threshold(self.pki_dir)
        return (_cert_key_pair_ready(self.pki_dir / "client.crt",
                                     self.pki_dir / "client.key", threshold)
                and _cert_key_pair_ready(self.pki_dir / "serving.crt",
                                         self.pki_dir / "serving.key", threshold)
                and _serving_san_matches(self.pki_dir / "serving.crt",
                                         self._expected_serving_sans())
                and (self.pki_dir / "ca-control.crt").is_file()
                and (self.pki_dir / "ca-nodes.crt").is_file())

    def ensure(self, force_renew: bool = False) -> None:
        """引导或轮换证书（进程启动时调用）。已就绪则跳过；force_renew 时证书在也重签
        （agent 用于 nvmet-host 派生凭据缺失时主动刷新，renew 响应带新派生 token）。

        吊销自检：本地证书文件仍在时也不能直接信任——先读公开 nodes.crl 比对本组件
        client/serving 序列号；命中则用本地 bootstrap token 重新 enroll（证书已被吊销，
        renew 必然失败）。无可用 token 时快速失败并给出恢复命令。"""
        has_cert = (self.pki_dir / "client.crt").exists()
        # 自检先于 ready/force_renew 分支：join 删除派生凭据会触发 force_renew，
        # 但被吊销的证书 renew 会被 nginx 在握手层拒绝（400），必须先识别吊销。
        revoked = has_cert and self._self_revoked()
        if revoked:
            log.warning("pki: certificate revoked; re-enrolling (cn=%s)", self.cn)
        elif self.ready() and not force_renew:
            log.info("pki: client cert ok (cn=%s)", self.cn)
            return
        if has_cert:
            if revoked:
                self._bootstrap_after_revocation()
                return
            if not self._cert_unusable() and not _cert_key_matches(
                    self.pki_dir / "client.crt", self.pki_dir / "client.key"):
                log.warning("pki: client certificate/key mismatch; bootstrap enrolling (cn=%s)", self.cn)
                try:
                    self._enroll(renew=False)
                except RuntimeError as exc:
                    raise RuntimeError(
                        "component certificate material is inconsistent; issue a new bootstrap "
                        f"token and re-join: {exc}") from None
                return
            if self._cert_unusable():
                log.warning("pki: client cert expired or not yet valid; bootstrap enrolling (cn=%s)", self.cn)
                try:
                    self._enroll(renew=False)
                except RuntimeError as exc:
                    raise RuntimeError(
                        f"component certificate is expired or not yet valid; issue a new bootstrap token and "
                        f"re-join: {exc}") from None
                return
            log.warning("pki: renewing client cert (cn=%s, force=%s)", self.cn, force_renew)
            try:
                self._enroll(renew=True)
            except RuntimeError as exc:
                # 旧信任根/证书被拒时回退到 bootstrap enroll：CA 收紧后节点不能
                # 再用旧证书换新证书，但绑定 token 仍允许重新加入。
                if "HTTP 401" in str(exc) or "HTTP 403" in str(exc):
                    log.warning("pki: renew rejected (%s); falling back to bootstrap enroll", exc)
                    self._enroll(renew=False)
                else:
                    raise
        else:
            log.info("pki: no client cert, enrolling (cn=%s)", self.cn)
            self._enroll(renew=False)

    def _bootstrap_after_revocation(self) -> None:
        """证书已吊销：跳过 renew，直接用本地 bootstrap token 重新 enroll。"""
        try:
            self._enroll(renew=False)
        except RuntimeError as exc:
            raise RuntimeError(
                "component certificate revoked; issue a new bootstrap token "
                f"(hexchora token create --agent-id {self.agent_id}) and run "
                "hexchora join with that token: " + str(exc)) from None

    def _cert_unusable(self) -> bool:
        return _cert_remaining_ratio(self.pki_dir / "client.crt") is None

    def _self_revoked(self) -> bool:
        """读公开 nodes.crl，判断本组件任一本证书的序列号是否已被吊销。

        被吊销证书无法通过 mTLS 的 /api/cp/enroll/crl 自取 CRL，故使用无客户端证书的
        公开端点。拉取/验签/有效期任一不可信时返回 False（沿用原有启动行为），
        仅当 CRL 可验证且命中序列号时才触发重新 enroll。"""
        if os.environ.get(SELF_CHECK_ENV) == "0":
            return False
        crls = self._fetch_public_crls()
        if crls is None:
            return False
        for name in ("client.crt", "serving.crt"):
            path = self.pki_dir / name
            try:
                cert = x509.load_pem_x509_certificate(path.read_bytes())
            except (OSError, ValueError):
                continue
            if any(crl.get_revoked_certificate_by_serial_number(cert.serial_number) is not None
                   for crl in crls):
                log.warning("pki: %s serial %x is revoked", name, cert.serial_number)
                return True
        return False

    def _fetch_public_crls(self):
        ca_path = self.pki_dir / "ca-nodes.crt"
        try:
            cas = _load_ca_bundle(ca_path)
        except (OSError, ValueError):
            log.warning("pki: cannot load %s for revocation self-check", ca_path)
            return None
        try:
            req = urllib.request.Request(
                f"{self.cp_base}{PUBLIC_NODES_CRL_PATH}", method="GET")
            with urllib.request.urlopen(
                    req, context=self._cp_context(False), timeout=CRL_FETCH_TIMEOUT) as resp:
                crls = _load_pem_crls(resp.read())
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("pki: revocation self-check skipped (%s)", exc)
            return None
        if not crls:
            log.warning("pki: public CRL bundle is empty; ignoring")
            return None
        now = _dt.datetime.now(_dt.timezone.utc)
        for crl in crls:
            if not any(crl.issuer == ca.subject and crl.is_signature_valid(ca.public_key())
                       for ca in cas):
                log.warning("pki: public CRL issuer/signature mismatch; ignoring")
                return None
            if crl.next_update_utc is None or crl.next_update_utc <= now:
                log.warning("pki: public CRL is stale; ignoring")
                return None
        return crls

    # ---- 内部 ----

    def _enroll(self, renew: bool) -> None:
        key = _gen_key()
        serving_key = _gen_key()
        payload = {
            "agent_id": self.agent_id,
            "component": self.component,
            "csr_client": _build_csr(key, self.cn, []).decode(),
            "csr_serving": _build_csr(serving_key, self.cn, []).decode(),
            # 控制面可达地址（声明 spec.agent.advertiseUrl）：控制面自动登记时写入 agents.yml
            "base_url": self.advertise_url,
            # 数据面 IP（声明 spec.agent.storagerIp）：自动登记要求是 IP，主机名回退会被拒绝
            "storager_ip": self.storager_ip or None,
            # 自身能力摘要（声明 spec.agent.backend → cd 能力）：控制面自动登记推导 role.cd 与标签
            "capabilities": self.capabilities,
        }
        headers = {"Content-Type": "application/json"}
        context = self._cp_context(renew)
        if not renew:
            if not self.bootstrap_token:
                raise RuntimeError("no bootstrap token and no client cert: cannot enroll")
            headers["Authorization"] = f"Bearer {self.bootstrap_token}"
        req = urllib.request.Request(
            f"{self.cp_base}/api/cp/enroll{'/renew' if renew else ''}",
            data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, context=context, timeout=15) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"pki enroll failed: HTTP {exc.code}: {detail}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"pki enroll unreachable: {exc}") from None

        certs = data.get("certificates", {})
        if "client.crt" not in certs or "serving.crt" not in certs:
            raise RuntimeError(f"pki enroll: unexpected response: {sorted(data.keys())}")
        for field in ("ca_nodes_crt", "ca_control_crt"):
            if not data.get(field):
                raise RuntimeError(f"pki enroll: missing trust anchor {field}")
        _write_pem(self.pki_dir / "client.key", key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption()))
        _write_pem(self.pki_dir / "serving.key", serving_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption()))
        _write_pem(self.pki_dir / "client.crt", certs["client.crt"].encode())
        _write_pem(self.pki_dir / "serving.crt", certs["serving.crt"].encode())
        _write_pem(self.pki_dir / "ca-nodes.crt", data["ca_nodes_crt"].encode())
        _write_pem(self.pki_dir / "ca-control.crt", data["ca_control_crt"].encode())
        # 轮换阈值随 enroll/renew 下发（控制面 spec.pki.renewThreshold）：供后续启动判定
        threshold = data.get("renew_threshold")
        if isinstance(threshold, (int, float)) and 0 < float(threshold) <= 1:
            _atomic_write_bytes(
                self.pki_dir / POLICY_FILENAME,
                (json.dumps({"renew_threshold": float(threshold)}) + "\n").encode("utf-8"),
                0o644)
        # nvmet-host 派生凭据落盘（agent 组件）：控制面按 backend=nvmet 能力签发随响应
        # 下发；写入共享凭据目录供 nvmet-host 容器引导（缺失响应 = 非 nvmet 后端/旧控制面）
        if self.derived_token_file and data.get("nvmet_token"):
            _write_token(self.derived_token_file, data["nvmet_token"])
            log.info("pki: derived nvmet-host bootstrap token written (%s)", self.derived_token_file)
        log.info("pki: %s done (cn=%s)", "renew" if renew else "enroll", self.cn)

    def _cp_context(self, with_client_cert: bool) -> ssl.SSLContext:
        """访问控制面的 TLS 上下文：信任 nginx 自签服务器证书（TOFU 模式）。

        挂载 server.crt 即固定信任该证书本体（自签证书同时充当自己的信任根），
        hostname 校验已无意义（证书 SAN 由声明管理地址决定），故关闭；
        renew 时带本组件 client cert（nginx 该路径强制 mTLS 校验）。
        cp_base 中的带方括号 IPv6 主机原样进入 URL，由标准库解析。"""
        context = ssl.create_default_context(cafile=str(self.cp_ca)) if self.cp_ca \
            else ssl.create_default_context()
        context.check_hostname = False
        if with_client_cert:
            context.load_cert_chain(
                str(self.pki_dir / "client.crt"), str(self.pki_dir / "client.key"))
        return context

    def fetch_crls(self) -> dict:
        """拉取 nodes/control 吊销表（组件 mTLS；节点定期刷新用）。"""
        req = urllib.request.Request(f"{self.cp_base}/api/cp/enroll/crl", method="GET")
        try:
            with urllib.request.urlopen(
                    req, context=self._cp_context(True), timeout=15) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"crl fetch failed: HTTP {exc.code}: {detail}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"crl fetch unreachable: {exc}") from None
        for field in ("nodes_crl", "control_crl", "next_update"):
            if not data.get(field):
                raise RuntimeError(f"crl fetch: missing {field}")
        return data


def _read_bootstrap_token(path: Path) -> str | None:
    """读取引导凭据文件（缺失/空返回 None）。"""
    try:
        value = path.read_text(encoding="utf-8").strip()
        return value or None
    except OSError:
        return None


def _write_token(path: Path, token: str) -> None:
    """原子写引导凭据文件（0600 从创建瞬间生效，与 join 写入权限一致）。"""
    _atomic_write_bytes(Path(path), (token.strip() + "\n").encode("utf-8"), 0o600)


def build_client() -> PkiClient:
    """按节点声明装配 PkiClient（不触发 enroll/renew；CRL 刷新复用同一配置）。"""
    from .config import (CONFIG, DEFAULT_BOOTSTRAP_TOKEN_FILE, DEFAULT_CP_CA,
                         DEFAULT_NVMET_BOOTSTRAP_TOKEN_FILE, DEFAULT_PKI_DIR,
                         NODE_ID)
    spec = CONFIG.spec
    backend = spec.agent.backend
    capabilities = {"backend": backend, "cd": BACKEND_CD_CAPABILITY.get(backend, False)}
    return PkiClient(
        NODE_ID, "agent", Path(DEFAULT_PKI_DIR), spec.control_plane.url,
        Path(DEFAULT_CP_CA),
        _read_bootstrap_token(Path(DEFAULT_BOOTSTRAP_TOKEN_FILE)),
        spec.agent.advertise_url or None, spec.agent.storager_ip or None, capabilities,
        derived_token_file=Path(DEFAULT_NVMET_BOOTSTRAP_TOKEN_FILE))


def ensure_pki() -> None:
    """模块级入口：从节点配置（hexchora.yaml）+ 引导凭据文件装配并执行引导/轮换。

    绑定 agent_id 的 bootstrap token 在独立凭据文件（compose 挂载，join 写入）；nvmet-host 派生
    凭据随 enroll/renew 响应下发落盘（backend=nvmet 时）；派生凭据缺失（历史部署迁移
    清除等）→ 证书在也强制 renew 一次以重新派生。"""
    from .config import CONFIG, DEFAULT_NVMET_BOOTSTRAP_TOKEN_FILE
    backend = CONFIG.spec.agent.backend
    force_renew = (backend == "nvmet"
                   and not Path(DEFAULT_NVMET_BOOTSTRAP_TOKEN_FILE).is_file())
    build_client().ensure(force_renew=force_renew)
