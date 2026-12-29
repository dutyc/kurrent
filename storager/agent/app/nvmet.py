"""nvmet-host 宿主服务客户端（共享卷 UDS + mTLS，stdlib，不新增依赖）。

Agent 是 nvmet-host 的唯一调用方：通过本组件 client cert 向宿主服务认证，
服务端证书按 nodes CA + SAN 校验并 pin CN（nvmet-<agent_id>）。
"""

import contextlib
import contextvars
import datetime as _dt
import http.client
import json
import logging
import socket
import ssl
import urllib.parse
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.x509.oid import NameOID

from .security import load_pem_crls

log = logging.getLogger("agent")

# 共享卷 UDS 上 nvmet-host serving 证书的身份（控制面按 nodes CA 签发同名 SAN）
NVMET_HOST_SERVER_NAME = "hexchora-nvmet-host"

_operation_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "nvmet_host_operation_id", default="")


@contextlib.contextmanager
def operation_context(operation_id: str | None):
    token = _operation_id.set(str(operation_id or ""))
    try:
        yield
    finally:
        _operation_id.reset(token)


class NvmetHostError(Exception):
    """nvmet-host 服务调用失败：status=0 表示不可达（无 HTTP 响应）。"""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _quote(part: str) -> str:
    return urllib.parse.quote(part, safe="")


def _http_detail(payload: bytes, status: int) -> str:
    try:
        doc = json.loads(payload.decode("utf-8", errors="replace"))
        if isinstance(doc, dict) and doc.get("detail"):
            return str(doc["detail"])
    except ValueError:
        pass
    return f"HTTP {status}"


def _peer_cn_from_client_cert(pem: bytes) -> str:
    """由本组件 client 证书 CN（agent-<id>）派生 nvmet-host 应出示的 CN。"""
    cert = x509.load_pem_x509_certificate(pem)
    names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    cn = names[0].value if names else ""
    prefix, _, agent_id = cn.partition("-")
    if prefix != "agent" or not agent_id:
        raise NvmetHostError(0, f"unexpected agent client certificate cn: {cn!r}")
    return f"nvmet-{agent_id}"


class _UnixHTTPSConnection(http.client.HTTPConnection):
    """AF_UNIX + TLS 连接：同机 UDS，无 TCP 面；服务端身份仍按 nodes CA + SAN + CN 校验。"""

    def __init__(self, socket_path: str, context: ssl.SSLContext, timeout: float,
                 expected_cn: str):
        super().__init__(NVMET_HOST_SERVER_NAME, timeout=timeout)
        self._socket_path = socket_path
        self._context = context
        self._expected_cn = expected_cn

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._socket_path)
            self.sock = self._context.wrap_socket(
                sock, server_hostname=NVMET_HOST_SERVER_NAME)
            peer = self.sock.getpeercert() or {}
            cn = next((value for rdn in peer.get("subject", ())
                       for key, value in rdn if key == "commonName"), "")
            if cn != self._expected_cn:
                raise NvmetHostError(
                    0, f"nvmet host certificate cn mismatch: {cn!r} != {self._expected_cn!r}")
        except BaseException:
            sock.close()
            raise


