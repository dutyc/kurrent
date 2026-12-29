"""Secure Boot 运维脚本：离线密钥、只导公开物、只读预检。"""

import hashlib
import json
import os
import struct
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools" / "secureboot"
X509_GUID = uuid.UUID("a5c059a1-94e4-4aa7-87b5-ab155c2bf072").bytes_le
SHA256_GUID = uuid.UUID("c1c41626-504c-4092-aca9-41f936934328").bytes_le
OWNER = bytes(range(16))


def _make_cert(tmp_path: Path, name: str = "signer") -> tuple[Path, bytes]:
    key = tmp_path / f"{name}.key"
    cert = tmp_path / f"{name}.crt"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec",
         "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
         "-keyout", str(key), "-out", str(cert), "-days", "2", "-subj", f"/CN={name}"],
        check=True, capture_output=True,
    )
    der = subprocess.run(
        ["openssl", "x509", "-in", str(cert), "-outform", "DER"],
        check=True, capture_output=True,
    ).stdout
    return cert, der


def _esl(lists: list[tuple[bytes, list[bytes]]]) -> bytes:
    out = bytearray()
    for guid, entries in lists:
        assert entries
        sig_size = 16 + len(entries[0])
        assert all(len(entry) == len(entries[0]) for entry in entries)
        payload = b"".join(OWNER + entry for entry in entries)
        list_size = 28 + len(payload)
        out += guid + struct.pack("<III", list_size, 0, sig_size) + payload
    return bytes(out)


def _run_db_helper(cert: Path, esl: Path | None = None) -> subprocess.CompletedProcess:
    args = [sys.executable, str(TOOLS / "db_contains_cert.py"), str(cert)]
    if esl is not None:
        args.append(str(esl))
    return subprocess.run(args, capture_output=True, text=True)


def test_keygen_creates_only_the_artifact_key(tmp_path):
    out = tmp_path / "offline"
    subprocess.run([str(TOOLS / "keygen-offline.sh"), str(out), "Test Signer"], check=True)
    assert sorted(p.name for p in out.iterdir()) == ["artifact-signing.crt", "artifact-signing.key"]
    assert (out / "artifact-signing.key").stat().st_mode & 0o777 == 0o600
    assert (out / "artifact-signing.crt").stat().st_mode & 0o777 == 0o644

    again = subprocess.run(
        [str(TOOLS / "keygen-offline.sh"), str(out), "Test Signer"],
        capture_output=True, text=True,
    )
    assert again.returncode != 0
    assert "already exists" in again.stderr


def test_keygen_refuses_repository_paths():
    result = subprocess.run(
        [str(TOOLS / "keygen-offline.sh"), str(ROOT / "offline-keys-test")],
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "refusing" in result.stderr
    assert not (ROOT / "offline-keys-test").exists()


def test_export_copies_public_material_only():
    script = (TOOLS / "export-usb.sh").read_text(encoding="utf-8")
    assert "sbverify --cert" in script
    assert "verify_manifest.py" in script
    assert 'for artifact in "${ARTIFACTS[@]}"' in script
    assert 'cp "$ARTIFACT_DIR/$artifact" "$DEST/$artifact"' in script
    assert 'cp "$MANIFEST" "$DEST/manifest.json"' in script
    assert 'cp "$BOOT_CA" "$DEST/boot-ca.crt"' in script
    assert "-outform DER -out \"$DEST/db-cert.cer\"" in script
    # 私钥既不被读取也不被复制
    assert ".key" not in script.replace("artifact-signing.key", "")
    assert "cp " not in "\n".join(line for line in script.splitlines() if ".key" in line)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manifest(directory: Path, ca_sha256: str, *,
              snponly: bytes = b"signed-snponly",
              ipxe: bytes = b"signed-ipxe",
              noshell: dict[str, bytes] | None = None,
              controller_source: str = "dynamic",
              controller: str | None = None,
              controller_url_host: str | None = None,
              boot_https_port=4443,
              signer: str = "CN=Test Signer") -> dict:
    artifacts = {}
    for key, data in (("snponly", snponly), ("ipxe", ipxe)):
        name = f"{key}-sb.efi"
        (directory / name).write_bytes(data)
        artifacts[key] = {"file": name, "sha256": _sha256(data), "size": len(data)}
    doc = {
        "profile": "secureboot",
        "upstream_commit": "0123456789abcdef",
        "boot_https_port": boot_https_port,
        "controller_source": controller_source,
        "controller": controller,
        "controller_url_host": controller_url_host,
        "artifacts": artifacts,
        "signer": signer,
        "boot_ca_sha256": ca_sha256,
        "built_at": "2026-12-18T00:00:00+00:00",
        "tofu": False,
    }
    if noshell is not None:
        noshell_block = {}
        for key, data in noshell.items():
            name = f"{key}-sb-noshell.efi"
            (directory / name).write_bytes(data)
            noshell_block[key] = {"file": name, "sha256": _sha256(data), "size": len(data)}
        doc["noshell_artifacts"] = noshell_block
    return doc


def _run_verify_manifest(manifest: Path, artifact: Path, ca: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(TOOLS / "verify_manifest.py"),
         str(manifest), str(artifact), str(ca)],
        capture_output=True, text=True,
    )


