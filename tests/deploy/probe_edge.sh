#!/usr/bin/env bash
# P1/P2/P3 部署形态验收：在真实容器上验证 I1/I2/I9/I11、主体类隔离、会话吊销、
# token scope、CRL 落盘与审计字段。前置：docker compose up -d 已运行；宿主机有 curl/python3/ss。
#
# 管理地址（默认取 admin.conf 的 server，否则 127.0.0.1）：
#   HEXCHORA_MANAGEMENT_ADDR=192.168.80.2 bash tests/deploy/probe_edge.sh
#   HEXCHORA_MANAGEMENT_ADDR='[fd00:80::2]' bash tests/deploy/probe_edge.sh
#   HEXCHORA_MANAGEMENT_ADDR='[::1]' bash tests/deploy/probe_edge.sh
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
# 运行时状态在仓库外的状态根；旧布局仍在仓库内时回退到 control_plane/state。
STATE="${HEXCHORA_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/hexchora}"
if [ -f "$STATE/control-plane/state/admin.conf" ]; then
    ADMIN_STATE="$STATE/control-plane/state"
else
    ADMIN_STATE="$ROOT/control_plane/state"
fi
CERT="$ADMIN_STATE/pki/users/admin/client.crt"
KEY="$ADMIN_STATE/pki/users/admin/client.key"

# 管理地址：显式环境变量优先；否则从 admin.conf 的 server 字段取主机与端口；最后回退 127.0.0.1。
MANAGEMENT_RAW="${HEXCHORA_MANAGEMENT_ADDR:-}"
if [ -z "$MANAGEMENT_RAW" ] && [ -f "$ADMIN_STATE/admin.conf" ]; then
    ADMIN_SERVER=$(sed -n 's/^server:[[:space:]]*//p' "$ADMIN_STATE/admin.conf" | head -n 1)
    if [ -n "$ADMIN_SERVER" ]; then
        MANAGEMENT_RAW=$(python3 -c '
import sys
from urllib.parse import urlsplit
u = urlsplit(sys.argv[1])
h = u.hostname or ""
if h:
    host = f"[{h}]" if ":" in h else h
    print(host + (f":{u.port}" if u.port else ""))
' "$ADMIN_SERVER" 2>/dev/null)
    fi
fi
MANAGEMENT_RAW="${MANAGEMENT_RAW:-127.0.0.1}"
is_ipv6_literal() {
    python3 -c '
import ipaddress, sys
try:
    addr = ipaddress.ip_address(sys.argv[1])
except ValueError:
    sys.exit(1)
sys.exit(0 if addr.version == 6 else 1)
' "$1" 2>/dev/null
}
MGMT_HOST=""
MGMT_PORT=""
if [[ "$MANAGEMENT_RAW" =~ ^\[([^][:space:]]+)\](:([0-9]+))?$ ]]; then
    if ! is_ipv6_literal "${BASH_REMATCH[1]}"; then
        printf 'probe_edge: invalid management address: %s\n' "$MANAGEMENT_RAW" >&2
        exit 2
    fi
    MGMT_HOST="[${BASH_REMATCH[1]}]"
    MGMT_PORT="${BASH_REMATCH[3]:-}"
elif [[ "$MANAGEMENT_RAW" =~ ^([A-Za-z0-9._-]+):([0-9]+)$ ]]; then
    MGMT_HOST="${BASH_REMATCH[1]}"
    MGMT_PORT="${BASH_REMATCH[2]}"
elif [[ "$MANAGEMENT_RAW" == *:* ]]; then
    # 未加方括号的 IPv6 字面量（无端口）→ 校验后补方括号
    if ! is_ipv6_literal "$MANAGEMENT_RAW"; then
        printf 'probe_edge: invalid management address: %s\n' "$MANAGEMENT_RAW" >&2
        exit 2
    fi
    MGMT_HOST="[$MANAGEMENT_RAW]"
else
    MGMT_HOST="$MANAGEMENT_RAW"
