#!/usr/bin/env python3
"""Check whether a certificate is present in a UEFI db signature database.

Usage:
  db_contains_cert.py <certificate> [esl-file]

Without <esl-file>, the db signature lists are exported with `efi-readvar -v db -o`.
Exit status: 0 match, 1 not found, 2 invalid input or export/parse failure.
"""

from __future__ import annotations

import hashlib
import hmac
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

EFI_CERT_X509_GUID = uuid.UUID("a5c059a1-94e4-4aa7-87b5-ab155c2bf072").bytes_le
EFI_CERT_SHA256_GUID = uuid.UUID("c1c41626-504c-4092-aca9-41f936934328").bytes_le
LIST_HEADER_SIZE = 28
OWNER_SIZE = 16


def load_cert_der(path: Path) -> bytes:
    if not path.is_file():
        raise ValueError(f"certificate not found: {path}")
    data = path.read_bytes()
    if not data:
        raise ValueError(f"certificate file is empty: {path}")
    pem = data.lstrip().startswith(b"-----BEGIN")
    form = "PEM" if pem else "DER"
    try:
        result = subprocess.run(
            ["openssl", "x509", "-inform", form, "-in", str(path), "-outform", "DER"],
            capture_output=True,
        )
    except FileNotFoundError as exc:
        raise ValueError("openssl not found") from exc
    if result.returncode != 0 or not result.stdout:
        raise ValueError(f"certificate could not be parsed: {path}")
    return result.stdout


def export_db_esl() -> bytes:
    tmpdir = Path(tempfile.mkdtemp(prefix="hexchora-db-esl-"))
    esl = tmpdir / "db.esl"
    try:
        try:
            result = subprocess.run(
                ["efi-readvar", "-v", "db", "-o", str(esl)],
                capture_output=True,
            )
        except FileNotFoundError as exc:
            raise ValueError("efi-readvar not found") from exc
        if result.returncode != 0:
            raise ValueError(f"efi-readvar failed to read db (exit {result.returncode})")
        if not esl.is_file():
            raise ValueError("efi-readvar did not produce a db signature list file")
        return esl.read_bytes()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def match_esl(cert_der: bytes, blob: bytes) -> str | None:
    if not blob:
        raise ValueError("db signature list is empty")
    digest = hashlib.sha256(cert_der).digest()
    matched: str | None = None
    list_count = 0
    entry_count = 0
    offset = 0
    while offset < len(blob):
        if len(blob) - offset < LIST_HEADER_SIZE:
            raise ValueError("truncated EFI_SIGNATURE_LIST header")
        sig_type = blob[offset:offset + 16]
        list_size, header_size, sig_size = struct.unpack_from("<III", blob, offset + 16)
        if list_size < LIST_HEADER_SIZE or offset + list_size > len(blob):
            raise ValueError("invalid EFI_SIGNATURE_LIST size")
        if sig_size < OWNER_SIZE:
            raise ValueError("invalid EFI_SIGNATURE_DATA size")
        body_start = offset + LIST_HEADER_SIZE + header_size
        body_end = offset + list_size
        if body_start > body_end:
            raise ValueError("invalid EFI_SIGNATURE_LIST header size")
        area = body_end - body_start
        if area % sig_size != 0:
            raise ValueError("EFI_SIGNATURE_LIST entry area is not aligned")
        for index in range(area // sig_size):
            start = body_start + index * sig_size
            signature = blob[start + OWNER_SIZE:start + sig_size]
            entry_count += 1
            if matched:
                continue
            if sig_type == EFI_CERT_X509_GUID and signature == cert_der:
                matched = "x509"
            elif (sig_type == EFI_CERT_SHA256_GUID and len(signature) == 32
                  and hmac.compare_digest(signature, digest)):
                matched = "sha256"
        list_count += 1
        offset += list_size
    if list_count == 0 or entry_count == 0:
        raise ValueError("db signature list has no entries")
    return matched


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(f"usage: {argv[0]} <certificate> [esl-file]", file=sys.stderr)
        return 2
    try:
        cert_der = load_cert_der(Path(argv[1]))
        blob = Path(argv[2]).read_bytes() if len(argv) == 3 else export_db_esl()
        matched = match_esl(cert_der, blob)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if matched:
        print(f"matched as {matched}")
        return 0
    print(f"certificate sha256 {hashlib.sha256(cert_der).hexdigest()} not found in db")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