def test_verify_manifest_checks_artifacts_boot_ca_controller_and_port(tmp_path):
    ca, ca_der = _make_cert(tmp_path, "bootca")
    artifact = tmp_path / "snponly-sb.efi"
    manifest = tmp_path / "manifest.json"
    good = _manifest(tmp_path, _sha256(ca_der))
    manifest.write_text(json.dumps(good), encoding="utf-8")
    assert _run_verify_manifest(manifest, artifact, ca).returncode == 0
    # 传入产物目录同样通过（两个产物都在目录内）
    assert _run_verify_manifest(manifest, tmp_path, ca).returncode == 0
    for port in (4443, "4443", " 4443 "):
        manifest.write_text(json.dumps({**good, "boot_https_port": port}), encoding="utf-8")
        assert _run_verify_manifest(manifest, artifact, ca).returncode == 0, port
    manifest.write_text(json.dumps(good), encoding="utf-8")

    bad_artifact = json.loads(json.dumps(good))
    bad_artifact["artifacts"]["snponly"]["sha256"] = "0" * 64
    manifest.write_text(json.dumps(bad_artifact), encoding="utf-8")
    result = _run_verify_manifest(manifest, artifact, ca)
    assert result.returncode == 1
    assert "artifact SHA-256 mismatch" in result.stderr

    bad_ipxe = json.loads(json.dumps(good))
    bad_ipxe["artifacts"]["ipxe"]["sha256"] = "0" * 64
    manifest.write_text(json.dumps(bad_ipxe), encoding="utf-8")
    result = _run_verify_manifest(manifest, artifact, ca)
    assert result.returncode == 1
    assert "ipxe" in result.stderr and "artifact SHA-256 mismatch" in result.stderr

    bad_size = json.loads(json.dumps(good))
    bad_size["artifacts"]["snponly"]["size"] = 1
    manifest.write_text(json.dumps(bad_size), encoding="utf-8")
    result = _run_verify_manifest(manifest, artifact, ca)
    assert result.returncode == 1
    assert "artifact size mismatch" in result.stderr

    bad_ca = {**good, "boot_ca_sha256": "0" * 64}
    manifest.write_text(json.dumps(bad_ca), encoding="utf-8")
    result = _run_verify_manifest(manifest, artifact, ca)
    assert result.returncode == 1
    assert "boot CA SHA-256 mismatch" in result.stderr

    # 可选 noshell 产物同样逐项校验
    with_noshell = _manifest(tmp_path, _sha256(ca_der),
                             noshell={"snponly": b"noshell-snponly"})
    manifest.write_text(json.dumps(with_noshell), encoding="utf-8")
    assert _run_verify_manifest(manifest, artifact, ca).returncode == 0
    (tmp_path / "snponly-sb-noshell.efi").write_bytes(b"tampered")
    result = _run_verify_manifest(manifest, artifact, ca)
    assert result.returncode == 1
    assert "noshell_artifacts" in result.stderr

    # 固定控制器：IPv6 控制器与方括号 URL 主机一致才通过
    fixed = _manifest(tmp_path, _sha256(ca_der), controller_source="fixed",
                      controller="fd00:80::2", controller_url_host="[fd00:80::2]")
    manifest.write_text(json.dumps(fixed), encoding="utf-8")
    assert _run_verify_manifest(manifest, artifact, ca).returncode == 0
    fixed_bad_host = {**fixed, "controller_url_host": "fd00:80::2"}
    manifest.write_text(json.dumps(fixed_bad_host), encoding="utf-8")
    assert _run_verify_manifest(manifest, artifact, ca).returncode == 2
    fixed_unnormalized = {**fixed, "controller": "fd00:0080::2"}
    manifest.write_text(json.dumps(fixed_unnormalized), encoding="utf-8")
    assert _run_verify_manifest(manifest, artifact, ca).returncode == 2
    fixed_reserved = {**fixed, "controller": "127.0.0.1", "controller_url_host": "127.0.0.1"}
    manifest.write_text(json.dumps(fixed_reserved), encoding="utf-8")
    assert _run_verify_manifest(manifest, artifact, ca).returncode == 2
    fixed_zoned = {**fixed, "controller": "fd00:80::2%eth0",
                   "controller_url_host": "[fd00:80::2%eth0]"}
    manifest.write_text(json.dumps(fixed_zoned), encoding="utf-8")
    result = _run_verify_manifest(manifest, artifact, ca)
    assert result.returncode == 2
    assert "zone id" in result.stderr
    dynamic_with_controller = {**good, "controller": "fd00:80::2"}
    manifest.write_text(json.dumps(dynamic_with_controller), encoding="utf-8")
    assert _run_verify_manifest(manifest, artifact, ca).returncode == 2

    for name, content in {
        "syntax.json": "{not json",
        "array.json": "[]",
        "legacy-v1.json": json.dumps({"artifact_sha256": _sha256(b"signed-snponly")}),
        "missing-field.json": json.dumps({"artifact_sha256": good["artifacts"]["snponly"]["sha256"]}),
    }.items():
        manifest.write_text(content, encoding="utf-8")
        result = _run_verify_manifest(manifest, artifact, ca)
        assert result.returncode == 2, name
        assert "ERROR:" in result.stderr

    for patch in (
        {"profile": "other"},
        {"signer": ""},
        {"built_at": ""},
        {"tofu": "false"},
        {"boot_https_port": 0},
        {"boot_https_port": "0"},
        {"boot_https_port": 65536},
        {"boot_https_port": "65536"},
        {"boot_https_port": True},
        {"boot_https_port": False},
        {"boot_https_port": ""},
        {"boot_https_port": "4443.0"},
        {"boot_https_port": "not-a-port"},
        {"upstream_commit": ""},
    ):
        bad = {**good, **patch}
        manifest.write_text(json.dumps(bad), encoding="utf-8")
        assert _run_verify_manifest(manifest, artifact, ca).returncode == 2, patch

    bad_files = json.loads(json.dumps(good))
    bad_files["artifacts"]["snponly"]["file"] = "../snponly-sb.efi"
    manifest.write_text(json.dumps(bad_files), encoding="utf-8")
    assert _run_verify_manifest(manifest, artifact, ca).returncode == 2

    ca.write_text("not a certificate", encoding="utf-8")
    manifest.write_text(json.dumps(good), encoding="utf-8")
    result = _run_verify_manifest(manifest, artifact, ca)
    assert result.returncode == 2
    assert "boot CA certificate could not be parsed" in result.stderr