fi
MGMT_ADDR="${MGMT_HOST#[}"
MGMT_ADDR="${MGMT_ADDR%]}"
if [ -z "$MGMT_ADDR" ] || [[ ! "$MGMT_ADDR" =~ ^[A-Za-z0-9._:-]+$ ]]; then
    printf 'probe_edge: invalid management address: %s\n' "$MANAGEMENT_RAW" >&2
    exit 2
fi
if [ -n "$MGMT_PORT" ] && { [[ ! "$MGMT_PORT" =~ ^[0-9]+$ ]] || [ "$MGMT_PORT" -lt 1 ] || [ "$MGMT_PORT" -gt 65535 ]; }; then
    printf 'probe_edge: invalid management port: %s\n' "$MGMT_PORT" >&2
    exit 2
fi
MGMT_AUTHORITY="${MGMT_HOST}${MGMT_PORT:+:${MGMT_PORT}}"
MGMT_HTTP="http://${MGMT_HOST}"
BASE="https://${MGMT_AUTHORITY}"
# PROBE_ECHO_BASE=1 只打印解析后的管理入口并退出（地址解析的回归检查用）。
if [ "${PROBE_ECHO_BASE:-0}" = "1" ]; then
    printf '%s\n' "$BASE"
    exit 0
fi
FAILED=0

pass() { printf 'PASS  %s\n' "$*"; }
fail() { printf 'FAIL  %s\n' "$*"; FAILED=1; }
code() { curl -sk --max-time 5 -o /dev/null -w '%{http_code}' "$@"; }

check_code() { # 期望码 描述 实际码
    if [ "$3" = "$1" ]; then pass "$2 ($3)"; else fail "$2 (want $1, got $3)"; fi
}

# ── I1：管理面没有 TCP 监听 ──
if docker exec hexchora-control-plane test -S /run/hexchora/cp.sock; then
    pass "control-plane unix socket exists"
else
    fail "control-plane unix socket missing"
fi
check_code 000 "host ${MGMT_HOST}:4839 unreachable" "$(code "${MGMT_HTTP}:4839/healthz")"
DNSMASQ_RUNNING=$(docker inspect --format '{{.State.Running}}' hexchora-dnsmasq 2>/dev/null || true)
if [ "$DNSMASQ_RUNNING" != "true" ]; then
    fail "dnsmasq container is not running; cannot verify ${MGMT_HOST}:4839 unreachable"
elif ! docker exec hexchora-dnsmasq sh -c 'command -v wget >/dev/null 2>&1'; then
    fail "dnsmasq container has no wget; cannot verify ${MGMT_HOST}:4839 unreachable"
else
    DNSMASQ_WGET_ERR=$(docker exec hexchora-dnsmasq wget -q -T 2 -O- "${MGMT_HTTP}:4839/healthz" 2>&1 >/dev/null)
    DNSMASQ_WGET_RC=$?
    case "$DNSMASQ_WGET_RC" in
        0)
            fail "dnsmasq container can still reach ${MGMT_HOST}:4839"
            ;;
        125|126|127)
            fail "cannot verify ${MGMT_HOST}:4839 unreachable (docker exec failed with exit ${DNSMASQ_WGET_RC})"
            ;;
        *)
            case "$DNSMASQ_WGET_ERR" in
                *"Connection refused"*|*"can't connect to remote host"*|*"Network is unreachable"*|*"No route to host"*|*"Connection timed out"*)
                    pass "dnsmasq container cannot reach ${MGMT_HOST}:4839 (wget exit ${DNSMASQ_WGET_RC})"
                    ;;
                *)
                    fail "cannot verify ${MGMT_HOST}:4839 unreachable (wget exit ${DNSMASQ_WGET_RC}: ${DNSMASQ_WGET_ERR})"
                    ;;
            esac
            ;;
    esac
fi

# ── I11：PEP 不持有 CA 私钥 ──
if docker exec hexchora-webui test -e /etc/nginx/pki/ca.key; then
    fail "ca.key is present in the nginx container"
else
    pass "ca.key is not present in the nginx container"
fi

# ── 唯一入口与身份断言 ──
check_code 200 "443 /healthz" "$(code "$BASE/healthz")"
check_code 200 "WebUI index" "$(code "$BASE/")"
check_code 401 "forged X-Client-Cert-DN rejected" \
    "$(code -H 'X-Client-Cert-DN: CN=admin,O=admin' "$BASE/api/cp/devices")"
