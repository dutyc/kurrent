#!/usr/bin/env bash
#
# Prepare a USB (or BMC virtual-media) directory for Secure Boot provisioning:
#   db-cert.cer        artifact signing certificate in DER (UEFI db import)
#   snponly-sb.efi     signed default UEFI firmware
#   ipxe-sb.efi        signed all-driver UEFI firmware (boot_firmware=full)
#   manifest.json      build manifest matching the signed artifacts
#   boot-ca.crt        boot HTTPS CA (for the firmware build / audit)
#   README.txt         operator instructions
#   optional no-shell artifacts from noshell_artifacts in the manifest
#
# Only public material is copied. Private keys are never read or written.

set -euo pipefail

usage() {
  echo "usage: $0 <usb-root> <artifact-signing.crt> <secureboot-dir> <boot-ca.crt>" >&2
  exit 2
}

[[ $# -eq 4 ]] || usage
USB_ROOT="$1"
ARTIFACT_CERT="$2"
ARTIFACT_DIR="$3"
BOOT_CA="$4"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANIFEST="$ARTIFACT_DIR/manifest.json"

command -v openssl >/dev/null || { echo "ERROR: openssl not found" >&2; exit 1; }
command -v sbverify >/dev/null || { echo "ERROR: sbverify not found (sbsigntool)" >&2; exit 1; }
command -v python3 >/dev/null || { echo "ERROR: python3 not found" >&2; exit 1; }

[[ -d "$USB_ROOT" ]] || { echo "ERROR: $USB_ROOT is not a directory" >&2; exit 1; }
[[ -d "$ARTIFACT_DIR" ]] || { echo "ERROR: $ARTIFACT_DIR is not a directory" >&2; exit 1; }
[[ -f "$MANIFEST" ]] || { echo "ERROR: manifest not found: $MANIFEST" >&2; exit 1; }
[[ -f "$ARTIFACT_CERT" ]] || { echo "ERROR: signing certificate not found: $ARTIFACT_CERT" >&2; exit 1; }
[[ -f "$BOOT_CA" ]] || { echo "ERROR: boot CA not found: $BOOT_CA" >&2; exit 1; }

python3 "$SCRIPT_DIR/verify_manifest.py" "$MANIFEST" "$ARTIFACT_DIR" "$BOOT_CA" \
  || { echo "ERROR: manifest verification failed" >&2; exit 1; }

mapfile -t ARTIFACTS < <(python3 - "$MANIFEST" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    manifest = json.load(handle)

names = []
for block in ("artifacts", "noshell_artifacts"):
    entries = manifest.get(block)
    if not isinstance(entries, dict):
        continue
    for key in ("snponly", "ipxe"):
        entry = entries.get(key)
        if isinstance(entry, dict) and isinstance(entry.get("file"), str):
            names.append(entry["file"])
for name in dict.fromkeys(names):
    print(name)
PY
)
[[ ${#ARTIFACTS[@]} -ge 2 ]] || { echo "ERROR: manifest has no complete artifact set" >&2; exit 1; }

for artifact in "${ARTIFACTS[@]}"; do
  case "$artifact" in
    *-sb.efi|*-sb-noshell.efi) ;;
    *) echo "ERROR: unexpected artifact name in manifest: $artifact" >&2; exit 1 ;;
  esac
  case "$artifact" in
    */*|*\\*|.*) echo "ERROR: manifest artifact must be a plain file name: $artifact" >&2; exit 1 ;;
  esac
  [[ -f "$ARTIFACT_DIR/$artifact" ]] || { echo "ERROR: signed artifact not found: $artifact" >&2; exit 1; }
  sbverify --cert "$ARTIFACT_CERT" "$ARTIFACT_DIR/$artifact" >/dev/null \
    || { echo "ERROR: artifact is not signed by $ARTIFACT_CERT: $artifact" >&2; exit 1; }
done

DEST="$USB_ROOT/hexchora-secureboot"
mkdir -p "$DEST"

for artifact in "${ARTIFACTS[@]}"; do
  cp "$ARTIFACT_DIR/$artifact" "$DEST/$artifact"
done
cp "$MANIFEST" "$DEST/manifest.json"
cp "$BOOT_CA" "$DEST/boot-ca.crt"
openssl x509 -in "$ARTIFACT_CERT" -outform DER -out "$DEST/db-cert.cer"

cat > "$DEST/README.txt" <<'EOF'
hexchora Secure Boot provisioning
===============================

Public material only. No private key is included.

1. Firmware setup: disable CSM, enable Secure Boot, enter Setup Mode.
2. Key Management: import db-cert.cer into the db (or use BMC/Redfish
   SecureBoot database upload). Keep the platform vendor KEK/PK policy as is.
3. Boot snponly-sb.efi from this media (or the firmware HTTP Boot path);
   devices configured with boot_firmware=full use ipxe-sb.efi. The image
   talks to the controller over HTTPS on the boot CA port and refuses any
   certificate not issued by boot-ca.crt.
4. Re-enrol after any firmware update that clears db.

Recovery: to retire this signing key, clear db and boot a newly signed image.
EOF

echo "exported to $DEST"
( cd "$DEST" && sha256sum * )
