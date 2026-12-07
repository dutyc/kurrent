"""pki 子模块：ca。

每类 CA 是一组根：一个 active 根与零到多个 retiring 根。active 根签发新证书；
retiring 根停止签发、继续进入信任包并签自己的 CRL，直到显式下线。活跃根通过
`ca/<kind>/ca.crt|ca.key` 两个符号链接指向 `ca/<kind>/roots/<root_id>/`，
现有读取路径不变。
"""

import logging
import os
import re
import shutil

import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from pathlib import Path
import datetime as _dt

from .common import CA_CN_PREFIX, CA_DAYS, CA_FILENAME, CA_KEY_FILENAME, CA_KINDS, _CRL_LOCK
from . import profile as crypto_profile
from .common import _align_owner, _load_cert, _load_key, _write_private, ca_dir

log = logging.getLogger("control-plane")

ROOTS_DIRNAME = "roots"
ROOTS_STATE_FILENAME = "roots.yml"
ROOT_ID_PATTERN = re.compile(r"[0-9a-f]{16,64}")


def _roots_dir(pki_dir: Path, kind: str) -> Path:
    return ca_dir(pki_dir, kind) / ROOTS_DIRNAME


def _state_path(pki_dir: Path, kind: str) -> Path:
    return ca_dir(pki_dir, kind) / ROOTS_STATE_FILENAME


def _root_id(cert) -> str:
    return cert.fingerprint(hashes.SHA256()).hex()[:16]


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _load_state(pki_dir: Path, kind: str) -> dict:
    path = _state_path(pki_dir, kind)
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"invalid CA root state: {path}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("active"), str):
        raise ValueError(f"invalid CA root state: {path}")
    retiring = doc.get("retiring") or {}
    if not isinstance(retiring, dict):
        raise ValueError(f"invalid CA root state: {path}")
    if not ROOT_ID_PATTERN.fullmatch(doc["active"]):
        raise ValueError(f"invalid active CA root id: {doc['active']!r}")
    for root_id, meta in retiring.items():
        if not ROOT_ID_PATTERN.fullmatch(str(root_id)) or not isinstance(meta, dict):
            raise ValueError(f"invalid retiring CA root entry: {root_id!r}")
    return {"active": doc["active"], "retiring": retiring}


def _save_state(pki_dir: Path, kind: str, state: dict) -> None:
    path = _state_path(pki_dir, kind)
    tmp = path.with_suffix(".yml.tmp")
    tmp.write_text(yaml.safe_dump(state, allow_unicode=True, sort_keys=True), encoding="utf-8")
    os.chmod(tmp, 0o600)
    _align_owner(tmp)
    os.replace(tmp, path)


def root_paths(pki_dir: Path, kind: str) -> list[dict]:
    """按状态返回所有根（active 在前）：id、证书/私钥路径、状态与生效时间。"""
    state = _load_state(pki_dir, kind)
    roots: list[dict] = []

    def _append(root_id: str, root_state: str, since: str) -> None:
        directory = _roots_dir(pki_dir, kind) / root_id
        cert_path = directory / CA_FILENAME
        key_path = directory / CA_KEY_FILENAME
        if not cert_path.is_file() or not key_path.is_file():
            raise ValueError(f"CA root {kind}/{root_id} is incomplete")
        roots.append({
            "id": root_id,
            "state": root_state,
            "since": since,
            "cert_path": cert_path,
            "key_path": key_path,
        })

    active_id = state["active"]
    active_cert = _load_cert(_roots_dir(pki_dir, kind) / active_id / CA_FILENAME)
    _append(active_id, "active", active_cert.not_valid_before_utc.isoformat())
    for root_id in sorted(state["retiring"]):
        meta = state["retiring"][root_id]
        since = str(meta.get("since") or "")
        _append(root_id, "retiring", since)
    return roots


def active_root_id(pki_dir: Path, kind: str) -> str:
    """当前活动根的 id；调用前根布局须已建立。"""
    return _load_state(pki_dir, kind)["active"]


