"""引导链检查：纯函数判定、内部探针 TLS 钉定、/boot-checks ETag 与无副作用。"""

from __future__ import annotations

import datetime
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from control_plane.app.boot import checks, probes, routes_checks
from control_plane.app.storage import operations


def _write_self_signed(cert_dir: Path) -> None:
    cert_dir.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "hexchora-test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .sign(key, hashes.SHA256())
    )
    (cert_dir / "server.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (cert_dir / "server.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )


class _TLSServer:
    def __init__(self, cert_dir: Path, *, delay: float = 0.0):
        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                if delay:
                    time.sleep(delay)
                status = 404 if self.path == "/tftp/missing" else 200
                self.send_response(status)
                self.end_headers()

            def log_message(self, *args):
                return

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_dir / "server.crt", cert_dir / "server.key")
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"https://127.0.0.1:{self.httpd.server_port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


ASSETS = {
    "firmware": [{
        "file": "snponly.efi",
        "status": "ok",
        "version": "2.0.0+ (ge6e51)",
        "host_path": "tftp/snponly.efi",
        "capabilities": [
            {"id": "https", "label": "HTTPS", "present": True},
            {"id": "quote", "label": "PCR quote", "present": True},
        ],
    }],
    "stage2": [
        {"file": "boot.ipxe", "path": "/tftp/boot.ipxe", "host_path": "tftp/boot.ipxe", "status": "ok"},
        {"file": "boot.ipxe.cfg", "path": "/tftp/boot.ipxe.cfg", "host_path": "tftp/boot.ipxe.cfg", "status": "ok"},
        {"file": "menu.ipxe", "path": "/tftp/menu.ipxe", "host_path": "tftp/menu.ipxe", "status": "ok"},
    ],
    "menu": {"status": "ok", "items": 2},
}
AGENTS = [{
    "id": "3f2a9c1d8b7e",
    "enabled": True,
    "health": "ok",
    "capabilities": {"backend": "nvmet", "port": {
        "adrfam": "ipv6", "trsvcid": "4421", "tsas": "tls1.3", "ready": True}},
}]
WORKERS = [{"worker_id": "0123456789ab", "readiness": "ready"}]
DEVICES = [{
    "mac": "52:54:00:50:00:04",
    "bound_worker_id": "0123456789ab",
    "last_seen": "2026-10-23T21:07:50+08:00",
}]
OK_PROBES = {"/tftp/boot.ipxe": True, "/tftp/boot.ipxe.cfg": True, "/tftp/menu.ipxe": True}


def _by_id(result):
    return {check["id"]: check for check in result["checks"]}


def _healthy(**overrides):
    params = {
        "assets": ASSETS,
        "agents": AGENTS,
        "workers": WORKERS,
        "devices": DEVICES,
        "probes": OK_PROBES,
    }
    params.update(overrides)
    return checks.build_boot_checks(**params)


def test_all_checks_normal_and_report_has_timestamps_without_age():
    result = _healthy(devices=[
        {"mac": "aa:bb:cc:dd:ee:01", "last_seen": "2026-10-20T08:00:00+08:00"},
        *DEVICES,
    ])
    assert result["overall"] == "normal"
    assert result["counted"] == 5
    assert result["normal"] == 5
    by_id = _by_id(result)
    assert by_id["firmware"]["detail"]["capsPresent"] == 2
    assert by_id["service"]["detail"]["ok"] == 3
    assert by_id["service"]["detail"]["probe_code"] is None
    assert by_id["dataPlane"]["detail"]["port"]["tsas"] == "tls1.3"
    assert by_id["dataPlane"]["detail"]["port"]["adrfam"] == "ipv6"
    assert by_id["report"]["detail"]["mac"] == "52:54:00:50:00:04"
    assert by_id["report"]["detail"]["at"] == "2026-10-23T21:07:50+08:00"
    assert by_id["report"]["detail"]["last_seen"] == "2026-10-23T21:07:50+08:00"
    assert "age" not in by_id["report"]["detail"]


