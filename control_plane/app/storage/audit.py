"""认证审计（取证证据语义，只写不读）。"""

import datetime as _dt
import json

from . import retention
from .tx import tx


def emit(event: str, *, principal_class: str = "", principal: str = "",
         issuer: str = "", serial: str = "", fingerprint_sha256: str = "",
         route: str = "", decision: str = "allow", reason: str = "",
         request_id: str = "", client_ip: str = "", conn=None, **extra) -> dict:
    """追加一条审计事件；写失败抛 sqlite3.Error（调用方转 503，fail-closed）。"""
    doc = {
        "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "event": event,
        "principal_class": principal_class,
        "principal": principal,
        "issuer": issuer,
        "serial": serial,
        "fingerprint_sha256": fingerprint_sha256,
        "route": route,
        "decision": decision,
        "reason": reason,
        "request_id": request_id,
        "client_ip": client_ip,
    }
    for key, value in extra.items():
        if value not in (None, ""):
            doc[key] = value
    payload = {key: value for key, value in doc.items() if key not in _COLUMNS}
    with tx(conn) as c:
        c.execute(
            "INSERT INTO auth_audit(ts, event, principal_class, principal, issuer, serial, "
            "fingerprint_sha256, route, decision, reason, request_id, client_ip, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                doc["ts"], doc["event"], doc["principal_class"], doc["principal"],
                doc["issuer"], doc["serial"], doc["fingerprint_sha256"], doc["route"],
                doc["decision"], doc["reason"], doc["request_id"], doc["client_ip"],
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
            ),
        )
    if conn is None:
        retention.note_insert()
    return doc


_COLUMNS = {
    "ts", "event", "principal_class", "principal", "issuer", "serial",
    "fingerprint_sha256", "route", "decision", "reason", "request_id", "client_ip",
}