def root_files(pki_dir: Path, kind: str, root_id: str) -> tuple[Path, Path]:
    """校验 id 后返回某根的 (cert_path, key_path)；未知根抛 ValueError。"""
    if not ROOT_ID_PATTERN.fullmatch(root_id):
        raise ValueError(f"invalid CA root id: {root_id}")
    for root in root_paths(pki_dir, kind):
        if root["id"] == root_id:
            return root["cert_path"], root["key_path"]
    raise ValueError(f"unknown CA root: {kind}/{root_id}")


def _sync_active_links(pki_dir: Path, kind: str, root_id: str) -> None:
    """把 ca.crt/ca.key 原子替换为指向活跃根的相对符号链接。"""
    base = ca_dir(pki_dir, kind)
    for name in (CA_FILENAME, CA_KEY_FILENAME):
        target = Path(ROOTS_DIRNAME) / root_id / name
        link = base / name
        if link.is_symlink() and os.readlink(link) == str(target):
            continue
        tmp = base / f".{name}.link"
        tmp.unlink(missing_ok=True)
        os.symlink(str(target), tmp)
        os.replace(tmp, link)


def _new_root(kind: str, directory: Path) -> tuple[str, object]:
    """在 directory 下生成一根新 CA；返回 (root_id, cert)。"""
    directory.mkdir(parents=True, exist_ok=True)
    key = crypto_profile.generate_ca_key()
    cn = f"{CA_CN_PREFIX}{kind}"
    serial = x509.random_serial_number()
    # 同一类 CA 的多个根共用 CN（nginx/组件按 CN 判定主体类），subject 必须另有
    # 唯一属性，否则 OpenSSL 在验证链与 CRL 时无法区分同名的两个根。
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, cn),
        x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, f"ca-root-{serial:x}"),
    ])
    now = _dt.datetime.now(_dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(serial)
        .not_valid_before(now - _dt.timedelta(minutes=5))
        .not_valid_after(now + _dt.timedelta(days=CA_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_encipherment=False, content_commitment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(private_key=key, algorithm=crypto_profile.digest())
    )
    _write_private(directory / CA_KEY_FILENAME, key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ))
    cert_path = directory / CA_FILENAME
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    os.chmod(cert_path, 0o644)
    _align_owner(cert_path)
    log.info("pki: generated %s CA (cn=%s, %d days, hash=%s)", kind, cn, CA_DAYS,
             crypto_profile.digest_name())
    from ..auth import audit
    audit.alarm("ca_generated", detail=f"{kind} CA {cn}", route="pki")
    return _root_id(cert), cert


def _unique_root_id(cert, roots_dir: Path) -> str:
    digest = cert.fingerprint(hashes.SHA256()).hex()
    for length in range(16, len(digest) + 1, 4):
        candidate = digest[:length]
        if not (roots_dir / candidate).exists():
            return candidate
    raise ValueError("unable to allocate a unique CA root id")


def _ensure_root_layout(pki_dir: Path, kind: str) -> dict:
    """幂等建立根目录布局；旧单根目录就地迁入 roots/<id>，不改证书内容。"""
    base = ca_dir(pki_dir, kind)
    base.mkdir(parents=True, exist_ok=True)
    roots = _roots_dir(pki_dir, kind)
    roots.mkdir(parents=True, exist_ok=True)
    state_file = _state_path(pki_dir, kind)
    if state_file.exists():
        state = _load_state(pki_dir, kind)
        _sync_active_links(pki_dir, kind, state["active"])
        return state

    cert_path = base / CA_FILENAME
    key_path = base / CA_KEY_FILENAME
    if cert_path.exists() or key_path.exists():
        if not cert_path.is_file() or not key_path.is_file():
            raise ValueError(f"CA material for {kind} is incomplete")
        cert = _load_cert(cert_path)
        root_id = _unique_root_id(cert, roots)
        directory = roots / root_id
        directory.mkdir(parents=True)
        _write_private(directory / CA_KEY_FILENAME, key_path.read_bytes())
        (directory / CA_FILENAME).write_bytes(cert_path.read_bytes())
        os.chmod(directory / CA_FILENAME, 0o644)
        _align_owner(directory / CA_FILENAME)
        state = {"active": root_id, "retiring": {}}
    else:
        staging = roots / ".staging"
        shutil.rmtree(staging, ignore_errors=True)
        root_id, cert = _new_root(kind, staging)
        root_id = _unique_root_id(cert, roots)
        staging.rename(roots / root_id)
        state = {"active": root_id, "retiring": {}}
    _save_state(pki_dir, kind, state)
    _sync_active_links(pki_dir, kind, state["active"])
    for orphan in sorted(p.name for p in roots.iterdir()
                         if p.is_dir() and p.name not in {state["active"], *state["retiring"]}):
        log.warning("pki: ignoring untracked CA root directory %s/%s", kind, orphan)
    return state


def ensure_ca_set(pki_dir: Path) -> dict[str, tuple]:
    """幂等确保三分根；遗留单 CA 在原位提升为 ca-nodes。

    存量组件证书都由旧 CA 签发：把旧 CA 归入 nodes 域，现有 agent/nvmet
    证书继续有效；users/control 两个域新生成，管理证书与控制面客户端证书
    在启动时按 issuer 检测后重签。
    """
    pki_dir = Path(pki_dir)
    with _CRL_LOCK:
        legacy_cert = pki_dir / CA_FILENAME
        legacy_key = pki_dir / CA_KEY_FILENAME
        nodes_dir = ca_dir(pki_dir, "nodes")
        if legacy_cert.exists() and legacy_key.exists() and not nodes_dir.exists():
            nodes_dir.mkdir(parents=True, exist_ok=True)
            os.replace(legacy_cert, nodes_dir / CA_FILENAME)
            os.replace(legacy_key, nodes_dir / CA_KEY_FILENAME)
            log.warning("pki: promoted legacy CA to ca-nodes (existing component certs remain valid)")
        return {kind: ensure_ca(pki_dir, kind) for kind in CA_KINDS}


def ensure_ca(pki_dir: Path, kind: str = "nodes") -> tuple:
    """幂等返回指定域的 active CA (cert, key)。"""
    with _CRL_LOCK:
        _ensure_root_layout(pki_dir, kind)
        base = ca_dir(pki_dir, kind)
        return _load_cert(base / CA_FILENAME), _load_key(base / CA_KEY_FILENAME)


def rotate_ca(pki_dir: Path, kind: str) -> dict:
    """生成新根并设为 active；原 active 转入 retiring。返回新根信息。"""
    with _CRL_LOCK:
        state = _ensure_root_layout(pki_dir, kind)
        old_id = state["active"]
        staging = _roots_dir(pki_dir, kind) / ".staging"
        shutil.rmtree(staging, ignore_errors=True)
        new_id, _ = _new_root(kind, staging)
        new_id = _unique_root_id(_load_cert(staging / CA_FILENAME), _roots_dir(pki_dir, kind))
        staging.rename(_roots_dir(pki_dir, kind) / new_id)
        new_state = {
            "active": new_id,
            "retiring": {
                **state["retiring"],
                old_id: {"since": _now_iso()},
            },
        }
        try:
            _save_state(pki_dir, kind, new_state)
            _sync_active_links(pki_dir, kind, new_id)
        except Exception:
            shutil.rmtree(_roots_dir(pki_dir, kind) / new_id, ignore_errors=True)
            _save_state(pki_dir, kind, state)
            _sync_active_links(pki_dir, kind, state["active"])
            raise
        return {"kind": kind, "previous": old_id, "active": new_id}


def activate_ca(pki_dir: Path, kind: str, root_id: str) -> dict:
    """把某个 retiring 根切回 active（纯策略操作，已签发证书不受影响）。"""
    with _CRL_LOCK:
        state = _ensure_root_layout(pki_dir, kind)
        if root_id == state["active"]:
            return {"kind": kind, "previous": root_id, "active": root_id}
        if root_id not in state["retiring"]:
            raise ValueError(f"unknown retiring CA root: {kind}/{root_id}")
        root_files(pki_dir, kind, root_id)
        previous = state["active"]
        new_state = {
            "active": root_id,
            "retiring": {
                **{k: v for k, v in state["retiring"].items() if k != root_id},
                previous: {"since": _now_iso()},
            },
        }
        try:
            _save_state(pki_dir, kind, new_state)
            _sync_active_links(pki_dir, kind, root_id)
        except Exception:
            _save_state(pki_dir, kind, state)
            _sync_active_links(pki_dir, kind, state["active"])
            raise
        return {"kind": kind, "previous": previous, "active": root_id}


def remove_retiring_ca(pki_dir: Path, kind: str, root_id: str) -> None:
    """删除一个 retiring 根；active 根不可删除。调用方负责未过期叶证书检查。"""
    with _CRL_LOCK:
        state = _ensure_root_layout(pki_dir, kind)
        if root_id == state["active"]:
            raise ValueError("cannot remove the active CA root")
        if root_id not in state["retiring"]:
            raise ValueError(f"unknown retiring CA root: {kind}/{root_id}")
        new_state = {
            "active": state["active"],
            "retiring": {k: v for k, v in state["retiring"].items() if k != root_id},
        }
        _save_state(pki_dir, kind, new_state)
        directory = _roots_dir(pki_dir, kind) / root_id
        shutil.rmtree(directory, ignore_errors=True)
        if directory.exists():
            log.warning("pki: retired CA root files remain on disk: %s/%s", kind, root_id)


def list_ca_roots(pki_dir: Path, kind: str | None = None) -> list[dict]:
    """列出根元数据（供管理面展示）；不含私钥材料。"""
    kinds = (kind,) if kind else CA_KINDS
    result: list[dict] = []
    with _CRL_LOCK:
        for item in kinds:
            state = _ensure_root_layout(pki_dir, item)
            for root in root_paths(pki_dir, item):
                cert = _load_cert(root["cert_path"])
                result.append({
                    "kind": item,
                    "id": root["id"],
                    "state": root["state"],
                    "since": root["since"],
                    "fingerprint": cert.fingerprint(hashes.SHA256()).hex(),
                    "algorithm": _algorithm(cert),
                    "subject": cert.subject.rfc4514_string(),
                    "not_before": cert.not_valid_before_utc.isoformat(),
                    "not_after": cert.not_valid_after_utc.isoformat(),
                })
            if not any(r["id"] == state["active"] for r in result if r["kind"] == item):
                raise ValueError(f"active CA root missing for {item}")
    return result


def _algorithm(cert) -> str:
    key = cert.public_key()
    if isinstance(key, rsa.RSAPublicKey):
        return f"rsa-{key.key_size}"
    if isinstance(key, ec.EllipticCurvePublicKey):
        return "ecdsa-p256" if isinstance(key.curve, ec.SECP256R1) else key.curve.name.lower()
    return key.__class__.__name__


def issuer_root_id(pki_dir: Path, kind: str, cert) -> str:
    """判断证书由哪个根签发；无法匹配返回空串（存量/外部签发）。"""
    for root in root_paths(pki_dir, kind):
        try:
            ca_cert = _load_cert(root["cert_path"])
            cert.verify_directly_issued_by(ca_cert)
            return root["id"]
        except Exception:
            continue
    return ""


def ca_trust_pem(pki_dir: Path, kind: str) -> bytes:
    """某类 CA 的信任包：active + 全部 retiring（active 在前）。"""
    data = []
    for root in root_paths(pki_dir, kind):
        data.append(root["cert_path"].read_bytes())
    return b"".join(data)


def ca_cert_pem(pki_dir: Path, kind: str = "nodes") -> bytes:
    """某类 CA 的信任包（含 retiring 根）；签发只使用 ensure_ca 返回的 active。"""
    with _CRL_LOCK:
        _ensure_root_layout(pki_dir, kind)
        return ca_trust_pem(pki_dir, kind)


def write_nginx_trust_bundle(pki_dir: Path) -> Path:
    """渲染 nginx 与出站客户端信任包。

    - ca-bundle.pem：users + nodes 全量根，nginx 443 客户端证书信任；
    - trust-nodes.pem：nodes 全量根，控制面出站校验组件 serving 证书。
    """
    target_dir = Path(pki_dir) / "nginx"
    target_dir.mkdir(parents=True, exist_ok=True)
    with _CRL_LOCK:
        users = ca_trust_pem(pki_dir, "users")
        nodes = ca_trust_pem(pki_dir, "nodes")
        for name, data in (("ca-bundle.pem", users + nodes), ("trust-nodes.pem", nodes)):
            path = target_dir / name
            tmp = path.with_suffix(".pem.tmp")
            tmp.write_bytes(data)
            os.chmod(tmp, 0o644)
            _align_owner(tmp)
            os.replace(tmp, path)
    return target_dir / "ca-bundle.pem"