def test_firmware_missing_blocked_capability_gap_degraded_and_two_firmwares():
    missing = _by_id(_healthy(assets={**ASSETS, "firmware": []}))["firmware"]
    assert missing["status"] == "blocked"
    assert missing["detail"]["declared"] is False

    gap_assets = {
        **ASSETS,
        "firmware": [{**ASSETS["firmware"][0], "status": "incomplete", "capabilities": [
            {"id": "https", "label": "HTTPS", "present": True},
            {"id": "quote", "label": "PCR quote", "present": False},
        ]}],
    }
    gap = _by_id(_healthy(assets=gap_assets))["firmware"]
    assert gap["status"] == "degraded"
    assert gap["detail"]["missing"] == ["PCR quote"]

    ipxe = {**ASSETS["firmware"][0], "file": "ipxe.efi", "tag": "full", "label": "UEFI (all drivers)"}
    two = {**ASSETS, "firmware": [ASSETS["firmware"][0], ipxe]}
    assert _by_id(_healthy(assets=two))["firmware"]["status"] == "normal"
    assert _by_id(_healthy(assets={**two, "firmware": [ASSETS["firmware"][0], {**ipxe, "status": "missing"}]}))["firmware"]["status"] == "blocked"
    assert _by_id(_healthy(assets={**two, "firmware": [ASSETS["firmware"][0], {**ipxe, "status": "incomplete"}]}))["firmware"]["status"] == "degraded"


def test_service_chain_menu_and_probe_states():
    broken = {**ASSETS, "stage2": [{"file": "boot.ipxe", "path": "/tftp/boot.ipxe", "status": "missing"}]}
    assert _by_id(_healthy(assets=broken))["service"]["status"] == "blocked"
    menu = {**ASSETS, "menu": {"status": "unavailable", "items": 0}}
    assert _by_id(_healthy(assets=menu))["service"]["status"] == "degraded"
    failed = {**OK_PROBES, "/tftp/menu.ipxe": False}
    check = _by_id(_healthy(probes=failed))["service"]
    assert check["status"] == "blocked"
    assert check["detail"]["unreachable"] == ["/tftp/menu.ipxe"]

    unreachable_assets = {**ASSETS, "menu": {"status": "unavailable", "items": 0}}
    check = _by_id(_healthy(assets=unreachable_assets, probes=failed))["service"]
    assert check["status"] == "blocked"
    assert check["detail"]["unreachable"] == ["/tftp/menu.ipxe"]
    assert check["detail"]["menuStatus"] == "unavailable"
    assert check["detail"]["probe_code"] is None


def test_service_unverifiable_probes_never_normal():
    pending = _by_id(_healthy(probes=None))["service"]
    assert pending["status"] == "unknown"
    assert _healthy(probes=None)["overall"] == "unknown"

    unverifiable = {"/tftp/boot.ipxe": None, "/tftp/boot.ipxe.cfg": None, "/tftp/menu.ipxe": None}
    result = _healthy(probes=unverifiable, probe_code="pin_certificate_missing")
    service = _by_id(result)["service"]
    assert service["status"] == "unknown"
    assert service["detail"]["probe_code"] == "pin_certificate_missing"
    assert result["overall"] == "unknown"

    partial = {"/tftp/boot.ipxe": True, "/tftp/boot.ipxe.cfg": None, "/tftp/menu.ipxe": True}
    service = _by_id(_healthy(probes=partial, probe_code="probe_unavailable"))["service"]
    assert service["status"] == "degraded"
    assert service["detail"]["probe_code"] == "probe_unavailable"


def test_data_plane_workers_report_and_overall_priority():
    assert _by_id(_healthy(agents=None))["dataPlane"]["status"] == "unknown"
    assert _by_id(_healthy(agents=[]))["dataPlane"]["status"] == "blocked"
    assert _by_id(_healthy(agents=[{**AGENTS[0], "enabled": False}]))["dataPlane"]["status"] == "blocked"
    down = [AGENTS[0], {
        "id": "storage-nvmet-02", "enabled": True, "health": "ok",
        "capabilities": {"backend": "nvmet", "port": {
            "adrfam": "ipv4", "trsvcid": "4421", "tsas": "tls1.3", "ready": False}},
    }]
    detail = _by_id(_healthy(agents=down))["dataPlane"]
    assert detail["status"] == "degraded"
    assert detail["detail"]["ready"] == 1
    assert detail["detail"]["down"][0]["id"] == "storage-nvmet-02"
    assert detail["detail"]["down"][0]["adrfam"] == "ipv4"

    empty = _by_id(_healthy(workers=[]))["workers"]
    assert empty["status"] == "unknown"
    assert empty["detail"]["empty"] is True
    partial = _by_id(_healthy(workers=[WORKERS[0], {"worker_id": "bbbbbbbbbbbb", "readiness": "partial"}]))["workers"]
    assert partial["status"] == "degraded"
    assert _by_id(_healthy(workers=[{"worker_id": "bbbbbbbbbbbb", "readiness": "idle"}]))["workers"]["status"] == "blocked"

    no_report = _by_id(_healthy(devices=[]))["report"]
    assert no_report["status"] == "unknown"
    assert no_report["detail"]["reason"] == "no-report"

    result = _healthy(
        assets={**ASSETS, "firmware": []},
        workers=[{"worker_id": "0123456789ab", "readiness": "partial"}],
    )
    assert result["overall"] == "blocked"
    assert result["counted"] == 5
    assert result["normal"] == 3


