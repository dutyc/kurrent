"""运营审计写入：落库失败仅记日志，不阻断业务请求。"""

import logging

from ..storage.operations import record as _record

log = logging.getLogger("control-plane")


def record(op: str, status: str, conn=None, **extra) -> dict | None:
    try:
        return _record(op, status, conn=conn, **extra)
    except Exception:
        log.exception("failed to write operation log")
        return None
