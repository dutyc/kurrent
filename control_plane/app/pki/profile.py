"""spec.crypto 的派生：签发算法选择与 nginx TLS 片段渲染。

策略是唯一权威：CA/叶证书算法、摘要与 TLS 协议/组均从这里读取；
本模块不保存状态，nginx 片段由控制面启动时原子写入状态根，nginx 只读挂载。
"""

from __future__ import annotations

import datetime as _dt
import os
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from .common import _align_owner
from ..core.config_schema import parse_san_entries

_HASHES = {"sha256": hashes.SHA256, "sha384": hashes.SHA384}
_TLS_CIPHERS = (
    "ECDHE-RSA-AES128-GCM-SHA256:ECDHE-RSA-AES256-GCM-SHA384:"
    "ECDHE-RSA-AES128-SHA256:AES128-GCM-SHA256"
)
_SNIPPETS = {"management": "tls-management.conf", "boot": "tls-boot.conf"}
_HTTP_REDIRECT_SNIPPET = "http-redirect.conf"
_LISTEN_SNIPPET_FILES = {
    "http": "listen-http.conf",
    "https": "listen-https.conf",
    "boot": "listen-boot.conf",
}


def _crypto():
    from ..core import config
    return config.CONFIG.spec.crypto


def digest(name: str | None = None):
    """按策略选择摘要对象；未指定时取允许集第一项。"""
    allowed = _crypto().signatures.hashes
    chosen = name or allowed[0]
    if chosen not in allowed:
        raise ValueError(f"hash {chosen} is not in the allowed set")
    return _HASHES[chosen]()


def digest_name() -> str:
    return _crypto().signatures.hashes[0]


def leaf_key_kind() -> str:
    """生成叶密钥时采用的密钥类型（允许集第一项；两者都已实现）。"""
    return _crypto().signatures.leaf_keys[0]


def generate_leaf_key():
    kind = leaf_key_kind()
    if kind == "rsa-2048":
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)
    if kind == "ecdsa-p256":
        return ec.generate_private_key(ec.SECP256R1())
    raise ValueError(f"unsupported leaf key kind: {kind}")


def generate_ca_key():
    kind = _crypto().signatures.ca_keys[0]
    if kind == "rsa-3072":
        return rsa.generate_private_key(public_exponent=65537, key_size=3072)
    raise ValueError(f"unsupported CA key kind: {kind}")


def csr_key_allowed(public_key) -> bool:
    """CSR 公钥是否落在叶密钥允许集内；类型与曲线均按策略严格匹配。"""
    allowed = _crypto().signatures.leaf_keys
    if isinstance(public_key, rsa.RSAPublicKey):
        return public_key.key_size >= 2048 and "rsa-2048" in allowed
    if isinstance(public_key, ec.EllipticCurvePublicKey):
        return isinstance(public_key.curve, ec.SECP256R1) and "ecdsa-p256" in allowed
    return False


def _tls_face(name: str):
    return getattr(_crypto().tls, name)


def render_tls_snippet(face: str) -> str:
    """渲染某一 TLS 面（management/boot）的 nginx 指令片段。"""
    policy = _tls_face(face)
    protocols = "TLSv1.3" if policy.min_version == "1.3" else "TLSv1.2 TLSv1.3"
    lines = [
        f"# generated from spec.crypto.tls.{face}; do not edit",
        f"ssl_protocols {protocols};",
        f"ssl_ciphers {_TLS_CIPHERS};",
        "ssl_prefer_server_ciphers on;",
    ]
    if policy.kex_groups:
        lines.append(f"ssl_conf_command Groups {':'.join(policy.kex_groups)};")
    return "\n".join(lines) + "\n"


def write_tls_snippets(pki_dir: Path) -> dict[str, Path]:
    """原子写入两个面的 nginx 片段（nginx 只读挂载 nginx/ 目录）。"""
    target_dir = Path(pki_dir) / "nginx"
    target_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    for face, name in _SNIPPETS.items():
        path = target_dir / name
        tmp = path.with_suffix(".conf.tmp")
        tmp.write_text(render_tls_snippet(face), encoding="utf-8")
        os.chmod(tmp, 0o644)
        _align_owner(tmp)
        os.replace(tmp, path)
        written[face] = path
    return written