check_code 200 "admin certificate accesses the management plane" \
    "$(code --cert "$CERT" --key "$KEY" "$BASE/api/cp/devices")"
check_code 401 "/config rejects forged identity headers" \
    "$(code -H 'X-Client-Cert-DN: CN=admin,O=admin' "$BASE/api/cp/config")"
CONFIG_JSON=$(curl -sk --max-time 5 --cert "$CERT" --key "$KEY" "$BASE/api/cp/config")
if grep -q '"configHash"' <<< "$CONFIG_JSON"; then
    pass "GET /config returns the effective declaration and configHash"
else
    fail "GET /config did not return configHash"
fi
WINDOW_JSON=$(curl -sk --max-time 5 --cert "$CERT" --key "$KEY" \
    "$BASE/api/cp/settings/enrollment-window")
if grep -q '"limits"' <<< "$WINDOW_JSON"; then
    pass "registration window returns limit declarations"
else
    fail "registration window did not return limits"
fi
check_code 404 "/devices/import is not exposed on 443" "$(code -X POST -d '{}' "$BASE/devices/import")"
check_code 404 "OpenAPI disabled by default" "$(code "$BASE/api/cp/openapi.json")"
check_code 401 "renew requires a client certificate" "$(code -X POST "$BASE/api/cp/enroll/renew")"

# ── 主体类隔离（P2）：issuer → class，跨类请求默认拒绝 ──
# 组件私钥在宿主机上是 root 0600；从容器内拷贝到临时目录（docker cp 归当前用户），
# 不要求执行探针的人有 root。
COMP_TMP=$(mktemp -d)
trap 'rm -rf "$COMP_TMP"' EXIT
COMP_CERT="" COMP_KEY=""
# 任意一个在控制面容器内真实存在的 agent 组件证书即可（宿主遗留目录可能不存在）
for dir in "$ADMIN_STATE"/pki/components/agent-*; do
    [ -d "$dir" ] || continue
    name=$(basename "$dir")
    docker cp "hexchora-control-plane:/app/state/pki/components/$name/client.crt" \
        "$COMP_TMP/client.crt" >/dev/null 2>&1
    docker cp "hexchora-control-plane:/app/state/pki/components/$name/client.key" \
        "$COMP_TMP/client.key" >/dev/null 2>&1
    if [ -s "$COMP_TMP/client.crt" ] && [ -s "$COMP_TMP/client.key" ]; then
        COMP_CERT="$COMP_TMP/client.crt"
        COMP_KEY="$COMP_TMP/client.key"
        break
    fi
done
if [ -n "$COMP_CERT" ]; then
    check_code 403 "node certificate rejected by the management plane (class=component)" \
        "$(code --cert "$COMP_CERT" --key "$COMP_KEY" "$BASE/api/cp/devices")"
else
    printf 'SKIP  class=component assertion (no usable component certificate)\n'
fi
check_code 403 "human certificate cannot renew (class=human)" \
    "$(code -X POST --cert "$CERT" --key "$KEY" -H 'Content-Type: application/json' -d '{}' \
        "$BASE/api/cp/enroll/renew")"

# ── 信任锚：nginx 只拿到 users+nodes 公钥包，无任何私钥 ──
if docker exec hexchora-webui test -s /etc/nginx/pki/ca-bundle.pem; then
    BUNDLE=$(docker exec hexchora-webui sh -c \
        'grep -c "BEGIN CERTIFICATE" /etc/nginx/pki/ca-bundle.pem' 2>/dev/null)
    if [ "$BUNDLE" = 2 ]; then
        pass "nginx trust bundle contains both users and nodes roots"
    else
        fail "nginx trust bundle certificate count mismatch (want 2, got ${BUNDLE:-?})"
    fi
else
    fail "nginx container is missing /etc/nginx/pki/ca-bundle.pem"
