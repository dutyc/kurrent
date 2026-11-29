"""事务助手：conn 为 None 时复用调用线程的当前事务，否则自开短事务。

线程内已存在事务（locked() 或外层 tx()）时，所有仓库调用并入同一事务，
避免同进程不同连接互相等待写锁。
"""

import threading
from contextlib import contextmanager, nullcontext

from . import db

_local = threading.local()


def active_conn():
    return getattr(_local, "conn", None)


@contextmanager
def bind(conn):
    """把连接绑定到当前线程，退出时恢复上一层（支持嵌套）。"""
    prev = getattr(_local, "conn", None)
    _local.conn = conn
    try:
        yield conn
    finally:
        _local.conn = prev


@contextmanager
def tx(conn=None):
    if conn is not None:
        with nullcontext(conn) as c:
            yield c
        return
    current = active_conn()
    if current is not None:
        yield current
        return
    with db.transaction() as c, bind(c):
        yield c
