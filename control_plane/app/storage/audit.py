"""认证审计（取证证据语义，只写不读）。

独立 SQLite（state/audit.db）+ 专用单写线程：请求路径只入队并等待本批 COMMIT，
不在事件循环或业务台账写锁上做逐行 SQLite IO。写失败或队列满抛异常，调用方
维持 fail-closed（503）。
"""

import datetime as _dt
import json
import logging
import queue
import sqlite3
import threading
import time
from concurrent.futures import Future
from pathlib import Path

from ..core.config import settings
from . import db as state_db
from . import retention

log = logging.getLogger("control-plane")

_COLUMNS = {
    "ts", "event", "principal_class", "principal", "issuer", "serial",
    "fingerprint_sha256", "route", "decision", "reason", "request_id", "client_ip",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, event TEXT NOT NULL,
  principal_class TEXT NOT NULL DEFAULT '', principal TEXT NOT NULL DEFAULT '',
  issuer TEXT NOT NULL DEFAULT '', serial TEXT NOT NULL DEFAULT '',
  fingerprint_sha256 TEXT NOT NULL DEFAULT '', route TEXT NOT NULL DEFAULT '',
  decision TEXT NOT NULL DEFAULT 'allow', reason TEXT NOT NULL DEFAULT '',
  request_id TEXT NOT NULL DEFAULT '', client_ip TEXT NOT NULL DEFAULT '',
  payload TEXT NOT NULL DEFAULT '{}');
"""

_INSERT = (
    "INSERT INTO auth_audit(ts, event, principal_class, principal, issuer, serial, "
    "fingerprint_sha256, route, decision, reason, request_id, client_ip, payload) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_QUEUE_MAX = 4096
_BATCH_MAX = 256
_BATCH_WAIT_SECONDS = 0.005
_ENQUEUE_TIMEOUT_SECONDS = 1.0
_RESULT_TIMEOUT_SECONDS = 10.0


def audit_db_path() -> Path:
    return Path(settings.audit_db_file)


def initialize() -> None:
    """建表（幂等）；审计库文件 0600。"""
    path = audit_db_path()
    conn = state_db.connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in (s.strip() for s in _SCHEMA.split(";")):
                if statement:
                    conn.execute(statement)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    path.chmod(0o600)


class _Pending:
    __slots__ = ("doc", "params", "future")

    def __init__(self, doc: dict, params: tuple):
        self.doc = doc
        self.params = params
        self.future: Future = Future()


class _AuditWriter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queue: queue.Queue | None = None
        self._thread: threading.Thread | None = None

    def _ensure_started(self) -> queue.Queue:
        with self._lock:
            if self._queue is None or self._thread is None or not self._thread.is_alive():
                self._queue = queue.Queue(maxsize=_QUEUE_MAX)
                self._thread = threading.Thread(
                    target=self._loop, args=(self._queue,), name="audit-writer", daemon=True)
                self._thread.start()
            return self._queue

    def submit(self, pending: _Pending) -> None:
        box = self._ensure_started()
        try:
            box.put(pending, timeout=_ENQUEUE_TIMEOUT_SECONDS)
        except queue.Full as exc:
            raise sqlite3.OperationalError("audit queue full") from exc
        try:
            pending.future.result(timeout=_RESULT_TIMEOUT_SECONDS)
        except TimeoutError as exc:
            raise sqlite3.OperationalError("audit writer timeout") from exc

    def _loop(self, box: queue.Queue) -> None:
        while True:
            item = box.get()
            if item is None:
                box.task_done()
                return
            batch = [item]
            stopping = False
            deadline = time.monotonic() + _BATCH_WAIT_SECONDS
            while len(batch) < _BATCH_MAX:
                timeout = deadline - time.monotonic()
                try:
                    if timeout > 0:
                        nxt = box.get(timeout=timeout)
                    else:
                        nxt = box.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    box.task_done()
                    stopping = True
                    break
                batch.append(nxt)
            self._write_batch(batch)
            for _ in batch:
                box.task_done()
            if stopping:
                return

    def _write_batch(self, batch: list[_Pending]) -> None:
        path = audit_db_path()
        try:
            if not path.exists():
                initialize()
            conn = state_db.connect(path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany(_INSERT, [item.params for item in batch])
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        except BaseException as exc:
            log.exception("audit write failed (%d event(s))", len(batch))
            for item in batch:
                item.future.set_exception(exc)
            return
        for item in batch:
            item.future.set_result(item.doc)
        retention.note_insert(len(batch))

    def stop(self) -> None:
        with self._lock:
            box, thread = self._queue, self._thread
            self._queue = None
            self._thread = None
        if box is None or thread is None:
            return
        try:
            box.join()
        except Exception:
            pass
        try:
            box.put(None, timeout=_ENQUEUE_TIMEOUT_SECONDS)
        except queue.Full:
            return
        thread.join(timeout=5.0)


_WRITER = _AuditWriter()


def stop() -> None:
    """关闭时等待队列落盘并停止写线程；下次 emit 会惰性重启。"""
    _WRITER.stop()


def reset() -> None:
    """测试隔离：停止写线程（不丢已入队记录）。"""
    _WRITER.stop()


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
    params = (
        doc["ts"], doc["event"], doc["principal_class"], doc["principal"],
        doc["issuer"], doc["serial"], doc["fingerprint_sha256"], doc["route"],
        doc["decision"], doc["reason"], doc["request_id"], doc["client_ip"],
        json.dumps(payload, ensure_ascii=False, sort_keys=True),
    )
    if conn is not None:
        conn.execute(_INSERT, params)
        return doc
    _WRITER.submit(_Pending(doc, params))
    return doc