fi
NGINX_KEYS=$(docker exec hexchora-webui sh -c \
    'for f in /etc/nginx/pki/*.key; do [ -e "$f" ] && printf "%s\n" "$f"; done; exit 0')
NGINX_KEYS_RC=$?
if [ "$NGINX_KEYS_RC" -ne 0 ]; then
    fail "could not inspect PKI files in the nginx container (rc=$NGINX_KEYS_RC)"
elif [ -n "$NGINX_KEYS" ]; then
    fail "a PKI private key is present in the nginx container"
else
    pass "no PKI private key in the nginx container"
fi

# ── P3：CRL 与审计（I9/I10）──
if docker exec hexchora-webui test -s /etc/nginx/pki/clients.crl; then
    CRL_COUNT=$(docker exec hexchora-webui sh -c \
        'grep -c "BEGIN X509 CRL" /etc/nginx/pki/clients.crl' 2>/dev/null)
    if [ "$CRL_COUNT" = 2 ]; then
        pass "nginx client CRL contains both users and nodes lists"
    else
        fail "client CRL count mismatch (want 2, got ${CRL_COUNT:-?})"
    fi
else
    fail "nginx container is missing /etc/nginx/pki/clients.crl"
fi
if docker exec hexchora-control-plane test -s /app/state/hexchora.db; then
    if docker exec hexchora-control-plane python -c 'import sqlite3,sys; c=sqlite3.connect("/app/state/audit.db"); sys.exit(0 if c.execute("select 1 from auth_audit where length(request_id) > 0 limit 1").fetchone() else 1)'; then
        pass "audit events contain request_id"
    else
        fail "audit events are missing request_id"
    fi
else
    fail "the control plane did not write /app/state/hexchora.db"
fi

# ── F-11：组件面 CRL 分发（nodes/control 双表，fail-closed 的原料在盘上）──
for crl in users.crl clients.crl nodes.crl control.crl; do
    if docker exec hexchora-control-plane test -s "/app/state/pki/nginx/$crl"; then
        pass "the control plane generated $crl"
    else
        fail "the control plane is missing /app/state/pki/nginx/$crl"
    fi
done
check_code 401 "component CRL endpoint requires a client certificate" "$(code "$BASE/api/cp/enroll/crl")"
check_code 403 "human certificate cannot fetch the component CRL (class=human)" \
    "$(code --cert "$CERT" --key "$KEY" "$BASE/api/cp/enroll/crl")"
if [ -n "$COMP_CERT" ]; then
    CRL_JSON=$(curl -sk --max-time 5 --cert "$COMP_CERT" --key "$COMP_KEY" "$BASE/api/cp/enroll/crl")
    if printf '%s' "$CRL_JSON" | python3 -c '
import json, sys
data = json.load(sys.stdin)
for key in ("nodes_crl", "control_crl"):
    assert "BEGIN X509 CRL" in data[key], key
assert data["next_update"], "no next_update"
' 2>/dev/null; then
        pass "component certificate can fetch the nodes and control CRLs"
    else
        fail "component CRL response has an unexpected shape or is missing PEM"
    fi
else
    printf 'SKIP  component CRL response assertion (no usable component certificate)\n'
fi
check_code 200 "public nodes.crl is anonymously available" "$(code "$BASE/crl/nodes.crl")"
if ! CRL_PEM=$(curl -sk --max-time 5 "$BASE/crl/nodes.crl"); then
    fail "public nodes.crl could not be fetched"
elif [[ "$CRL_PEM" != *"-----BEGIN X509 CRL-----"* ]]; then
    fail "public nodes.crl is not a PEM CRL"
else
    pass "public nodes.crl returns PEM"
fi
check_code 405 "public nodes.crl rejects POST" "$(code -X POST "$BASE/crl/nodes.crl")"
check_code 401 "the control CA ledger requires authentication" "$(code "$BASE/api/cp/pki/control")"
check_code 200 "admin can read the control CA ledger" \
    "$(code --cert "$CERT" --key "$KEY" "$BASE/api/cp/pki/control")"
check_code 404 "revoking a missing control certificate returns 404 (admin)" \
    "$(code -X DELETE --cert "$CERT" --key "$KEY" "$BASE/api/cp/pki/control/probe-none")"

