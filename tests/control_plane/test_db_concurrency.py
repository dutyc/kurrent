"""并发写：多线程写会话与审计记录不丢失、id 唯一、无死锁。"""

import threading

from control_plane.app.core.config import settings
from control_plane.app.storage import db, operations, sessions
import pytest
from pathlib import Path



@pytest.fixture(autouse=True)
def fresh_db():
    for path in (settings.db_file, Path(f"{settings.db_file}-wal"), Path(f"{settings.db_file}-shm")):
        path.unlink(missing_ok=True)
    db.initialize()

THREADS = 8
PER_THREAD = 50


def test_parallel_operations_and_sessions():
    db.initialize()
    errors: list[BaseException] = []

    def writer(index: int) -> None:
        try:
            for i in range(PER_THREAD):
                operations.record("concurrent.op", "ok", mac="00:11:22:33:44:55", n=i)
                sessions.create(f"token:t{index}-{i}", ["admin"], ttl_seconds=3600)
        except BaseException as exc:  # noqa: BLE001 - 线程内异常回传给主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads)
    assert not errors

    rows = operations.read(limit=THREADS * PER_THREAD + 100, op="concurrent.op")["entries"]
    ids = [row["id"] for row in rows if row["op"] == "concurrent.op"]
    assert len(ids) == THREADS * PER_THREAD
    assert len(set(ids)) == len(ids) and ids == sorted(ids)
    assert len(sessions.list_sessions()) == THREADS * PER_THREAD
