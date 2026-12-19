"""引导链检查端点：控制面聚合台账与内部 nginx 探针，返回带 ETag 的状态快照。"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from ..auth.auth import authenticate, authorize_request
from ..auth.principal import PrincipalRouter
from ..core.utils import now_iso
from ..fleet import routes_agents, routes_devices, routes_workers
from . import checks, probes, routes_assets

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


def _probe_targets(assets: dict | None) -> list[str]:
    if not assets:
        return []
    return [
        item["path"]
        for item in assets.get("stage2") or []
        if item.get("status") == "ok"
        and isinstance(item.get("path"), str)
        and item["path"].startswith("/tftp/")
    ]


@router.get("/boot-checks")
def get_boot_checks(request: Request):
    """引导链检查快照：复用台账加载器与内部 nginx 探针；支持 If-None-Match/304。"""
    workers, workers_error = _collect(routes_workers.list_workers)
    devices, devices_error = _collect(lambda: routes_devices.list_devices("all"))
    agents, agents_error = _collect(lambda: routes_agents.list_agents(True))
    assets, assets_error = _collect(routes_assets.get_boot_assets)

    errors: dict[str, str] = {}
    for name, message in (
        ("workers", workers_error),
        ("devices", devices_error),
        ("agents", agents_error),
        ("boot_assets", assets_error),
    ):
        if message is not None:
            errors[name] = message

    targets = _probe_targets(assets)
    probe_values: dict[str, bool | None] | None = None
    probe_code: str | None = None
    if targets:
        try:
            probe_values, probe_code = probes.probe_paths(targets)
        except Exception as exc:
            probe_values, probe_code = {path: None for path in targets}, "probe_unavailable"
            errors["probes"] = _error_detail(exc)

    result = checks.build_boot_checks(
        assets=assets,
        agents=agents,
        workers=workers,
        devices=devices,
        probes=probe_values,
        probe_code=probe_code,
    )
    content = {
        "checks": result["checks"],
        "overall": result["overall"],
        "counted": result["counted"],
        "normal": result["normal"],
        "errors": errors,
    }
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    revision = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    etag = f'"{revision}"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return JSONResponse(
        content={"observed_at": now_iso(), "revision": revision, **content},
        headers=headers,
    )