# ── P3：会话登记与逐个吊销（I8）──
SESSION_JAR=$(mktemp)
SESSION_HDR=$(mktemp)
trap 'rm -rf "$COMP_TMP" "$SESSION_JAR" "$SESSION_HDR"' EXIT
LOGIN_CODE=$(curl -sk --max-time 5 --cert "$CERT" --key "$KEY" -D "$SESSION_HDR" \
    -c "$SESSION_JAR" -o /dev/null -w '%{http_code}' -X POST "$BASE/api/cp/session")
check_code 200 "management certificate exchanges a session" "$LOGIN_CODE"
check_code 200 "session cookie accesses the management plane" \
    "$(code -b "$SESSION_JAR" "$BASE/api/cp/whoami")"
SESS_ID=$(curl -sk --max-time 5 --cert "$CERT" --key "$KEY" "$BASE/api/cp/sessions" | \
    python3 -c 'import json,sys; d=json.load(sys.stdin); print(d[-1]["session_id"] if d else "")')
if [ -n "$SESS_ID" ]; then
    check_code 200 "admin revokes a single session" \
        "$(code -X DELETE --cert "$CERT" --key "$KEY" "$BASE/api/cp/sessions/$SESS_ID")"
    check_code 401 "the same cookie is invalidated immediately after revocation" \
        "$(code -b "$SESSION_JAR" "$BASE/api/cp/whoami")"
else
    fail "session ledger is empty (cannot verify per-session revocation)"
fi

# ── P3：自动化 token scope（I8）──
SCOPE_JSON=$(curl -sk --max-time 5 --cert "$CERT" --key "$KEY" -H 'Content-Type: application/json' \
    -d '{"usage":"admin","scopes":["readonly"],"ttl_hours":1}' "$BASE/api/cp/pki/tokens")
TOKEN=$(printf '%s' "$SCOPE_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
TOKEN_ID=$(printf '%s' "$TOKEN" | cut -d. -f1)
if [ -n "$TOKEN" ]; then
    check_code 200 "readonly token can read" \
        "$(code -H "Authorization: Bearer $TOKEN" "$BASE/api/cp/agents")"
    check_code 403 "readonly token cannot write" \
        "$(code -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
            -d '{"mac":"00:11:22:33:44:ff"}' "$BASE/api/cp/devices")"
    check_code 200 "readonly token can read the component certificate ledger" \
        "$(code -H "Authorization: Bearer $TOKEN" "$BASE/api/cp/pki/components")"
    check_code 403 "readonly token cannot revoke component certificates" \
        "$(code -X DELETE -H "Authorization: Bearer $TOKEN" \
            "$BASE/api/cp/pki/components/probe-none")"
    check_code 403 "readonly token cannot purge revoked devices" \
        "$(code -X DELETE -H "Authorization: Bearer $TOKEN" "$BASE/api/cp/devices/revoked")"
    check_code 200 "revoke the readonly token" \
        "$(code -X DELETE --cert "$CERT" --key "$KEY" "$BASE/api/cp/pki/tokens/$TOKEN_ID")"
    AUDIT_DUMP=$(docker exec hexchora-control-plane python -c 'import sqlite3; c=sqlite3.connect("/app/state/audit.db"); [print("|".join(str(v) for v in r)) for r in c.execute("select * from auth_audit")]')
    AUDIT_RC=$?
    if [ "$AUDIT_RC" -ne 0 ]; then
        fail "could not read the audit records (rc=$AUDIT_RC)"
    elif grep -qF -- "$TOKEN" <<< "$AUDIT_DUMP"; then
        fail "the audit records contain a plaintext token"
    else
        pass "the audit records do not contain a plaintext token"
    fi
else
    fail "failed to issue the readonly token"
fi

# ── enroll scope：只允许签发 bootstrap token（读接口与换会话同样拒绝）──
ENROLL_JSON=$(curl -sk --max-time 5 --cert "$CERT" --key "$KEY" -H 'Content-Type: application/json' \
    -d '{"usage":"admin","scopes":["enroll"],"ttl_hours":1}' "$BASE/api/cp/pki/tokens")
