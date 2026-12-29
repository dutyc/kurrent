"""cp→agent mTLS 对端身份：SAN 只证明地址，CN 必须等于台账里的 agent。

真实 TLS 集成：临时两套 CA（control 签控制面客户端、nodes 签 agent serving
与 CRL），本机 HTTPS 服务端分别出示正确/错误 CN 的证书，验证 AgentClient
在主机名校验之外还做 CN 绑定。
"""

import datetime as dt
import http.server
import ipaddress
import ssl
import threading
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from control_plane.app.core.config import settings
from control_plane.app.fleet.client import AgentAPIError, AgentClient, AgentConfig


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


def _leaf(ca_key, ca_cert, cn: str, usage, ips=()):
    key, now = _key(), dt.datetime.now(dt.timezone.utc)
    builder = (x509.CertificateBuilder()
               .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
               .issuer_name(ca_cert.subject)
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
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


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _pem_key(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.TraditionalOpenSSL,
                             serialization.NoEncryption())


class _Server:
    def __init__(self, ctx: ssl.SSLContext, body: bytes = b"{}"):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


@pytest.fixture()
def pki(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "pki_dir", tmp_path)
    control_key, control_cert = _ca("hexchora-ca-control")
    nodes_key, nodes_cert = _ca("hexchora-ca-nodes")
    cp_key, cp_cert = _leaf(control_key, control_cert, "control-plane",
                            ExtendedKeyUsageOID.CLIENT_AUTH)
    now = dt.datetime.now(dt.timezone.utc)
    crl = (x509.CertificateRevocationListBuilder().issuer_name(nodes_cert.subject)
           .last_update(now).next_update(now + dt.timedelta(days=7))
           .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
               nodes_key.public_key()), critical=False)
           .sign(nodes_key, hashes.SHA256()))
    return {
        "control_ca": _write(tmp_path / "ca" / "control" / "ca.crt",
                             control_cert.public_bytes(serialization.Encoding.PEM)),
        "nodes_ca": _write(tmp_path / "ca" / "nodes" / "ca.crt",
                           nodes_cert.public_bytes(serialization.Encoding.PEM)),
        "nodes_key": nodes_key,
        "nodes_cert": nodes_cert,
        "cp_cert": _write(tmp_path / "components" / "control-plane" / "client.crt",
                          cp_cert.public_bytes(serialization.Encoding.PEM)),
        "cp_key": _write(tmp_path / "components" / "control-plane" / "client.key",
                         _pem_key(cp_key)),
        "crl": _write(tmp_path / "nginx" / "nodes.crl",
                      crl.public_bytes(serialization.Encoding.PEM)),
    }


def _serve(pki, cn: str, body: bytes = b"{}") -> _Server:
    key, cert = _leaf(pki["nodes_key"], pki["nodes_cert"], cn,
                      ExtendedKeyUsageOID.SERVER_AUTH, ips=("127.0.0.1",))
    cert_path = _write(settings.pki_dir / "peer" / "serving.crt",
                       cert.public_bytes(serialization.Encoding.PEM))
    key_path = _write(settings.pki_dir / "peer" / "serving.key", _pem_key(key))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert_path), str(key_path))
    ctx.load_verify_locations(str(pki["control_ca"]))
    ctx.verify_mode = ssl.CERT_REQUIRED
    return _Server(ctx, body)


def _client(pki, port: int, agent_id: str) -> AgentClient:
    return AgentClient(
        AgentConfig(id=agent_id, base_url=f"https://127.0.0.1:{port}", role_disk=True, role_cd=False),
        timeout=5, ca_cert=pki["nodes_ca"], client_cert=pki["cp_cert"], client_key=pki["cp_key"])


class TestPeerIdentity:
    def test_accepts_matching_cn(self, pki):
        with _serve(pki, "agent-555555555555") as server:
            assert _client(pki, server.port, "555555555555").healthz() == {}

    def test_rejects_non_json_success_response(self, pki):
        with _serve(pki, "agent-555555555555", body=b"not-json") as server:
            with pytest.raises(AgentAPIError) as exc:
                _client(pki, server.port, "555555555555").healthz()
        assert exc.value.status_code == 502
        assert "invalid JSON" in exc.value.detail

    def test_rejects_non_object_success_response(self, pki):
        with _serve(pki, "agent-555555555555", body=b"[]") as server:
            client = _client(pki, server.port, "555555555555")
            for call, label in ((client.healthz, "healthz"), (client.capabilities, "capabilities")):
                with pytest.raises(AgentAPIError) as exc:
                    call()
                assert exc.value.status_code == 502
                assert f"{label} response must be a JSON object" in exc.value.detail

    def test_rejects_certificate_for_another_agent(self, pki):
        with _serve(pki, "agent-666666666666") as server:
            with pytest.raises(AgentAPIError) as exc:
                _client(pki, server.port, "555555555555").healthz()
        assert exc.value.status_code == 502
        assert "cn mismatch" in exc.value.detail

    def test_requires_tls_session(self, pki):
        """明文 HTTP 不在支持路径：拿不到对端证书就拒绝。"""
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            port = httpd.server_address[1]
            with pytest.raises(AgentAPIError) as exc:
                _client(pki, port, "555555555555").healthz()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
        assert exc.value.status_code == 503
