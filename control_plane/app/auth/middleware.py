"""认证审计中间件：每请求一条 allow/deny 事件（写失败 → 503，fail-closed）。

请求身份由 authenticate 写入 request.state.identity；认证失败时用 nginx 注入的证书
证据（issuer/serial/fingerprint/verify）补全审计字段。引导链端点与健康检查不在
管理面审计范围（它们的凭据证据由 boot_vars.credential / enroll 事件单独记录）。
"""

import logging
import uuid

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import audit
from .. import pki
from .principal import principal_class
from ..core import ratelimit
from ..core.utils import client_source

log = logging.getLogger("control-plane")

PUBLIC_PATHS = {"/healthz", "/boot/phase", "/boot/ipxe", "/boot-vars", "/devices/report",
                "/devices/enroll-report", "/devices/challenge"}
COMPONENT_CLASSES = {"component", "control"}


def _audit_fingerprint_sha256(ident, serial: str, fingerprint: str) -> str:
    """审计字段只写证书 SHA-256；nginx 提供的 SHA-1 通过证书登记表换算。"""
    fp = (fingerprint or "").strip().lower()
    if ident is not None and ident.method in {"cert", "session"}:
        serial_for = ident.serial or serial
        sha1 = fp if len(fp) == 40 else ""
    elif ident is None:
        # 组件 mTLS 与认证失败路径没有 Identity，仍按 nginx 注入的证书头换算
        serial_for = serial
        sha1 = fp if len(fp) == 40 else ""
    else:
        serial_for, sha1 = "", ""
    if serial_for or sha1:
        from ..core.config import settings
        mapped = pki.user_cert_fingerprint_sha256(
            settings.pki_dir, serial=serial_for, fingerprint_sha1=sha1)
        if mapped:
            return mapped
    return fp if len(fp) == 64 else ""


def install(app) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def _record_detail(request, exc: HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            error_text = str(detail.get("error") or detail)
        else:
            error_text = str(detail)
        request.state.auth_error = error_text
        code = getattr(exc, "code", "")
        if isinstance(code, str) and code:
            envelope = {"error": error_text, "code": code}
            params = getattr(exc, "params", None)
            if isinstance(params, dict) and params:
                envelope["params"] = params
            detail = envelope
        # 保留原异常头（如 429 的 Retry-After）：审计中间件只补记，不改响应语义
        return JSONResponse(status_code=exc.status_code, content={"detail": detail},
                            headers=getattr(exc, "headers", None))

    @app.middleware("http")
    async def audit_request(request, call_next):
        request_id = uuid.uuid4().hex
        request.state.request_id = request_id
        path = request.url.path
        if path in PUBLIC_PATHS:
            return await call_next(request)

        response = await call_next(request)
        status = response.status_code
        ident = getattr(request.state, "identity", None)
        cls = ident.principal_class if ident else principal_class(request)
        client_ip = client_source(request)
        audit_fields = dict(getattr(request.state, "audit_fields", {}) or {})
        decision = audit_fields.pop(
            "decision", "deny" if status in (401, 403) else "allow")
        reason = (
            audit_fields.pop("reason", "")
            or getattr(request.state, "audit_reason", "")
            or (getattr(request.state, "auth_error", "") if decision == "deny" else "")
        )

        # 被限速拒绝的请求不逐条落库：否则匿名喷洒仍按请求数压审计写锁。
        if getattr(request.state, "skip_audit", False):
            response.headers["X-Request-Id"] = request_id
            return response
        # 匿名失败请求按来源采样：保留前 N 条证据，超出只发一条节流告警。
        # 另有全局限：多 IP 洪泛也不能按来源数线性放大审计写入。
        if ident is None and status >= 400:
            if ratelimit.check("audit_deny_global", "*") is not None:
                if ratelimit.check("audit_deny_global_alarm", "*") is None:
                    audit.alarm("auth_deny_suppressed",
                                detail="unauthenticated failure audit globally capped",
                                route=path)
                response.headers["X-Request-Id"] = request_id
                return response
            if ratelimit.check("audit_deny", client_ip) is not None:
                if ratelimit.check("audit_deny_alarm", client_ip) is None:
                    audit.alarm("auth_deny_suppressed",
                                detail="unauthenticated failure audit sampled per source",
                                route=path)
                response.headers["X-Request-Id"] = request_id
                return response

        cert_issuer = (request.headers.get("X-Client-Cert-Issuer", "")
                       or request.headers.get("X-Client-Cert-Raw-Issuer", ""))
        cert_serial = request.headers.get("X-Client-Cert-Serial", "")
        cert_fp = request.headers.get("X-Client-Cert-Fingerprint", "")
        if ident is not None and ident.method in {"cert", "session"}:
            principal = ident.name
            issuer = audit.issuer_name(ident.issuer or cert_issuer) or "session"
            serial = ident.serial or cert_serial
            fingerprint = ident.fingerprint or cert_fp
        elif ident is not None:
            principal = ident.name
            issuer = ident.issuer or ident.method
            serial, fingerprint = ident.serial, ident.fingerprint
        else:
            principal = pki.parse_dn_cn(request.headers.get("X-Client-Cert-DN", ""))
            issuer = audit.issuer_name(cert_issuer)
            serial, fingerprint = cert_serial, cert_fp

        event = (
            audit_fields.pop("event", "")
            or getattr(request.state, "audit_event", "")
            or ("credential" if path.startswith("/enroll") else (
                "authz" if status == 403 else "authn"))
        )
        fingerprint_sha256 = _audit_fingerprint_sha256(ident, serial, fingerprint)
        emit_fields = dict(
            principal_class=cls, principal=principal, issuer=issuer,
            serial=serial, fingerprint_sha256=fingerprint_sha256,
            route=f"{request.method} {path}", decision=decision, reason=reason,
            request_id=request_id, client_ip=client_ip,
        )
        emit_fields.update(audit_fields)
        try:
            await run_in_threadpool(audit.emit, event, **emit_fields)
        except Exception:
            log.exception("audit write failed; rejecting %s %s", request.method, path)
            audit.alarm("audit_write_failure", detail=f"{request.method} {path}",
                        route=path)
            return JSONResponse(status_code=503, content={"detail": "audit unavailable"},
                                headers={"X-Request-Id": request_id})

        response.headers["X-Request-Id"] = request_id
        if decision == "deny":
            if cls in COMPONENT_CLASSES and not path.startswith("/enroll"):
                audit.alarm("component_on_management_route",
                            detail=f"class={cls} status={status}", route=path,
                            principal=principal)
            audit.note_auth_failure(
                client_ip, route=f"{request.method} {path}", reason=reason,
                verify=request.headers.get("X-Client-Cert-Verify", ""),
                issuer=issuer, serial=serial, fingerprint=fingerprint,
            )
        return response