def test_secure_boot_optional_and_degraded():
    absent = _healthy()
    assert _by_id(absent).get("secureBoot") is None
    assert absent["counted"] == 5

    secureboot = {
        "present": True,
        "status": "ok",
        "manifest_matches": True,
        "noshell_matches": True,
        "port_matches": True,
        "boot_ca_present": True,
        "boot_ca_matches": True,
        "boot_https_port": 4443,
        "boot_ca_sha256": "a" * 64,
        "signer": "CN=hexchora-firmware signing",
        "signer_present": True,
        "controller_source": "dynamic",
        "controller": None,
        "controller_url_host": None,
        "controller_matches": True,
        "artifacts": {
            "snponly": {"file": "snponly-sb.efi", "present": True, "matches": True},
            "ipxe": {"file": "ipxe-sb.efi", "present": True, "matches": True},
        },
    }
    healthy = _healthy(assets={**ASSETS, "secureboot": secureboot})
    check = _by_id(healthy)["secureBoot"]
    assert check["status"] == "normal"
    assert check["detail"]["port"] == 4443
    assert check["detail"]["file"] == "snponly-sb.efi, ipxe-sb.efi"
    assert check["detail"]["files"] == ["snponly-sb.efi", "ipxe-sb.efi"]
    assert check["detail"]["signerPresent"] is True
    assert check["detail"]["controllerSource"] == "dynamic"
    assert check["detail"]["controllerMatches"] is True
    assert healthy["counted"] == 6

    degraded = _healthy(assets={**ASSETS, "secureboot": {
        **secureboot, "status": "incomplete", "manifest_matches": False,
        "boot_ca_matches": False, "port_matches": False,
        "controller_source": "fixed", "controller": "fd00:80::9",
        "controller_url_host": "[fd00:80::9]", "controller_matches": False,
    }})
    check = _by_id(degraded)["secureBoot"]
    assert check["status"] == "degraded"
    assert check["detail"]["manifestMatches"] is False
    assert check["detail"]["caMatches"] is False
    assert check["detail"]["portMatches"] is False
    assert check["detail"]["controllerSource"] == "fixed"
    assert check["detail"]["controller"] == "fd00:80::9"
    assert check["detail"]["controllerUrlHost"] == "[fd00:80::9]"
    assert check["detail"]["controllerMatches"] is False
    assert degraded["overall"] == "degraded"


def test_probe_paths_real_tls_pin_success_404_timeout_and_missing(tmp_path):
    cert_dir = tmp_path / "certs"
    _write_self_signed(cert_dir)
    with _TLSServer(cert_dir) as server:
        results, code = probes.probe_paths(
            ["/tftp/boot.ipxe", "/tftp/missing", "../etc/passwd", "https://evil/x"],
            base_url=server.url, cert_dir=cert_dir, timeout=1.0,
        )
    assert results == {"/tftp/boot.ipxe": True, "/tftp/missing": False}
    assert code is None

    with _TLSServer(cert_dir, delay=0.4) as server:
        results, code = probes.probe_paths(
            ["/tftp/boot.ipxe"], base_url=server.url, cert_dir=cert_dir, timeout=0.1,
        )
    assert results == {"/tftp/boot.ipxe": None}
    assert code == "probe_unavailable"

    results, code = probes.probe_paths(["/tftp/boot.ipxe"], base_url=server.url, cert_dir=tmp_path / "missing")
    assert results == {"/tftp/boot.ipxe": None}
    assert code == "pin_certificate_missing"

    invalid_dir = tmp_path / "invalid"
    invalid_dir.mkdir()
    (invalid_dir / "server.crt").write_bytes(b"not a pem")
    results, code = probes.probe_paths(
        ["/tftp/boot.ipxe"], base_url=server.url, cert_dir=invalid_dir, timeout=1.0,
    )
    assert results == {"/tftp/boot.ipxe": None}
    assert code == "pin_certificate_invalid"

    other_dir = tmp_path / "other"
    _write_self_signed(other_dir)
    with _TLSServer(cert_dir) as server:
        results, code = probes.probe_paths(
            ["/tftp/boot.ipxe"], base_url=server.url, cert_dir=other_dir, timeout=1.0,
        )
    assert results == {"/tftp/boot.ipxe": None}
    assert code == "pin_certificate_mismatch"


