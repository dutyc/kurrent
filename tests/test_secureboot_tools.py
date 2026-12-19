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
    assert 'cp "$SIGNED" "$DEST/snponly-sb.efi"' in script
    assert 'cp "$MANIFEST" "$DEST/manifest.json"' in script
    assert 'cp "$BOOT_CA" "$DEST/boot-ca.crt"' in script
    assert "-outform DER -out \"$DEST/db-cert.cer\"" in script
    # 私钥既不被读取也不被复制
    assert ".key" not in script.replace("artifact-signing.key", "")
    assert "cp " not in "\n".join(line for line in script.splitlines() if ".key" in line)


def _manifest(artifact_sha256: str, ca_sha256: str) -> dict:
    return {
        "artifact_sha256": artifact_sha256,
        "signer": "CN=Test Signer",
        "built_at": "2026-12-18T00:00:00+00:00",
        "boot_https_port": 4443,
        "boot_ca_sha256": ca_sha256,
    }


def _run_verify_manifest(manifest: Path, artifact: Path, ca: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(TOOLS / "verify_manifest.py"),
         str(manifest), str(artifact), str(ca)],
        capture_output=True, text=True,
    )


def test_verify_manifest_checks_artifact_and_boot_ca(tmp_path):
    ca, ca_der = _make_cert(tmp_path, "bootca")
    artifact = tmp_path / "snponly-sb.efi"
    artifact.write_bytes(b"signed-efi")
    good = _manifest(hashlib.sha256(artifact.read_bytes()).hexdigest(),
                     hashlib.sha256(ca_der).hexdigest())
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(good), encoding="utf-8")
    assert _run_verify_manifest(manifest, artifact, ca).returncode == 0

    bad_artifact = {**good, "artifact_sha256": "0" * 64}
    manifest.write_text(json.dumps(bad_artifact), encoding="utf-8")
    result = _run_verify_manifest(manifest, artifact, ca)
    assert result.returncode == 1
    assert "artifact SHA-256 mismatch" in result.stderr

    bad_ca = {**good, "boot_ca_sha256": "0" * 64}
    manifest.write_text(json.dumps(bad_ca), encoding="utf-8")
    result = _run_verify_manifest(manifest, artifact, ca)
    assert result.returncode == 1
    assert "boot CA SHA-256 mismatch" in result.stderr

    for name, content in {
        "syntax.json": "{not json",
        "array.json": "[]",
        "missing-field.json": json.dumps({"artifact_sha256": good["artifact_sha256"]}),
    }.items():
        manifest.write_text(content, encoding="utf-8")
        result = _run_verify_manifest(manifest, artifact, ca)
        assert result.returncode == 2, name
        assert "ERROR:" in result.stderr

    ca.write_text("not a certificate", encoding="utf-8")
    manifest.write_text(json.dumps(good), encoding="utf-8")
    result = _run_verify_manifest(manifest, artifact, ca)
    assert result.returncode == 2
    assert "boot CA certificate could not be parsed" in result.stderr


def test_export_usb_refuses_manifest_mismatch(tmp_path):
    cert, cert_der = _make_cert(tmp_path, "signer")
    ca, ca_der = _make_cert(tmp_path, "bootca")
    artifact = tmp_path / "snponly-sb.efi"
    artifact.write_bytes(b"signed-efi")
    manifest = tmp_path / "manifest.json"
    usb = tmp_path / "usb"
    usb.mkdir()

    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "sbverify"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{stub_dir}:{os.environ['PATH']}"}

    def run_export() -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(TOOLS / "export-usb.sh"), str(usb), str(cert), str(artifact),
             str(ca), str(manifest)],
            capture_output=True, text=True, env=env,
        )

    good = _manifest(hashlib.sha256(b"signed-efi").hexdigest(),
                     hashlib.sha256(ca_der).hexdigest())
    manifest.write_text(json.dumps(good), encoding="utf-8")
    result = run_export()
    assert result.returncode == 0, result.stderr
    dest = usb / "kurrent-secureboot"
    assert (dest / "snponly-sb.efi").read_bytes() == b"signed-efi"
    assert (dest / "manifest.json").is_file()
    assert (dest / "boot-ca.crt").is_file()
    assert (dest / "db-cert.cer").read_bytes() == cert_der

    usb_bad_artifact = tmp_path / "usb-bad-artifact"
    usb_bad_artifact.mkdir()
    manifest.write_text(json.dumps({**good, "artifact_sha256": "0" * 64}), encoding="utf-8")
    usb = usb_bad_artifact
    result = run_export()
    assert result.returncode != 0
    assert "artifact SHA-256 mismatch" in result.stderr
    assert not (usb / "kurrent-secureboot").exists()

    usb_bad_ca = tmp_path / "usb-bad-ca"
    usb_bad_ca.mkdir()
    manifest.write_text(json.dumps({**good, "boot_ca_sha256": "0" * 64}), encoding="utf-8")
    usb = usb_bad_ca
    result = run_export()
    assert result.returncode != 0
    assert "boot CA SHA-256 mismatch" in result.stderr
    assert not (usb / "kurrent-secureboot").exists()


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
    assert "KURRENT_BMC_USER" in script
    assert "KURRENT_BMC_PASSWORD" in script
    assert "--password" not in script
    assert "0o600" in script
    # 默认校验证书；关闭校验必须显式 --insecure
    assert 'args.insecure' in script
    assert "CERT_NONE" in script
