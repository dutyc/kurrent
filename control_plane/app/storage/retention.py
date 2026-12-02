"""审计表滚动窗口：行数上限与时间上限，auth_audit / operations 共用一套策略。

写入主路径只在无外层事务时计数，每 PRUNE_EVERY 次写入触发一次行数裁剪；
时间裁剪由维护线程每日执行。裁剪失败只记日志（维护线程内额外告警），不影响
审计写入的 fail-closed 语义——裁剪丢弃的是窗口外最旧记录，不是本次证据。
"""

import datetime as _dt
import logging
import os
import threading

from .tx import active_conn, tx

log = logging.getLogger("control-plane")

TABLES = ("auth_audit", "operations")
MAX_ROWS_DEFAULT = 500_000
RETENTION_DAYS_DEFAULT = 365
PRUNE_EVERY = 512
DELETE_CHUNK = 5_000

_pending = 0
_lock = threading.Lock()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("retention: invalid %s=%r, using %d", name, raw, default)
        return default


def max_rows() -> int:
    """行数上限；<=0 关闭该维度（运维显式关闭时不做行数裁剪）。"""
    return _env_int("KURRENT_CP_AUDIT_MAX_ROWS", MAX_ROWS_DEFAULT)


def retention_days() -> int:
    """时间上限（天）；<=0 关闭该维度。"""
    return _env_int("KURRENT_CP_AUDIT_RETENTION_DAYS", RETENTION_DAYS_DEFAULT)


def note_insert() -> None:
    """在写入事务提交后调用：每 PRUNE_EVERY 次触发一次行数裁剪。

    外层事务（显式 conn 或线程内已绑定事务）中不计数：裁剪会并入调用方事务，
    失败将回滚调用方的业务写入，违背「裁剪不影响写入主路径」。
    """
    global _pending
    if active_conn() is not None:
        return
    with _lock:
        _pending += 1
        if _pending < PRUNE_EVERY:
            return
        _pending = 0
    try:
        prune_rows()
    except Exception:
        log.exception("retention: row cap prune failed")


def _trim_rows(table: str) -> int:
    limit = max_rows()
    if limit <= 0:
        return 0
    with tx() as c:
        row = c.execute(f"SELECT MAX(id) FROM {table}").fetchone()
    cutoff = int(row[0] or 0) - limit
    if cutoff <= 0:
        return 0
    removed = 0
    while True:
        # 每块独立事务：长时间裁剪不能把 SQLite 写锁握在手里阻塞审计写入
        with tx() as c:
            cur = c.execute(
                f"DELETE FROM {table} WHERE id IN "
                f"(SELECT id FROM {table} WHERE id <= ? LIMIT {DELETE_CHUNK})",
                (cutoff,),
            )
            count = max(cur.rowcount, 0)
        removed += count
        if count < DELETE_CHUNK:
            return removed


def _trim_age(table: str, cutoff_iso: str) -> int:
    removed = 0
    while True:
        # ts 两表格式不同（UTC/本地时区、微秒位数不固定），用 julianday 归一比较
        with tx() as c:
            cur = c.execute(
                f"DELETE FROM {table} WHERE id IN "
                f"(SELECT id FROM {table} WHERE julianday(ts) < julianday(?) "
                f"LIMIT {DELETE_CHUNK})",
                (cutoff_iso,),
            )
            count = max(cur.rowcount, 0)
        removed += count
        if count < DELETE_CHUNK:
            return removed


def prune_rows() -> dict[str, int]:
    """按行数上限裁剪两张审计表，返回各表删除行数。"""
    removed = {table: 0 for table in TABLES}
    if max_rows() <= 0:
        return removed
    for table in TABLES:
        removed[table] = _trim_rows(table)
    if any(removed.values()):
        log.info("retention: row cap pruned %d record(s) %s",
                 sum(removed.values()), removed)
    return removed


def prune_age(now: _dt.datetime | None = None) -> dict[str, int]:
    """按保留天数裁剪两张审计表，返回各表删除行数。"""
    removed = {table: 0 for table in TABLES}
    days = retention_days()
    if days <= 0:
        return removed
    current = now or _dt.datetime.now(_dt.timezone.utc)
    cutoff = (current - _dt.timedelta(days=days)).isoformat()
    for table in TABLES:
        removed[table] = _trim_age(table, cutoff)
    if any(removed.values()):
        log.info("retention: age window (%d days) pruned %d record(s) %s",
                 days, sum(removed.values()), removed)
    return removed


def prune_all(now: _dt.datetime | None = None) -> dict[str, int]:
    """行数 + 时间两个维度各裁一次，返回各表合计删除行数。"""
    rows = prune_rows()
    aged = prune_age(now)
    return {table: rows[table] + aged[table] for table in TABLES}