def test_verify_manifest_requires_both_artifact_files(tmp_path):
    ca, ca_der = _make_cert(tmp_path, "bootca")
    artifact = tmp_path / "snponly-sb.efi"
    manifest = tmp_path / "manifest.json"
    good = _manifest(tmp_path, _sha256(ca_der))
    manifest.write_text(json.dumps(good), encoding="utf-8")
    (tmp_path / "ipxe-sb.efi").unlink()
    result = _run_verify_manifest(manifest, artifact, ca)
    assert result.returncode == 2
    assert "artifact file not found" in result.stderr


def test_verify_manifest_rejects_file_not_listed_in_manifest(tmp_path):
    ca, ca_der = _make_cert(tmp_path, "bootca")
    manifest = tmp_path / "manifest.json"
    good = _manifest(tmp_path, _sha256(ca_der))
    manifest.write_text(json.dumps(good), encoding="utf-8")
    extra = tmp_path / "extra-sb.efi"
    extra.write_bytes(b"tampered-extra")
    result = _run_verify_manifest(manifest, extra, ca)
    assert result.returncode == 2
    assert "not listed" in result.stderr
    assert _run_verify_manifest(manifest, tmp_path / "snponly-sb.efi", ca).returncode == 0
    assert _run_verify_manifest(manifest, tmp_path, ca).returncode == 0

    with_noshell = _manifest(tmp_path, _sha256(ca_der),
                             noshell={"snponly": b"noshell-snponly"})
    manifest.write_text(json.dumps(with_noshell), encoding="utf-8")
    assert _run_verify_manifest(
        manifest, tmp_path / "snponly-sb-noshell.efi", ca).returncode == 0