def snippet_path(pki_dir: Path, face: str) -> Path:
    return Path(pki_dir) / "nginx" / _SNIPPETS[face]


def deprecation_warnings(now: _dt.date | None = None) -> list[str]:
    """允许集里已过弃用日期的算法：返回告警文本（只告警，不阻断签发）。"""
    today = now or _dt.date.today()
    warnings: list[str] = []
    for entry in _crypto().signatures.deprecate:
        due = _dt.date.fromisoformat(entry.at)
        if today >= due:
            warnings.append(
                f"algorithm {entry.algorithm} passed its deprecation date {entry.at} "
                "and is still in spec.crypto allowlists")
    return warnings


def render_listen_snippet(port: int, ssl: bool, *, ipv4: bool, ipv6: bool) -> str:
    """按声明的地址族渲染 nginx listen 片段；仅输出已声明族的监听行。"""
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("listen port must be an integer in 1..65535")
    if not ipv4 and not ipv6:
        raise ValueError("at least one address family must be declared")
    suffix = " ssl" if ssl else ""
    lines = ["# generated from spec.networking address families; do not edit"]
    if ipv4:
        lines.append(f"listen {port}{suffix};")
    if ipv6:
        lines.append(f"listen [::]:{port}{suffix} ipv6only=on;")
    return "\n".join(lines) + "\n"


def write_listen_snippets(pki_dir: Path) -> dict[str, Path]:
    """原子写入 http/https/boot 三个 listen 片段（仅包含声明的地址族）。"""
    from ..core.config import CONFIG, settings

    networking = CONFIG.spec.networking
    ipv4 = networking.ipv4 is not None
    ipv6 = networking.ipv6 is not None
    specs = (
        ("http", 80, False),
        ("https", settings.https_port, True),
        ("boot", settings.boot_https_port, True),
    )
    target_dir = Path(pki_dir) / "nginx"
    target_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    for key, port, ssl in specs:
        path = target_dir / _LISTEN_SNIPPET_FILES[key]
        tmp = path.with_suffix(".conf.tmp")
        tmp.write_text(render_listen_snippet(port, ssl, ipv4=ipv4, ipv6=ipv6),
                       encoding="utf-8")
        os.chmod(tmp, 0o644)
        _align_owner(tmp)
        os.replace(tmp, path)
        written[key] = path
    return written


def render_http_redirect_snippet(san: str, https_port: int) -> str:
    """渲染 HTTP→HTTPS 重定向片段：仅允许证书 SAN 中的主机名/IP，其余直接断开。

    外部 HTTPS 端口非 443 时重定向目标带端口；通配 DNS 用精确字节转义的正则匹配。"""
    port = int(https_port)
    suffix = "" if port == 443 else f":{port}"
    lines = [
        "# generated from spec.serverCert.san and HEXCHORA_HTTPS_PORT; do not edit",
    ]
    for kind, value in parse_san_entries(san):
        if kind == "DNS":
            if value.startswith("*."):
                rest = value[2:].lower().replace(".", r"\.")
                lines.append(
                    rf'if ($host ~* "^[^.]+\.{rest}$") {{ return 301 https://$host{suffix}$request_uri; }}'
                )
            else:
                lowered = value.lower()
                lines.append(
                    f'if ($host = "{lowered}") {{ return 301 https://$host{suffix}$request_uri; }}'
                )
            continue
        if ":" in value:
            escaped = value.lower().replace(".", r"\.")
            lines.append(
                rf'if ($host ~* "^\[?{escaped}\]?$") {{ return 301 https://[{value.lower()}]{suffix}$request_uri; }}'
            )
        else:
            lines.append(
                f'if ($host = "{value.lower()}") {{ return 301 https://$host{suffix}$request_uri; }}'
            )
    lines.append("return 444;")
    return "\n".join(lines) + "\n"


def write_http_redirect_snippet(pki_dir: Path) -> Path:
    from ..core.config import settings
    target_dir = Path(pki_dir) / "nginx"
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / _HTTP_REDIRECT_SNIPPET
    tmp = path.with_suffix(".conf.tmp")
    tmp.write_text(render_http_redirect_snippet(settings.cert_san, settings.https_port),
                   encoding="utf-8")
    os.chmod(tmp, 0o644)
    _align_owner(tmp)
    os.replace(tmp, path)
    return path
