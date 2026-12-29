"""CA 私钥静态加密：密文格式、主密钥校验、明文拒绝与四类 CA 往返。"""

import os
from pathlib import Path

import pytest

from control_plane.app import pki
from control_plane.app.core.config import settings
from control_plane.app.pki import boot as boot_pki
from control_plane.app.pki import keyvault


def _key_files(pki_dir: Path) -> list[Path]:
    files = sorted(pki_dir.glob("ca/*/roots/*/ca.key"))
    boot_key = boot_pki.boot_ca_dir(pki_dir) / boot_pki.CA_KEY_FILENAME
    if boot_key.exists():
        files.append(boot_key)
    return files


def test_all_ca_keys_are_encrypted_envelopes(tmp_path):
    pki.ensure_ca_set(tmp_path)
    boot_pki.ensure_boot_pki(tmp_path, tmp_path / "certs", "IP:127.0.0.1")
    files = _key_files(tmp_path)
    assert len(files) == 4
    for path in files:
        blob = path.read_bytes()
        assert blob.startswith(keyvault.MAGIC), path
        assert b"PRIVATE KEY" not in blob, path
        assert path.stat().st_mode & 0o777 == 0o600


def test_missing_or_wrong_master_key_fails_closed(tmp_path, monkeypatch):
    pki.ensure_ca_set(tmp_path)
    key_path = next(tmp_path.glob("ca/users/roots/*/ca.key"))
    blob = key_path.read_bytes()
    context = f"users|{key_path.parent.name}"

    monkeypatch.setenv("HEXCHORA_CP_CA_MASTER_KEY_FILE", str(tmp_path / "missing.key"))
    with pytest.raises(keyvault.KeyVaultError, match="unreadable"):
        keyvault.decrypt_private_key(blob, context=context)

    wrong = tmp_path / "wrong.key"
    wrong.write_bytes(os.urandom(32))
    monkeypatch.setenv("HEXCHORA_CP_CA_MASTER_KEY_FILE", str(wrong))
    with pytest.raises(keyvault.KeyVaultError, match="authentication failed"):
        keyvault.decrypt_private_key(blob, context=context)


def test_master_key_length_and_context_binding(tmp_path, monkeypatch):
    pki.ensure_ca_set(tmp_path)
    key_path = next(tmp_path.glob("ca/nodes/roots/*/ca.key"))
    blob = key_path.read_bytes()
    root_id = key_path.parent.name

    bad = tmp_path / "short.key"
    bad.write_bytes(b"too-short")
    monkeypatch.setenv("HEXCHORA_CP_CA_MASTER_KEY_FILE", str(bad))
    with pytest.raises(keyvault.KeyVaultError, match="exactly 32 bytes"):
        keyvault.decrypt_private_key(blob, context=f"nodes|{root_id}")

    monkeypatch.delenv("HEXCHORA_CP_CA_MASTER_KEY_FILE", raising=False)
    with pytest.raises(keyvault.KeyVaultError, match="authentication failed"):
        keyvault.decrypt_private_key(blob, context=f"users|{root_id}")


def test_plaintext_ca_key_is_rejected(tmp_path):
    pki.ensure_ca_set(tmp_path)
    key_path = next(tmp_path.glob("ca/users/roots/*/ca.key"))
    key_path.write_bytes(b"-----BEGIN PRIVATE KEY-----\nplaintext\n-----END PRIVATE KEY-----\n")
    with pytest.raises(keyvault.KeyVaultError, match="plaintext CA private key"):
        pki.ensure_ca(tmp_path, "users")


def test_tampered_ciphertext_is_rejected(tmp_path):
    pki.ensure_ca_set(tmp_path)
    key_path = next(tmp_path.glob("ca/control/roots/*/ca.key"))
    blob = bytearray(key_path.read_bytes())
    blob[-2] = ord("A") if blob[-2] != ord("A") else ord("B")
    key_path.write_bytes(bytes(blob))
    with pytest.raises(keyvault.KeyVaultError):
        pki.ensure_ca(tmp_path, "control")


def test_validate_master_key_checks_readability_and_length(tmp_path, monkeypatch):
    missing = tmp_path / "missing.key"
    monkeypatch.setenv("HEXCHORA_CP_CA_MASTER_KEY_FILE", str(missing))
    with pytest.raises(keyvault.KeyVaultError, match="unreadable"):
        keyvault.validate_master_key()

    short = tmp_path / "short.key"
    short.write_bytes(b"short")
    monkeypatch.setenv("HEXCHORA_CP_CA_MASTER_KEY_FILE", str(short))
    with pytest.raises(keyvault.KeyVaultError, match="exactly 32 bytes"):
        keyvault.validate_master_key()

    valid = tmp_path / "valid.key"
    valid.write_bytes(os.urandom(32))
    monkeypatch.setenv("HEXCHORA_CP_CA_MASTER_KEY_FILE", str(valid))
    assert keyvault.validate_master_key() == valid


def test_plaintext_boot_ca_key_is_rejected(tmp_path):
    from control_plane.app.pki import boot as boot_pki

    pki_dir, certs = tmp_path / "pki", tmp_path / "certs"
    boot_pki.ensure_boot_pki(pki_dir, certs, "IP:127.0.0.1")
    key_path = boot_pki.boot_ca_dir(pki_dir) / boot_pki.CA_KEY_FILENAME
    key_path.write_bytes(b"-----BEGIN PRIVATE KEY-----\nplaintext\n-----END PRIVATE KEY-----\n")
    with pytest.raises(keyvault.KeyVaultError, match="plaintext CA private key"):
        boot_pki.ensure_boot_pki(pki_dir, certs, "IP:127.0.0.1")