def test_export_usb_refuses_manifest_mismatch(tmp_path):
    cert, cert_der = _make_cert(tmp_path, "signer")
    ca, ca_der = _make_cert(tmp_path, "bootca")
    source = tmp_path / "secureboot"
    source.mkdir()
    manifest = source / "manifest.json"
    usb = tmp_path / "usb"
    usb.mkdir()

    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "sbverify"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{stub_dir}:{os.environ['PATH']}"}

    def run_export(usb_root: Path = usb) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(TOOLS / "export-usb.sh"), str(usb_root), str(cert), str(source), str(ca)],
            capture_output=True, text=True, env=env,
        )

    good = _manifest(source, _sha256(ca_der))
    manifest.write_text(json.dumps(good), encoding="utf-8")
    result = run_export()
    assert result.returncode == 0, result.stderr
    dest = usb / "hexchora-secureboot"
    assert (dest / "snponly-sb.efi").read_bytes() == b"signed-snponly"
    assert (dest / "ipxe-sb.efi").read_bytes() == b"signed-ipxe"
    assert (dest / "manifest.json").is_file()
    assert (dest / "boot-ca.crt").is_file()
    assert (dest / "db-cert.cer").read_bytes() == cert_der

    with_noshell = _manifest(source, _sha256(ca_der),
                             noshell={"snponly": b"noshell-snponly", "ipxe": b"noshell-ipxe"})
    manifest.write_text(json.dumps(with_noshell), encoding="utf-8")
    usb_noshell = tmp_path / "usb-noshell"
    usb_noshell.mkdir()
    result = run_export(usb_noshell)
    assert result.returncode == 0, result.stderr
    noshell_dest = usb_noshell / "hexchora-secureboot"
    assert (noshell_dest / "snponly-sb-noshell.efi").read_bytes() == b"noshell-snponly"
    assert (noshell_dest / "ipxe-sb-noshell.efi").read_bytes() == b"noshell-ipxe"

    # 回到无 noshell 的源目录再测篡改场景
    for name in ("snponly-sb-noshell.efi", "ipxe-sb-noshell.efi"):
        (source / name).unlink()
    manifest.write_text(json.dumps(good), encoding="utf-8")

    usb_bad_artifact = tmp_path / "usb-bad-artifact"
    usb_bad_artifact.mkdir()
    bad_artifact = json.loads(json.dumps(good))
    bad_artifact["artifacts"]["snponly"]["sha256"] = "0" * 64
    manifest.write_text(json.dumps(bad_artifact), encoding="utf-8")
    result = run_export(usb_bad_artifact)
    assert result.returncode != 0
    assert "artifact SHA-256 mismatch" in result.stderr
    assert not (usb_bad_artifact / "hexchora-secureboot").exists()

    usb_bad_ipxe = tmp_path / "usb-bad-ipxe"
    usb_bad_ipxe.mkdir()
    bad_ipxe = json.loads(json.dumps(good))
    bad_ipxe["artifacts"]["ipxe"]["sha256"] = "0" * 64
    manifest.write_text(json.dumps(bad_ipxe), encoding="utf-8")
    result = run_export(usb_bad_ipxe)
    assert result.returncode != 0
    assert "artifact SHA-256 mismatch" in result.stderr
    assert not (usb_bad_ipxe / "hexchora-secureboot").exists()

    usb_bad_ca = tmp_path / "usb-bad-ca"
    usb_bad_ca.mkdir()
    manifest.write_text(json.dumps({**good, "boot_ca_sha256": "0" * 64}), encoding="utf-8")
    result = run_export(usb_bad_ca)
    assert result.returncode != 0
    assert "boot CA SHA-256 mismatch" in result.stderr
    assert not (usb_bad_ca / "hexchora-secureboot").exists()


def test_check_host_is_read_only():
    script = (TOOLS / "check-host.sh").read_text(encoding="utf-8")
    for forbidden in ("rm ", "dd ", "> /sys", "efi-writevar", "mokutil --import"):
        assert forbidden not in script
    assert "SecureBoot" in script
    assert "SetupMode" in script
    assert "efi-readvar -v db" in script
    assert "db_contains_cert.py" in script
    assert "grep -qi" not in script