ENROLL_TOKEN=$(printf '%s' "$ENROLL_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
ENROLL_ID=$(printf '%s' "$ENROLL_TOKEN" | cut -d. -f1)
if [ -n "$ENROLL_TOKEN" ]; then
    check_code 403 "enroll token cannot read the device ledger" \
        "$(code -H "Authorization: Bearer $ENROLL_TOKEN" "$BASE/api/cp/devices")"
    check_code 403 "enroll token cannot read the credential ledger" \
        "$(code -H "Authorization: Bearer $ENROLL_TOKEN" "$BASE/api/cp/pki/tokens")"
    check_code 403 "enroll token cannot exchange a session" \
        "$(code -X POST -H "Authorization: Bearer $ENROLL_TOKEN" "$BASE/api/cp/session")"
    check_code 403 "enroll token cannot bind an explicit agent_id" \
        "$(code -X POST -H "Authorization: Bearer $ENROLL_TOKEN" \
            -H 'Content-Type: application/json' -d '{"usage":"bootstrap","agent_id":"abcdef123456"}' \
            "$BASE/api/cp/pki/tokens")"
    BOOT_JSON=$(curl -sk --max-time 5 -H "Authorization: Bearer $ENROLL_TOKEN" \
        -H 'Content-Type: application/json' -d '{"usage":"bootstrap"}' \
        "$BASE/api/cp/pki/tokens")
    BOOT_ID=$(printf '%s' "$BOOT_JSON" | python3 -c \
        'import json,sys; d=json.load(sys.stdin); print(d.get("token","").split(".")[0])' 2>/dev/null)
    if [ -n "$BOOT_ID" ]; then
        pass "enroll token can issue bootstrap tokens"
        check_code 200 "revoke the probe bootstrap token" \
            "$(code -X DELETE --cert "$CERT" --key "$KEY" "$BASE/api/cp/pki/tokens/$BOOT_ID")"
    else
        fail "enroll token could not issue a bootstrap token"
    fi
    check_code 200 "revoke the enroll token" \
        "$(code -X DELETE --cert "$CERT" --key "$KEY" "$BASE/api/cp/pki/tokens/$ENROLL_ID")"
else
    fail "failed to issue the enroll token"
fi

# ── nvmet 部署最小权限：Agent 不需要 docker.sock ──
if docker inspect storager-agent >/dev/null 2>&1; then
    MOUNTS=$(docker inspect storager-agent --format '{{range .Mounts}}{{.Destination}} {{end}}')
    MOUNTS_RC=$?
    if [ "$MOUNTS_RC" -ne 0 ]; then
        fail "could not inspect storager-agent mounts (rc=$MOUNTS_RC)"
    elif grep -q '/var/run/docker.sock' <<< "$MOUNTS"; then
        fail "storager-agent still mounts docker.sock"
    else
        pass "storager-agent does not mount docker.sock"
    fi
fi

# ── nvmet-host 管理面收口：共享卷 UDS，无 TCP 监听 ──
if ! command -v ss >/dev/null 2>&1; then
    fail "ss is required to verify the host does not listen on TCP 4841"
else
    LISTENERS=$(ss -H -lnt)
    LISTENERS_RC=$?
    if [ "$LISTENERS_RC" -ne 0 ]; then
        fail "could not list host TCP listeners (rc=$LISTENERS_RC)"
    elif grep -q ':4841 ' <<< "$LISTENERS"; then
        fail "the host still listens on TCP 4841"
    else
        pass "the host does not listen on TCP 4841"
    fi
fi
if docker exec hexchora-nvmet-host test -S /run/hexchora/nvmet/nvmet-host.sock; then
    pass "the nvmet-host UDS exists"
else
    fail "the nvmet-host container is missing /run/hexchora/nvmet/nvmet-host.sock"
fi
if docker exec storager-agent test -S /run/hexchora/nvmet/nvmet-host.sock; then
    pass "the agent sees the same UDS"
else
    fail "the agent container cannot see the nvmet-host UDS"
fi
UDS_MODE=$(docker exec hexchora-nvmet-host stat -c '%a' /run/hexchora/nvmet 2>/dev/null)
if [ "$UDS_MODE" = "700" ]; then
    pass "the UDS directory is root-only (0700)"
else
    fail "unexpected UDS directory mode (want 700, got ${UDS_MODE:-?})"
fi

# ── 引导链状态与静态文件 ──
check_code 401 "boot chain status requires authentication" "$(code "$BASE/api/cp/boot-assets")"
BOOT_ASSETS=$(curl -sk --max-time 5 --cert "$CERT" --key "$KEY" "$BASE/api/cp/boot-assets")
if printf '%s' "$BOOT_ASSETS" | python3 -c '
import json, sys
data = json.load(sys.stdin)
assert data["firmware"], "no firmware"
assert data["stage2"], "no boot chain"
assert data["menu"]["status"] in ("ok", "unavailable")
' 2>/dev/null; then
    pass "boot chain status is readable (firmware + script chain + menu)"
else
    fail "boot chain status is unreadable or has an unexpected shape"
fi
check_code 200 "the iPXE menu is downloadable" "$(code "$BASE/tftp/boot.ipxe.cfg")"

# ── 静态根不跟随符号链接：tftp/ 里的链接不得读到容器内其它路径 ──
TFTP_LINK="$ROOT/tftp/.probe-symlink"
ln -sf /etc/nginx/certs/server.key "$TFTP_LINK" 2>/dev/null
if [ -L "$TFTP_LINK" ]; then
    check_code 403 "/tftp/ does not follow symlinks" "$(code "$BASE/tftp/.probe-symlink")"
else
    printf 'SKIP  symlink guard assertion (tftp/ is not writable)\n'
fi
rm -f "$TFTP_LINK"

# ── 管理面响应不可缓存 ──
if ! CACHE_HEADERS=$(curl -sk --max-time 5 --cert "$CERT" --key "$KEY" -D - -o /dev/null \
    "$BASE/api/cp/devices"); then
    fail "could not fetch management response headers"
elif grep -qi '^cache-control: no-store' <<< "$CACHE_HEADERS"; then
    pass "management responses carry Cache-Control: no-store"
else
    fail "management responses are missing Cache-Control: no-store"
fi
if ! BOOT_VARS=$(curl -sk --max-time 5 "$BASE/boot-vars?hostname=worker-01&format=json"); then
    fail "could not fetch an unsigned /boot-vars response"
elif grep -q 'nvmeof_secret\|nvmeof_tls_psk' <<< "$BOOT_VARS"; then
    fail "an unsigned /boot-vars response contains data-plane credentials"
else
    pass "an unsigned /boot-vars response has no data-plane credentials"
fi

# ── P4 收尾：组件证书 / 设备清除 / 密钥轮换端点（无凭据与越权路径）──
check_code 401 "the component certificate ledger requires authentication" "$(code "$BASE/api/cp/pki/components")"
check_code 404 "revoking a missing component certificate returns 404 (admin)" \
    "$(code -X DELETE --cert "$CERT" --key "$KEY" "$BASE/api/cp/pki/components/probe-none")"
check_code 400 "revoking a component certificate with an invalid serial returns 400" \
    "$(code -X DELETE --cert "$CERT" --key "$KEY" \
        "$BASE/api/cp/pki/components/probe-none?serial=not-hex")"
check_code 401 "purging devices requires authentication" "$(code -X DELETE "$BASE/api/cp/devices/revoked")"
PURGE_EMPTY=$(curl -sk --max-time 5 -X DELETE --cert "$CERT" --key "$KEY" \
    "$BASE/api/cp/devices/revoked?dry_run=true&mac=00:11:22:33:44:ff" | \
    python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("count"))' 2>/dev/null)
if [ "$PURGE_EMPTY" = "0" ]; then
    pass "device purge dry_run leaves the ledger unchanged (count=0)"
else
    fail "device purge dry_run behaved unexpectedly (count=${PURGE_EMPTY:-?})"
fi

echo
if [ "$FAILED" -ne 0 ]; then
    echo "Result: failures found"
    exit 1
fi
echo "Result: all checks passed"