class NvmetHostClient:
    """nvmet-host 宿主服务客户端（共享卷 UDS + mTLS，stdlib）。"""

    def __init__(self, socket_path: str, pki_dir: Path, timeout: float = 10.0):
        self.socket_path = str(socket_path)
        self.pki_dir = Path(pki_dir)
        self.timeout = timeout
        self._peer_cn: str | None = None

    def _context(self) -> ssl.SSLContext:
        """每次请求新建上下文：CRL 刷新后立即生效；缺失/过期 fail-closed。"""
        crl_path = self.pki_dir / "nodes.crl"
        try:
            crls = load_pem_crls(crl_path.read_bytes())
        except (OSError, ValueError):
            raise NvmetHostError(0, f"nodes CRL unavailable: {crl_path}") from None
        if not crls:
            raise NvmetHostError(0, f"nodes CRL bundle is empty: {crl_path}")
        now = _dt.datetime.now(_dt.timezone.utc)
        if any(now >= crl.next_update_utc for crl in crls):
            raise NvmetHostError(0, f"nodes CRL expired: {crl_path}")
        try:
            ctx = ssl.create_default_context(cafile=str(self.pki_dir / "ca-nodes.crt"))
            ctx.load_verify_locations(str(crl_path))
            ctx.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF
            ctx.load_cert_chain(str(self.pki_dir / "client.crt"),
                                str(self.pki_dir / "client.key"))
        except (OSError, ssl.SSLError, ValueError) as exc:
            raise NvmetHostError(0, f"agent TLS credentials unavailable: {self.pki_dir}: {exc}") from None
        return ctx

    def _expected_peer_cn(self) -> str:
        if self._peer_cn is None:
            try:
                pem = (self.pki_dir / "client.crt").read_bytes()
            except OSError:
                raise NvmetHostError(
                    0, f"agent client certificate unavailable: {self.pki_dir / 'client.crt'}") from None
            try:
                self._peer_cn = _peer_cn_from_client_cert(pem)
            except ValueError as exc:
                raise NvmetHostError(
                    0, f"invalid agent client certificate: {self.pki_dir / 'client.crt'}: {exc}") from None
        return self._peer_cn

    def _request(self, method: str, path: str, body: dict | None = None,
                 timeout: float | None = None) -> Any:
        data = None
        headers = {}
        operation_id = _operation_id.get()
        if operation_id:
            headers["X-Hexchora-Operation-Id"] = operation_id
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = _UnixHTTPSConnection(self.socket_path, self._context(),
                                    timeout or self.timeout, self._expected_peer_cn())
        try:
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status >= 400:
                raise NvmetHostError(resp.status, _http_detail(raw, resp.status))
            return json.loads(raw) if raw else None
        except NvmetHostError:
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            raise NvmetHostError(0, f"nvmet host unreachable: {exc}") from None
        finally:
            conn.close()

    def healthz(self, timeout: float | None = None) -> dict:
        return self._request("GET", "/healthz", timeout=timeout) or {}

    def capabilities(self) -> dict:
        return self._request("GET", "/capabilities") or {}

    def topology(self) -> dict:
        return self._request("GET", "/topology") or {}

    def create_port(self, port_id: str, trsvcid: str, traddr: str | None = None,
                    adrfam: str = "ipv4") -> dict:
        fam = adrfam.strip().lower() if isinstance(adrfam, str) else ""
        if not (traddr or "").strip():
            if fam == "ipv4":
                traddr = "0.0.0.0"
            elif fam == "ipv6":
                traddr = "::"
        return self._request("POST", "/ports", {
            "port_id": port_id, "trsvcid": trsvcid,
            "traddr": traddr, "adrfam": adrfam,
        }) or {}

    def delete_port(self, port_id: str) -> dict:
        return self._request("DELETE", f"/ports/{_quote(port_id)}") or {}

    def create_subsystem(self, nqn: str) -> dict:
        return self._request("POST", "/subsystems", {"nqn": nqn}) or {}

    def delete_subsystem(self, nqn: str) -> dict:
        return self._request("DELETE", f"/subsystems/{_quote(nqn)}") or {}

    def create_namespace(self, nqn: str, nsid: int, backing: str) -> dict:
        return self._request("POST", f"/subsystems/{_quote(nqn)}/namespaces", {
            "nsid": nsid, "backing": backing}) or {}

    def enable_namespace(self, nqn: str, nsid: int) -> dict:
        return self._request(
            "PUT", f"/subsystems/{_quote(nqn)}/namespaces/{nsid}/enable") or {}

    def set_subsystem_strict(self, nqn: str) -> dict:
        return self._request("PUT", f"/subsystems/{_quote(nqn)}/strict") or {}

    def delete_namespace(self, nqn: str, nsid: int) -> dict:
        return self._request(
            "DELETE", f"/subsystems/{_quote(nqn)}/namespaces/{nsid}") or {}

    def set_host_key(self, hostnqn: str, secret: str) -> dict:
        return self._request("POST", "/hosts", {
            "hostnqn": hostnqn, "secret": secret}) or {}

    def delete_host_key(self, hostnqn: str) -> dict:
        return self._request("DELETE", f"/hosts/{_quote(hostnqn)}") or {}

    def grant_host(self, nqn: str, hostnqn: str) -> dict:
        return self._request("PUT", f"/subsystems/{_quote(nqn)}/hosts", {
            "hostnqn": hostnqn}) or {}

    def revoke_host(self, nqn: str, hostnqn: str) -> dict:
        return self._request(
            "DELETE", f"/subsystems/{_quote(nqn)}/hosts/{_quote(hostnqn)}") or {}

    def attach_port(self, nqn: str, port_id: str) -> dict:
        return self._request(
            "PUT", f"/subsystems/{_quote(nqn)}/ports/{_quote(port_id)}") or {}

    def detach_port(self, nqn: str, port_id: str) -> dict:
        return self._request(
            "DELETE", f"/subsystems/{_quote(nqn)}/ports/{_quote(port_id)}") or {}

    def set_tls_key(self, nqn: str, hostnqn: str, psk: str) -> dict:
        return self._request("PUT", f"/subsystems/{_quote(nqn)}/tls", {
            "hostnqn": hostnqn, "psk": psk}) or {}

    def delete_tls_key(self, nqn: str, hostnqn: str) -> dict:
        return self._request(
            "DELETE", f"/subsystems/{_quote(nqn)}/tls/{_quote(hostnqn)}") or {}

    def get_tls_key(self, nqn: str, hostnqn: str) -> dict:
        return self._request(
            "GET", f"/subsystems/{_quote(nqn)}/tls/{_quote(hostnqn)}") or {}

    def kick(self, nqn: str) -> dict:
        return self._request("POST", f"/subsystems/{_quote(nqn)}/kick") or {}


def to_nqn(value: str) -> str:
    value = value.strip().lower()
    if value.startswith("iqn."):
        return "nqn." + value[4:]
    return value


def disk_gpt_layout(path: str) -> str:
    """GPT 扇区布局：'4k' | '512' | 'none'（判据与 nvmet-host 一致）。"""
    try:
        with open(path, "rb") as f:
            for offset, layout in ((4096, "4k"), (512, "512")):
                f.seek(offset)
                if f.read(8) == b"EFI PART":
                    return layout
    except OSError:
        return "none"
    return "none"
