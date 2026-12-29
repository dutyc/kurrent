#!/usr/bin/env bash
#
# Read-only Secure Boot preflight for the target machine.
#   check-host.sh [artifact-signing.crt]
#
# Reports firmware mode, Secure Boot state, and whether the given signing
# certificate appears in db. Requires no root. Exit status is non-zero when a
# hard requirement fails.

set -uo pipefail

CERT="${1:-}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FAIL=0
WARN=0

ok()   { echo "  ok    $*"; }
warn() { echo "  warn  $*"; WARN=$((WARN + 1)); }
fail() { echo "  FAIL  $*"; FAIL=$((FAIL + 1)); }

echo "hexchora Secure Boot preflight"

if [[ -d /sys/firmware/efi ]]; then
  ok "booted in UEFI mode"
else
  fail "not booted in UEFI mode (no /sys/firmware/efi)"
fi

efi_var_byte() {
  local name="$1" path
  path="$(find /sys/firmware/efi/efivars -maxdepth 1 -name "${name}-*" -print -quit 2>/dev/null)"
  [[ -n "$path" && -r "$path" ]] || return 1
  # First 4 bytes are attributes; the value starts at byte 5.
  od -An -tu1 -j4 -N1 "$path" 2>/dev/null | tr -d ' '
}

SB_STATE="$(efi_var_byte SecureBoot || true)"
SETUP_STATE="$(efi_var_byte SetupMode || true)"
case "$SB_STATE" in
  1) ok "SecureBoot=1 (enforcing)" ;;
  0) fail "SecureBoot=0 (disabled or Setup Mode)" ;;
  *) warn "SecureBoot variable unavailable; check firmware settings manually" ;;
esac
case "$SETUP_STATE" in
  1) warn "SetupMode=1: db can be modified; enable User Mode after enrolment" ;;
  0) ok "SetupMode=0 (User Mode)" ;;
  *) : ;;
esac

if command -v mokutil >/dev/null; then
  mokutil --sb-state 2>&1 | sed 's/^/  info  /'
else
  warn "mokutil not installed; cannot print a summary"
fi

if [[ -n "$CERT" ]]; then
  if [[ ! -f "$CERT" ]]; then
    fail "certificate not found: $CERT"
    CERT=""
  else
    FP="$(openssl x509 -in "$CERT" -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2 || true)"
    if [[ -z "$FP" ]]; then
      fail "certificate could not be parsed: $CERT"
      CERT=""
    fi
  fi
fi

if command -v efi-readvar >/dev/null; then
  if [[ -n "$CERT" ]]; then
    if ! command -v python3 >/dev/null; then
      fail "python3 not installed; cannot parse db signature lists"
    else
      DB_RESULT="$(python3 "$SCRIPT_DIR/db_contains_cert.py" "$CERT" 2>&1)"
      DB_RC=$?
      case "$DB_RC" in
        0) ok "signing certificate present in db" ;;
        1) fail "signing certificate not found in db (sha256 ${FP})" ;;
        *) fail "cannot verify signing certificate in db: ${DB_RESULT}" ;;
      esac
    fi
  else
    echo "  info  db entries:"
    efi-readvar -v db 2>/dev/null | sed -n '1,20p' | sed 's/^/        /'
  fi
elif [[ -n "$CERT" ]]; then
  warn "efi-readvar not installed; cannot verify db membership automatically"
fi

echo
if [[ $FAIL -gt 0 ]]; then
  echo "preflight failed ($FAIL requirement(s), $WARN warning(s))"
  exit 1
fi
echo "preflight passed ($WARN warning(s))"
