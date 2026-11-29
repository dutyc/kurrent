"""服务端会话登记：键 = sha256(jti)；epoch 用于全部踢下线。"""

import datetime as _dt
import hashlib
import secrets
import threading

from .models import Session
from .tx import tx

# last_seen 节流：每个会话最多每分钟回写一次（滑动续期独立处理）
_TOUCH_INTERVAL_SECONDS = 60
_TOUCH_LOCK = threading.Lock()
_last_touch: dict[str, float] = {}


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _iso(moment: _dt.datetime) -> str:
    return moment.isoformat()


def _key(jti: str) -> str:
    return hashlib.sha256(jti.encode()).hexdigest()


def _row(row) -> Session:
    import json

    return {
        "user": row["user"],
        "groups": json.loads(row["groups"]),
        "scopes": json.loads(row["scopes"]),
        "created_at": row["created_at"],
        "last_seen": row["last_seen"],
        "expires_at": row["expires_at"],
        "cert_fp": row["cert_fp"],
    }


def _prune(c, now_iso: str) -> None:
    c.execute("DELETE FROM sessions WHERE expires_at <= ?", (now_iso,))


def _epoch(c) -> int:
    row = c.execute("SELECT epoch FROM session_epoch WHERE id=1").fetchone()
    return int(row["epoch"]) if row is not None else 0


def epoch() -> int:
    with tx() as c:
        return _epoch(c)


def create(user: str, groups: list[str], *, ttl_seconds: int, cert_fp: str = "",
           scopes: list[str] | None = None, conn=None) -> tuple[str, int, int]:
    import json

    now = _now()
    exp = int(now.timestamp()) + ttl_seconds
    jti = secrets.token_hex(16)
    key = _key(jti)
    with tx(conn) as c:
        _prune(c, _iso(now))
        c.execute(
            "INSERT INTO sessions(key, user, groups, scopes, created_at, last_seen, expires_at, cert_fp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                user,
                json.dumps(list(groups)),
                json.dumps(list(scopes or [])),
                _iso(now),
                _iso(now),
                _iso(_dt.datetime.fromtimestamp(exp, _dt.timezone.utc)),
                cert_fp,
            ),
        )
        return jti, exp, _epoch(c)


def resolve(jti: str, conn=None) -> tuple[str, dict] | None:
    if not jti:
        return None
    key = _key(jti)
    with tx(conn) as c:
        row = c.execute("SELECT * FROM sessions WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        if row["expires_at"] <= _iso(_now()):
            c.execute("DELETE FROM sessions WHERE key=?", (key,))
            return None
        return key, _row(row)


def touch(key: str) -> None:
    now = _now()
    with _TOUCH_LOCK:
        last = _last_touch.get(key, 0.0)
        if now.timestamp() - last < _TOUCH_INTERVAL_SECONDS:
            return
        _last_touch[key] = now.timestamp()
    with tx() as c:
        c.execute("UPDATE sessions SET last_seen=? WHERE key=?", (_iso(now), key))


def renew(key: str, ttl_seconds: int) -> int:
    now = _now()
    exp = int(now.timestamp()) + ttl_seconds
    with tx() as c:
        c.execute(
            "UPDATE sessions SET last_seen=?, expires_at=? WHERE key=?",
            (_iso(now), _iso(_dt.datetime.fromtimestamp(exp, _dt.timezone.utc)), key),
        )
    return exp


def revoke_by_jti(jti: str) -> bool:
    if not jti:
        return False
    with tx() as c:
        cursor = c.execute("DELETE FROM sessions WHERE key=?", (_key(jti),))
        return cursor.rowcount > 0


def revoke(session_id: str) -> bool:
    session_id = (session_id or "").strip()
    if not session_id:
        return False
    with tx() as c:
        cursor = c.execute("DELETE FROM sessions WHERE key=?", (session_id,))
        return cursor.rowcount > 0


def revoke_user(user: str) -> int:
    with tx() as c:
        cursor = c.execute("DELETE FROM sessions WHERE user=?", (user,))
        return cursor.rowcount


def revoke_by_cert_fp(fingerprint: str) -> int:
    fingerprint = (fingerprint or "").strip().lower()
    if not fingerprint:
        return 0
    with tx() as c:
        cursor = c.execute(
            "DELETE FROM sessions WHERE lower(trim(cert_fp))=?", (fingerprint,)
        )
        return cursor.rowcount


def revoke_all() -> int:
    with tx() as c:
        count = c.execute("SELECT count(*) AS n FROM sessions").fetchone()["n"]
        c.execute("DELETE FROM sessions")
        c.execute(
            "INSERT INTO session_epoch(id, epoch) VALUES (1, 1) "
            "ON CONFLICT(id) DO UPDATE SET epoch=epoch+1"
        )
        return int(count)


def list_sessions() -> list[dict]:
    now_iso = _iso(_now())
    with tx() as c:
        _prune(c, now_iso)
        rows = c.execute("SELECT * FROM sessions").fetchall()
    items = []
    for row in rows:
        entry = _row(row)
        items.append({
            "session_id": row["key"],
            "user": str(entry.get("user") or ""),
            "groups": list(entry.get("groups") or []),
            "created_at": str(entry.get("created_at") or ""),
            "last_seen": str(entry.get("last_seen") or ""),
            "expires_at": str(entry.get("expires_at") or ""),
            "cert_fp": str(entry.get("cert_fp") or ""),
        })
    items.sort(key=lambda item: item["created_at"])
    return items
