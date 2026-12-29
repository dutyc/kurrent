"""nvmet-host 健康检查 UDS mTLS 身份：服务端身份使用 hexchora-nvmet-host。"""

import datetime
import importlib.util
import socket
import ssl
import threading
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parents[2]
HEALTHCHECK = ROOT / "storager" / "nvmeof" / "nvmet-host" / "healthcheck.py"


def _load():
    spec = importlib.util.spec_from_file_location("nvmet_host_healthcheck", HEALTHCHECK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_uds_healthcheck_uses_hexchora_nvmet_host_identity(monkeypatch):
    hc = _load()
    calls = {}

    class FakeSock:
        def settimeout(self, timeout):
            calls["timeout"] = timeout

        def connect(self, path):
            calls["path"] = path

        def close(self):
            calls["closed"] = True

    class FakeContext:
        def wrap_socket(self, sock, server_hostname=None):
            calls["server_hostname"] = server_hostname
            return "wrapped"

    monkeypatch.setattr(hc.socket, "socket", lambda *args, **kwargs: FakeSock())
    conn = hc.UnixHTTPSConnection(
        "/run/hexchora/nvmet/nvmet-host.sock", FakeContext(), 3.0)
    assert conn.host == "hexchora-nvmet-host"
    conn.connect()
    assert calls["server_hostname"] == "hexchora-nvmet-host"
    assert calls["path"] == "/run/hexchora/nvmet/nvmet-host.sock"
    assert conn.sock == "wrapped"


def _write_pki(pki_dir: Path, *, server_san: str) -> tuple[Path, Path, Path]:
    """生成 CA、服务端证书（指定 SAN）、客户端证书与空 CRL，供真实 UDS TLS 握手。"""
    pki_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "hexchora-test-ca")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name).issuer_name(ca_name)
        .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=True,
            crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "nvmet-0123456789af")]))
        .issuer_name(ca_name).public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(server_san)]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    server_crt = pki_dir / "server.crt"
    server_key_path = pki_dir / "server.key"
    server_crt.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    server_key_path.write_bytes(server_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption()))

    client_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    client_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "agent-0123456789ae")]))
        .issuer_name(ca_name).public_key(client_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    (pki_dir / "client.crt").write_bytes(client_cert.public_bytes(serialization.Encoding.PEM))
    (pki_dir / "client.key").write_bytes(client_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption()))
    (pki_dir / "ca-nodes.crt").write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    crl = (
        x509.CertificateRevocationListBuilder().issuer_name(ca_name)
        .last_update(now - datetime.timedelta(minutes=5))
        .next_update(now + datetime.timedelta(days=30))
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    (pki_dir / "nodes.crl").write_bytes(crl.public_bytes(serialization.Encoding.PEM))
    return server_crt, server_key_path, pki_dir / "ca-nodes.crt"


def _start_health_server(sock_path: Path, server_crt: Path, server_key: Path, ca_crt: Path):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(server_crt), str(server_key))
    context.load_verify_locations(cafile=str(ca_crt))
    context.verify_mode = ssl.CERT_REQUIRED
    ready = threading.Event()
    errors: list[BaseException] = []

    def run() -> None:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(sock_path))
            server.listen(1)
            server.settimeout(5)
            ready.set()
            raw, _ = server.accept()
            try:
                tls = context.wrap_socket(raw, server_side=True)
            except BaseException as exc:
                errors.append(exc)
                raw.close()
                return
            try:
                tls.settimeout(5)
                stream = tls.makefile("rwb")
                for _ in range(2):
                    request = stream.readline()
                    if not request:
                        break
                    path = request.decode("ascii").split()[1]
                    while True:
                        line = stream.readline()
                        if not line or line in (b"\r\n", b"\n"):
                            break
                    body = (b'{"status":"ok","configfs":true}' if path == "/healthz"
                            else b'{"backend":"nvmet"}')
                    response = (
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
                    )
                    stream.write(response)
                    stream.flush()
            finally:
                tls.close()
        except BaseException as exc:
            errors.append(exc)
        finally:
            server.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(2), "healthcheck UDS server did not start"
    return thread, errors


@pytest.mark.parametrize(
    ("server_san", "want_rc"),
    [("hexchora-nvmet-host", 0), ("wrong-host.example", 1)],
)
def test_healthcheck_real_uds_mtls_and_server_san(tmp_path, monkeypatch, server_san, want_rc):
    hc = _load()
    pki = tmp_path / "pki"
    server_crt, server_key, ca_crt = _write_pki(pki, server_san=server_san)
    sock_path = tmp_path / "nvmet.sock"
    thread, errors = _start_health_server(sock_path, server_crt, server_key, ca_crt)
    monkeypatch.setattr(hc, "PKI_DIR", str(pki))
    monkeypatch.setattr(hc, "SOCKET_PATH", str(sock_path))
    try:
        assert hc.main() == want_rc
    finally:
        thread.join(timeout=5)
    assert not thread.is_alive()
    if want_rc == 0:
        assert not errors, errors
    else:
        assert errors, "wrong SAN should fail the TLS handshake"
