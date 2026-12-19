"""控制面状态快照端点（Bearer 鉴权）：聚合组件状态，支持 ETag 条件请求。

只读聚合：复用各领域现有查询函数，不改变台账或外部系统。单个分量失败时
该分量为 null，原因写入 errors，不伪造默认数据；内容未变化时返回 304。
"""

import hashlib
import json
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from ..auth.auth import authenticate, authorize_request
from ..auth.principal import PrincipalRouter
from ..boot import routes_assets
from ..core.utils import now_iso
from ..fleet import routes_agents, routes_devices, routes_workers
from ..storage import operations
from . import routes_settings

router = PrincipalRouter(
    dependencies=[Depends(authenticate), Depends(authorize_request)],
    principal={"human", "automation"},
)


def _error_detail(exc: Exception) -> str:
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            return str(detail.get("error") or detail)
        return str(detail)
    return str(exc) or exc.__class__.__name__


def _collect(loader) -> tuple[Any, str | None]:
    try:
        return loader(), None
    except Exception as exc:
        return None, _error_detail(exc)


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    for candidate in header.split(","):
        candidate = candidate.strip()
        if candidate in ("*", etag, f"W/{etag}"):
            return True
    return False


def _revision_content(content: dict[str, Any]) -> dict[str, Any]:
    """Revision projection: keep the countdown in the body, but not in the ETag.

    remaining_seconds changes every second while an enrollment window is open;
    including it would turn every conditional poll into a full 200 response.
    """
    stable = dict(content)
    window = content.get("enrollment_window")
    if isinstance(window, dict):
        stable["enrollment_window"] = {
            key: value for key, value in window.items() if key != "remaining_seconds"
        }
    return stable


@router.get("/status")
def get_status(request: Request):
    """控制面状态快照：workers/devices/agents（含实时探测）/boot-assets/
    注册窗口/最近 10 条操作。响应带 ETag；If-None-Match 命中时返回 304。"""
    workers, workers_error = _collect(routes_workers.list_workers)
    devices, devices_error = _collect(lambda: routes_devices.list_devices("all"))
    agents, agents_error = _collect(lambda: routes_agents.list_agents(True))
    boot_assets, boot_assets_error = _collect(routes_assets.get_boot_assets)
    window, window_error = _collect(routes_settings.get_enrollment_window)
    recent, recent_error = _collect(
        lambda: operations.read(limit=10, desc=True)["entries"])

    errors = {}
    for name, message in (
        ("workers", workers_error),
        ("devices", devices_error),
        ("agents", agents_error),
        ("boot_assets", boot_assets_error),
        ("enrollment_window", window_error),
        ("recent_operations", recent_error),
    ):
        if message is not None:
            errors[name] = message

    content = {
        "workers": workers,
        "devices": devices,
        "agents": agents,
        "boot_assets": boot_assets,
        "enrollment_window": window,
        "recent_operations": recent,
        "errors": errors,
    }
    canonical = json.dumps(_revision_content(content), sort_keys=True,
                           separators=(",", ":"), ensure_ascii=False, default=str)
    revision = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    etag = f'"{revision}"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}

    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)

    return JSONResponse(
        content={"observed_at": now_iso(), "revision": revision, **content},
        headers=headers,
    )
