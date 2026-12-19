#!/usr/bin/env python3
"""Verify that a Secure Boot build manifest matches the signed EFI and boot CA.

Usage:
  verify_manifest.py <manifest.json> <signed-efi> <boot-ca.crt>

Exit status: 0 consistent, 1 mismatch, 2 invalid input.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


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
        raise InputError(f"signed artifact not readable: {path}") from exc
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


def _manifest_hash(manifest: dict, key: str) -> str:
    value = manifest.get(key)
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise InputError(f"manifest field {key} is missing or not a SHA-256 hex digest")
    return value.lower()


def verify(manifest_path: Path, artifact: Path, boot_ca: Path) -> None:
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise InputError(f"manifest not readable: {manifest_path}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InputError(f"manifest is not valid JSON: {manifest_path}") from exc
    if not isinstance(manifest, dict):
        raise InputError("manifest must be a JSON object")
    expected_artifact = _manifest_hash(manifest, "artifact_sha256")
    expected_ca = _manifest_hash(manifest, "boot_ca_sha256")

    if not artifact.is_file():
        raise InputError(f"signed artifact not found: {artifact}")
    actual_artifact = _sha256_file(artifact)
    if actual_artifact != expected_artifact:
        raise MismatchError(
            f"artifact SHA-256 mismatch: manifest {expected_artifact}, file {actual_artifact}"
        )

    if not boot_ca.is_file():
        raise InputError(f"boot CA not found: {boot_ca}")
    actual_ca = _cert_der_sha256(boot_ca)
    if actual_ca != expected_ca:
        raise MismatchError(
            f"boot CA SHA-256 mismatch: manifest {expected_ca}, certificate {actual_ca}"
        )


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print(f"usage: {argv[0]} <manifest.json> <signed-efi> <boot-ca.crt>", file=sys.stderr)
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
