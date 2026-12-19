"""引导链脚本链探针：对内部 nginx 的 /tftp/ 路径发 HEAD，叶子证书精确钉定。"""

from __future__ import annotations

import concurrent.futures
import http.client
import ssl
from pathlib import Path
from urllib.parse import urlparse

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from ..core.config import settings


def _safe_probe_paths(paths) -> list[str]:
    out = []
    for path in paths:
        if not isinstance(path, str) or not path.startswith("/tftp/"):
            continue
        if ".." in path or "?" in path or "#" in path or "\n" in path or "\r" in path:
            continue
        if path not in out:
            out.append(path)
    return out


def _pinned_certificate(cert_dir: str | Path | None = None) -> bytes | None:
    directory = Path(cert_dir) if cert_dir is not None else Path(settings.cert_dir)
    cert_path = directory / "server.crt"
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    except (OSError, ValueError):
        return None
    return cert.public_bytes(serialization.Encoding.DER)


def _pinned_context() -> ssl.SSLContext:
    # Exact leaf pinning happens after the handshake; chain verification would
    # abort before the pin comparison and hide pin_certificate_mismatch.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _head_once(base_url: str, path: str, server_cert_dir: Path, timeout: float) -> tuple[bool | None, str | None]:
    expected_der = _pinned_certificate(server_cert_dir)
    if expected_der is None:
        return None, "pin_certificate_missing"
    try:
        context = _pinned_context()
    except (OSError, ssl.SSLError):
        return None, "pin_certificate_invalid"
    parsed = urlparse(base_url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not host:
        return None, "probe_target_invalid"
    conn = None
    try:
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
            conn.connect()
            peer = conn.sock.getpeercert(binary_form=True) if conn.sock else None
            if peer != expected_der:
                return None, "pin_certificate_mismatch"
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
            conn.connect()
        conn.request("HEAD", path, headers={"Host": parsed.netloc})
        response = conn.getresponse()
        ok = 200 <= response.status < 300
        response.read()
        return ok, None
    except (OSError, ssl.SSLError, http.client.HTTPException):
        return None, "probe_unavailable"
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def probe_paths(
    paths,
    *,
    base_url: str | None = None,
    cert_dir: str | Path | None = None,
    timeout: float | None = None,
) -> tuple[dict[str, bool | None], str | None]:
    """返回 ({path: true/false/null}, probe_code)；路径只接受 /tftp/ 开头的安全路径。"""
    clean = _safe_probe_paths(paths)
    if not clean:
        return {}, None
    target = base_url or settings.boot_probe_base
    server_cert_dir = Path(cert_dir) if cert_dir is not None else Path(settings.cert_dir)
    wait = settings.boot_probe_timeout if timeout is None else timeout
    results: dict[str, bool | None] = {}
    code: str | None = None

    def one(path: str):
        return path, _head_once(target, path, server_cert_dir, wait)

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(clean))) as pool:
        for path, (value, err) in pool.map(one, clean):
            results[path] = value
            if err and code is None:
                code = err
    return results, code
