"""审计日志端点（Bearer 鉴权）：游标分页读取 + 按设备 MAC 过滤。"""

from typing import Literal

from fastapi import Depends, Query

from ..auth.auth import authenticate, authorize_request
from ..storage import operations
from ..core.utils import canonical_mac

from ..auth.principal import PrincipalRouter

router = PrincipalRouter(
    dependencies=[Depends(authenticate), Depends(authorize_request)],
    principal={"human", "automation"},
)


@router.get("/operations")
def get_operations(since: int = 0, limit: int = Query(1000, ge=0), mac: str | None = None,
                   op: str | None = None, order: Literal["asc", "desc"] = "asc",
                   operation_id: str | None = None, agent_id: str | None = None,
                   resource_kind: str | None = None, resource_id: str | None = None,
                   actor: str | None = None, status: str | None = None,
                   before: int | None = Query(None, ge=0), q: str | None = None,
                   category: Literal["worker", "agent", "other"] | None = None):
    """审计日志（游标分页）；mac/op/q 可选：规范化/精确匹配/文本过滤后仅返回对应记录，
    过滤在计数 limit 之前完成。order=desc 取最新一页（新到旧），before 用于向更早记录分页。"""
    if mac is not None:
        mac = canonical_mac(mac)
    return operations.read(
        since=since, limit=limit, desc=order == "desc", mac=mac, op=op,
        operation_id=operation_id, agent_id=agent_id,
        resource_kind=resource_kind, resource_id=resource_id,
        actor=actor, status=status, before=before, q=q, category=category)
