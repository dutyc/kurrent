#!/usr/bin/env python3
"""Verify that a Secure Boot build manifest matches the signed EFI artifacts and boot CA.

Usage:
  verify_manifest.py <manifest.json> <artifact-dir-or-signed-efi> <boot-ca.crt>

The manifest's artifact files are resolved next to the given signed EFI (or inside
the given directory); both required artifacts and optional no-shell artifacts are
checked for filename, SHA-256 and size.

Exit status: 0 consistent, 1 mismatch, 2 invalid input.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import subprocess
import sys
from pathlib import Path

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ARTIFACT_KEYS = ("snponly", "ipxe")
_ARTIFACT_ENTRY_FIELDS = {"file", "sha256", "size"}
_REQUIRED_MANIFEST_KEYS = {
    "profile", "upstream_commit", "boot_https_port", "controller_source",
    "controller", "controller_url_host", "artifacts", "signer",
    "boot_ca_sha256", "built_at", "tofu",
}
_OPTIONAL_MANIFEST_KEYS = {"noshell_artifacts"}
_ALLOWED_MANIFEST_KEYS = _REQUIRED_MANIFEST_KEYS | _OPTIONAL_MANIFEST_KEYS


class InputError(ValueError):
    pass


class MismatchError(RuntimeError):
    pass


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise InputError(f"artifact not readable: {path}") from exc
    return digest.hexdigest()


def _cert_der_sha256(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise InputError(f"boot CA not readable: {path}") from exc
    if not data:
        raise InputError(f"boot CA file is empty: {path}")
    form = "PEM" if data.lstrip().startswith(b"-----BEGIN") else "DER"
    try:
        result = subprocess.run(
            ["openssl", "x509", "-inform", form, "-in", str(path), "-outform", "DER"],
            capture_output=True,
        )
    except FileNotFoundError as exc:
        raise InputError("openssl not found") from exc
    if result.returncode != 0 or not result.stdout:
        raise InputError(f"boot CA certificate could not be parsed: {path}")
    return hashlib.sha256(result.stdout).hexdigest()


def _manifest_hash(value, field: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise InputError(f"manifest field {field} is missing or not a SHA-256 hex digest")
    return value.lower()


def _safe_file_name(value, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise InputError(f"manifest field {field} must be a file name")
    if value in (".", "..") or "/" in value or "\\" in value:
        raise InputError(f"manifest field {field} must be a plain file name: {value}")
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise InputError(f"manifest field {field} contains whitespace or control characters")
    return value


def _artifact_entries(block, key: str) -> list[dict]:
    if block is None:
        return []
    if not isinstance(block, dict):
        raise InputError(f"manifest field {key} must be a JSON object")
    entries = []
    for name, raw in block.items():
        if name not in _ARTIFACT_KEYS or not isinstance(raw, dict):
            raise InputError(f"manifest field {key} has an invalid artifact entry: {name!r}")
        if set(raw) != _ARTIFACT_ENTRY_FIELDS:
            raise InputError(f"manifest field {key}.{name} must contain file, sha256 and size")
        entries.append({
            "key": name,
            "block": key,
            "file": _safe_file_name(raw.get("file"), f"{key}.{name}.file"),
            "sha256": _manifest_hash(raw.get("sha256"), f"{key}.{name}.sha256"),
            "size": _entry_size(raw.get("size"), f"{key}.{name}.size"),
        })
    return entries


def _entry_size(value, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InputError(f"manifest field {field} must be a non-negative integer")
    return value


def _valid_port(value) -> int:
    if isinstance(value, bool):
        raise InputError("manifest field boot_https_port must be an integer port")
    if isinstance(value, str):
        value = value.strip()
        if not value.isascii() or not value.isdigit():
            raise InputError("manifest field boot_https_port must be an integer port")
        value = int(value)
    if not isinstance(value, int) or not 1 <= value <= 65535:
        raise InputError("manifest field boot_https_port must be an integer port")
    return value


def _validate_controller(manifest: dict) -> None:
    source = manifest.get("controller_source")
    controller = manifest.get("controller")
    url_host = manifest.get("controller_url_host")
    if source == "dynamic":
        if controller is not None or url_host is not None:
            raise InputError(
                "manifest controller and controller_url_host must be null when controller_source=dynamic")
        return
    if source != "fixed":
        raise InputError("manifest field controller_source must be dynamic or fixed")
    if not isinstance(controller, str) or not isinstance(url_host, str):
        raise InputError(
            "manifest controller and controller_url_host must be strings when controller_source=fixed")
    if "%" in controller:
        raise InputError("manifest controller must not include a zone id")
    try:
        addr = ipaddress.ip_address(controller)
    except ValueError as exc:
        raise InputError(f"manifest controller is not an IP address: {controller}") from exc
    if addr.version == 6 and addr.ipv4_mapped is not None:
        raise InputError("manifest controller must not be an IPv4-mapped IPv6 address")
    if addr.is_loopback or addr.is_unspecified or addr.is_link_local or addr.is_multicast:
        raise InputError(f"manifest controller must not be a reserved address: {controller}")
    normalized = str(addr)
    if controller != normalized:
        raise InputError(f"manifest controller must be a normalized IP literal: {controller}")
    expected_host = f"[{normalized}]" if addr.version == 6 else normalized
    if url_host != expected_host:
        raise InputError(
            f"manifest controller_url_host must be {expected_host} for controller {normalized}")


def verify(manifest_path: Path, artifact_path: Path, boot_ca: Path) -> None:
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise InputError(f"manifest not readable: {manifest_path}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InputError(f"manifest is not valid JSON: {manifest_path}") from exc
    if not isinstance(manifest, dict):
        raise InputError("manifest must be a JSON object")
    keys = set(manifest)
    if not _REQUIRED_MANIFEST_KEYS <= keys <= _ALLOWED_MANIFEST_KEYS:
        missing = sorted(_REQUIRED_MANIFEST_KEYS - keys)
        unknown = sorted(keys - _ALLOWED_MANIFEST_KEYS)
        detail = []
        if missing:
            detail.append("missing " + ", ".join(missing))
        if unknown:
            detail.append("unknown " + ", ".join(unknown))
        raise InputError("manifest fields invalid: " + "; ".join(detail))
    if manifest.get("profile") != "secureboot":
        raise InputError("manifest field profile must be secureboot")
    for field in ("upstream_commit", "signer", "built_at"):
        value = manifest.get(field)
        if not isinstance(value, str) or not value.strip():
            raise InputError(f"manifest field {field} must be a non-empty string")
    if not isinstance(manifest.get("tofu"), bool):
        raise InputError("manifest field tofu must be a boolean")
    _valid_port(manifest.get("boot_https_port"))
    expected_ca = _manifest_hash(manifest.get("boot_ca_sha256"), "boot_ca_sha256")
    _validate_controller(manifest)

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict) or set(artifacts) != set(_ARTIFACT_KEYS):
        raise InputError("manifest field artifacts must contain exactly snponly and ipxe")
    entries = _artifact_entries(artifacts, "artifacts")
    if "noshell_artifacts" in manifest:
        if not isinstance(manifest.get("noshell_artifacts"), dict):
            raise InputError("manifest field noshell_artifacts must be a JSON object")
        entries += _artifact_entries(manifest.get("noshell_artifacts"), "noshell_artifacts")

    if artifact_path.is_dir():
        artifact_root = artifact_path
    elif artifact_path.is_file():
        artifact_root = artifact_path.parent
        listed_files = {entry["file"] for entry in entries}
        if artifact_path.name not in listed_files:
            raise InputError(
                f"signed artifact is not listed in the manifest: {artifact_path.name}")
    else:
        raise InputError(f"signed artifact not found: {artifact_path}")

    for entry in entries:
        path = artifact_root / entry["file"]
        if not path.is_file():
            raise InputError(f"artifact file not found: {path}")
        actual_sha = _sha256_file(path)
        if actual_sha != entry["sha256"]:
            raise MismatchError(
                f"artifact SHA-256 mismatch ({entry['block']}.{entry['key']}: {entry['file']}): "
                f"manifest {entry['sha256']}, file {actual_sha}")
        actual_size = path.stat().st_size
        if actual_size != entry["size"]:
            raise MismatchError(
                f"artifact size mismatch ({entry['block']}.{entry['key']}: {entry['file']}): "
                f"manifest {entry['size']}, file {actual_size}")

    if not boot_ca.is_file():
        raise InputError(f"boot CA not found: {boot_ca}")
    actual_ca = _cert_der_sha256(boot_ca)
    if actual_ca != expected_ca:
        raise MismatchError(
            f"boot CA SHA-256 mismatch: manifest {expected_ca}, certificate {actual_ca}"
        )


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(f"usage: {argv[0]} <manifest.json> <artifact-dir-or-signed-efi> <boot-ca.crt>",
              file=sys.stderr)
        return 2
    try:
        verify(Path(argv[1]), Path(argv[2]), Path(argv[3]))
    except MismatchError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except (InputError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
