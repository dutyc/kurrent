"""管理用户目录：CN → 组（storage.users）。

证书只证明「CN 是谁」；组由台账决定，改权限不需要重签证书，
删条目立即失去管理面授权（会话在每次请求时重新查表）。
未知 CN 返回 None，由调用方按未授权处理（默认拒绝）。
"""

import logging

from ..storage import users as _store

log = logging.getLogger("control-plane")


def ensure_admin(admin_cn: str) -> None:
    """首次启动创建管理员条目；已存在则原样保留。"""
    _store.ensure(admin_cn, ["admin"])
    log.info("users: ensured admin entry (%s)", admin_cn)


def user_groups(cn: str) -> list[str] | None:
    """返回 CN 的组列表；用户不存在返回 None。"""
    if not cn:
        return None
    return _store.find_groups(cn)