def _patch_loaders(monkeypatch, *, assets=ASSETS, probe_result=None):
    monkeypatch.setattr(routes_checks.routes_workers, "list_workers", lambda: WORKERS)
    monkeypatch.setattr(routes_checks.routes_devices, "list_devices", lambda state="all": DEVICES)
    monkeypatch.setattr(routes_checks.routes_agents, "list_agents", lambda live=True: AGENTS)
    monkeypatch.setattr(routes_checks.routes_assets, "get_boot_assets", lambda: assets)
    default = ({"/tftp/boot.ipxe": True, "/tftp/boot.ipxe.cfg": True, "/tftp/menu.ipxe": True}, None)
    monkeypatch.setattr(routes_checks.probes, "probe_paths", lambda paths, **kw: probe_result or default)


def test_boot_checks_endpoint_etag_304_and_probe_flip(client, auth_headers, monkeypatch):
    _patch_loaders(monkeypatch)
    before_ops = operations.read(limit=100)["entries"]
    first = client.get("/boot-checks", headers=auth_headers)
    assert first.status_code == 200
    body = first.json()
    assert body["overall"] == "normal"
    assert body["counted"] == 5
    assert body["observed_at"]
    assert "age" not in _by_id(body)["report"]["detail"]
    etag = first.headers["etag"]
    assert etag == f'"{body["revision"]}"'

    second = client.get("/boot-checks", headers={**auth_headers, "If-None-Match": etag})
    assert second.status_code == 304
    assert second.headers["etag"] == etag

    monkeypatch.setattr(routes_checks.probes, "probe_paths", lambda paths, **kw: (
        {"/tftp/boot.ipxe": True, "/tftp/boot.ipxe.cfg": True, "/tftp/menu.ipxe": False}, None
    ))
    third = client.get("/boot-checks", headers={**auth_headers, "If-None-Match": etag})
    assert third.status_code == 200
    assert third.json()["overall"] == "blocked"
    assert third.headers["etag"] != etag
    assert operations.read(limit=100)["entries"] == before_ops


def test_boot_checks_endpoint_component_failure_is_200_and_not_faked(client, auth_headers, monkeypatch):
    _patch_loaders(monkeypatch)
    def boom():
        raise RuntimeError("db unavailable")
    monkeypatch.setattr(routes_checks.routes_workers, "list_workers", boom)
    monkeypatch.setattr(routes_checks.routes_agents, "list_agents", lambda live=True: (_ for _ in ()).throw(RuntimeError("agent down")))
    res = client.get("/boot-checks", headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert "workers" in body["errors"]
    assert "agents" in body["errors"]
    assert _by_id(body)["workers"]["status"] == "unknown"
    assert _by_id(body)["dataPlane"]["status"] == "unknown"
    assert body["overall"] == "unknown"
    assert body["counted"] == 3
    assert body["normal"] == 3


def test_boot_checks_endpoint_assets_failure_is_unknown(client, auth_headers, monkeypatch):
    _patch_loaders(monkeypatch)
    def boom():
        raise RuntimeError("boot assets unavailable")
    monkeypatch.setattr(routes_checks.routes_assets, "get_boot_assets", boom)
    res = client.get("/boot-checks", headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert "boot_assets" in body["errors"]
    assert _by_id(body)["firmware"]["status"] == "unknown"
    assert _by_id(body)["service"]["status"] == "unknown"
    assert body["overall"] == "unknown"


def test_ipv6_only_assets_without_ipv4_boot_ipxe_are_normal():
    assets = {
        "firmware": [
            {"file": "snponly.efi", "tag": "default", "label": "UEFI", "status": "ok",
             "capabilities": [{"id": "https", "label": "HTTPS", "present": True}]},
            {"file": "ipxe.efi", "tag": "full", "label": "UEFI (all drivers)",
             "status": "ok",
             "capabilities": [{"id": "https", "label": "HTTPS", "present": True}]},
        ],
        "stage2": [
            {"file": "boot.ipxe.cfg", "path": "/tftp/boot.ipxe.cfg", "status": "ok"},
            {"file": "menu.ipxe", "path": "/tftp/menu.ipxe", "status": "ok"},
        ],
        "menu": {"status": "ok", "items": 2},
    }
    probes = {"/tftp/boot.ipxe.cfg": True, "/tftp/menu.ipxe": True}
    result = _healthy(assets=assets, probes=probes)
    by_id = _by_id(result)
    assert by_id["firmware"]["status"] == "normal"
    assert by_id["service"]["status"] == "normal"
    assert by_id["service"]["detail"]["total"] == 2
    assert result["overall"] == "normal"
