"""真实 mTLS 刷新链路：控制面通道可信不等于 CRL 内容可信。

组件经 mTLS 从 /api/cp/enroll/crl 取回吊销表后，落盘前必须用本地 nodes/control
CA 验签；伪造 issuer 名称但签名不匹配的 CRL 不得覆盖本地文件。
"""

import datetime as dt
import importlib.util
import json
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pki_client = _load("crl_refresh_pki", "storager/agent/app/pki_client.py")
security = _load("crl_refresh_security", "storager/agent/app/security.py")


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _ca(cn: str):
    key, now = _key(), dt.datetime.now(dt.timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False),
                           critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                           critical=False)
            .sign(key, hashes.SHA256()))
    return key, cert


def _leaf(ca_key, ca_cert, cn: str, usage, *, ips=()):
    import ipaddress

    key, now = _key(), dt.datetime.now(dt.timezone.utc)
    builder = (x509.CertificateBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
               .issuer_name(ca_cert.subject).public_key(key.public_key())
               .serial_number(x509.random_serial_number())
               .not_valid_before(now - dt.timedelta(days=1))
               .not_valid_after(now + dt.timedelta(days=7))
               .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
               .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                              critical=False)
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                   ca_key.public_key()), critical=False)
               .add_extension(x509.ExtendedKeyUsage([usage]), critical=False))
    if ips:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(i)) for i in ips]),
            critical=False)
    return key, builder.sign(ca_key, hashes.SHA256())


def _crl(ca_key, ca_cert, *, revoked=()):
    now = dt.datetime.now(dt.timezone.utc)
    builder = (x509.CertificateRevocationListBuilder().issuer_name(ca_cert.subject)
               .last_update(now - dt.timedelta(minutes=5))
               .next_update(now + dt.timedelta(days=30))
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                   ca_key.public_key()), critical=False))
    for serial in revoked:
        builder = builder.add_revoked_certificate(
            x509.RevokedCertificateBuilder().serial_number(serial)
            .revocation_date(now).build())
    return builder.sign(ca_key, hashes.SHA256()).public_bytes(
        serialization.Encoding.PEM).decode()


def _pem_key(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.TraditionalOpenSSL,
                             serialization.NoEncryption())


def _write(path: Path, data: bytes) -> None:
    path.write_bytes(data)


def _material(tmp_path: Path):
    nodes_key, nodes_ca = _ca("hexchora-ca-nodes")
    control_key, control_ca = _ca("hexchora-ca-control")
    server_key, server_cert = _leaf(nodes_key, nodes_ca, "localhost",
                                    ExtendedKeyUsageOID.SERVER_AUTH,
                                    ips=["127.0.0.1"])
    client_key, client_cert = _leaf(nodes_key, nodes_ca, "agent-0123456789ae",
                                    ExtendedKeyUsageOID.CLIENT_AUTH)
    pki_dir = tmp_path / "pki"
    pki_dir.mkdir()
    _write(pki_dir / "ca-nodes.crt", nodes_ca.public_bytes(serialization.Encoding.PEM))
    _write(pki_dir / "ca-control.crt", control_ca.public_bytes(serialization.Encoding.PEM))
    _write(pki_dir / "client.crt", client_cert.public_bytes(serialization.Encoding.PEM))
    _write(pki_dir / "client.key", _pem_key(client_key))
    _write(pki_dir / "nodes.crl", _crl(nodes_key, nodes_ca).encode())
    _write(pki_dir / "control.crl", _crl(control_key, control_ca).encode())
    _write(tmp_path / "cp-ca.crt", nodes_ca.public_bytes(serialization.Encoding.PEM))
    _write(tmp_path / "server.crt", server_cert.public_bytes(serialization.Encoding.PEM))
    _write(tmp_path / "server.key", _pem_key(server_key))
    return pki_dir, nodes_key, nodes_ca, control_key, control_ca


class _Handler(BaseHTTPRequestHandler):
    payload: dict = {}

    def do_GET(self):
        if self.path != "/api/cp/enroll/crl":
            self.send_error(404)
            return
        body = json.dumps(self.payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _serve_crl(tmp_path: Path, pki_dir: Path, payload: dict):
    """在 127.0.0.1 上起要求客户端证书的 HTTPS 服务，返回 (base_url, 停止函数)。"""
    _Handler.payload = payload
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(tmp_path / "server.crt"), str(tmp_path / "server.key"))
    ctx.load_verify_locations(str(pki_dir / "ca-nodes.crt"))
    ctx.verify_mode = ssl.CERT_REQUIRED
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def stop():
        server.shutdown()
        server.server_close()
        thread.join(5)

    return f"https://127.0.0.1:{port}", stop


def _client(pki_dir: Path, cp_ca: Path, base_url: str):
    return pki_client.PkiClient("0123456789ae", "agent", pki_dir, base_url,
                                cp_ca, bootstrap_token=None)


def test_forged_crl_from_authenticated_channel_is_rejected(tmp_path):
    pki_dir, nodes_key, nodes_ca, control_key, control_ca = _material(tmp_path)
    forged_key, _ = _ca("hexchora-ca-nodes")  # issuer 名称相同、签名用另一把私钥
    payload = {
        "nodes_crl": _crl(forged_key, nodes_ca, revoked=[1]),
        "control_crl": _crl(control_key, control_ca),
        "next_update": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    base_url, stop = _serve_crl(tmp_path, pki_dir, payload)
    before = (pki_dir / "nodes.crl").read_bytes()
    store = security.CrlStore()
    try:
        data = _client(pki_dir, tmp_path / "cp-ca.crt", base_url).fetch_crls()
        with pytest.raises(ValueError, match="signature mismatch"):
            security.write_crls(pki_dir, data, store)
    finally:
        stop()
    assert (pki_dir / "nodes.crl").read_bytes() == before
    assert store.snapshot("nodes") is None


def test_valid_crl_from_authenticated_channel_is_applied(tmp_path):
    pki_dir, nodes_key, nodes_ca, control_key, control_ca = _material(tmp_path)
    payload = {
        "nodes_crl": _crl(nodes_key, nodes_ca, revoked=[7]),
        "control_crl": _crl(control_key, control_ca, revoked=[8]),
        "next_update": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    base_url, stop = _serve_crl(tmp_path, pki_dir, payload)
    store = security.CrlStore()
    try:
        data = _client(pki_dir, tmp_path / "cp-ca.crt", base_url).fetch_crls()
        security.write_crls(pki_dir, data, store)
    finally:
        stop()
    assert store.revoked("nodes", 7) and store.revoked("control", 8)
    assert b"BEGIN X509 CRL" in (pki_dir / "nodes.crl").read_bytes()