def test_db_contains_cert_matches_x509_and_sha256_entries(tmp_path):
    cert, der = _make_cert(tmp_path, "signer")
    other_cert, other_der = _make_cert(tmp_path, "other")

    x509_esl = tmp_path / "x509.esl"
    x509_esl.write_bytes(_esl([(X509_GUID, [other_der]), (X509_GUID, [der])]))
    result = _run_db_helper(cert, x509_esl)
    assert result.returncode == 0, result.stderr
    assert "x509" in result.stdout

    sha_esl = tmp_path / "sha256.esl"
    sha_esl.write_bytes(_esl([(SHA256_GUID, [hashlib.sha256(der).digest()])]))
    result = _run_db_helper(cert, sha_esl)
    assert result.returncode == 0, result.stderr
    assert "sha256" in result.stdout

    foreign_esl = tmp_path / "foreign.esl"
    foreign_esl.write_bytes(_esl([(X509_GUID, [other_der])]))
    result = _run_db_helper(cert, foreign_esl)
    assert result.returncode == 1
    assert "not found in db" in result.stdout


def test_db_contains_cert_rejects_invalid_cert_and_database(tmp_path):
    cert, der = _make_cert(tmp_path, "signer")

    empty_cert = tmp_path / "empty.crt"
    empty_cert.write_bytes(b"")
    assert _run_db_helper(empty_cert, tmp_path / "unused.esl").returncode == 2

    garbage_cert = tmp_path / "garbage.crt"
    garbage_cert.write_bytes(b"not a certificate")
    result = _run_db_helper(garbage_cert, tmp_path / "unused.esl")
    assert result.returncode == 2
    assert "certificate could not be parsed" in result.stderr

    valid_esl = _esl([(X509_GUID, [der])])
    for name, blob in {
        "empty.esl": b"",
        "truncated.esl": valid_esl[:12],
        "bad_size.esl": X509_GUID + struct.pack("<III", 10, 0, 16),
        "bad_entries.esl": X509_GUID + struct.pack("<III", 30, 0, 20),
        "no_entries.esl": X509_GUID + struct.pack("<III", 28, 0, 20),
        "trailing.esl": valid_esl + b"\x00",
    }.items():
        esl = tmp_path / name
        esl.write_bytes(blob)
        result = _run_db_helper(cert, esl)
        assert result.returncode == 2, name
        assert "ERROR:" in result.stderr, name


def test_check_host_uses_esl_parser_for_db_membership(tmp_path):
    cert, der = _make_cert(tmp_path, "signer")
    _, other_der = _make_cert(tmp_path, "other")
    match_esl = tmp_path / "match.esl"
    match_esl.write_bytes(_esl([(X509_GUID, [der])]))
    foreign_esl = tmp_path / "foreign.esl"
    foreign_esl.write_bytes(_esl([(X509_GUID, [other_der])]))

    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "efi-readvar"
    stub.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"-v\" ] && [ \"$2\" = \"db\" ] && [ \"$3\" = \"-o\" ]; then\n"
        "  cp \"$TEST_DB_ESL\" \"$4\"\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    base_env = {**os.environ, "PATH": f"{stub_dir}:{os.environ['PATH']}"}

    result = subprocess.run(
        [str(TOOLS / "check-host.sh"), str(cert)],
        capture_output=True, text=True, env={**base_env, "TEST_DB_ESL": str(match_esl)},
    )
    assert "ok    signing certificate present in db" in result.stdout

    result = subprocess.run(
        [str(TOOLS / "check-host.sh"), str(cert)],
        capture_output=True, text=True, env={**base_env, "TEST_DB_ESL": str(foreign_esl)},
    )
    assert "FAIL  signing certificate not found in db" in result.stdout

    invalid = tmp_path / "invalid.crt"
    invalid.write_text("not a certificate", encoding="utf-8")
    result = subprocess.run(
        [str(TOOLS / "check-host.sh"), str(invalid)],
        capture_output=True, text=True, env={**base_env, "TEST_DB_ESL": str(match_esl)},
    )
    assert "FAIL  certificate could not be parsed" in result.stdout


def test_scripts_are_executable():
    for name in ("keygen-offline.sh", "export-usb.sh", "check-host.sh", "enroll-redfish.sh"):
        mode = (TOOLS / name).stat().st_mode
        assert mode & os.X_OK, name


def test_redfish_tool_keeps_credentials_off_the_command_line():
    script = (TOOLS / "enroll-redfish.sh").read_text(encoding="utf-8")
    assert "HEXCHORA_BMC_USER" in script
    assert "HEXCHORA_BMC_PASSWORD" in script
    assert "--password" not in script
    assert "0o600" in script
    # 默认校验证书；关闭校验必须显式 --insecure
    assert 'args.insecure' in script
    assert "CERT_NONE" in script
