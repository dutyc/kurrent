"""设置管理端点（Bearer 鉴权）：注册窗口开启/查询/关闭、TPM 证明强制开关。

窗口/开关状态逻辑在 trust 域（被 boot 证明链路共用），本模块仅 HTTP 壳。
"""

import datetime as _dt

from fastapi import Depends, HTTPException, Request

from ..auth.auth import authenticate, authorize_request
from ..core.config import REGISTRATION_WINDOW_TTL_MIN_MINUTES, settings
from ..core.models import OpenRegistrationWindowRequest, SetEnforcementRequest
from ..storage import settings as runtime_settings
from ..storage.operations import record
from ..trust.trust import PLATFORM_ENROLLMENT_KEY, PLATFORM_WINDOW_TTL_MINUTES, enforcement_enabled, platform_enrolled, platform_window, platform_window_open, window_open, window_record, window_status
from ..core.utils import client_host, now_iso

from ..auth.principal import PrincipalRouter

router = PrincipalRouter(
    dependencies=[Depends(authenticate), Depends(authorize_request)],
    principal={"human", "automation"},
)


@router.get("/settings/registration-window")
def get_registration_window():
    """查询注册窗口状态：时间维度（open / 开启时刻 / TTL / 关闭时刻 / 剩余秒数）
    + 额度维度（max_devices / admitted / remaining_devices / quota_exhausted）
    + limits（当前声明的 TTL/额度上限，WebUI 按它做输入约束）。
    TTL 到期自动关闭（懒计算，不主动清理）；额度用尽不再放行新设备（不主动清窗口记录）。
    未配置/已关闭 → open=false。"""
    return _window_payload()


def _window_payload() -> dict:
    """窗口状态 + 当前声明的上限（WebUI 按 limits 收敛输入控件）。"""
    status = window_status()
    status["limits"] = {
        "ttl_minutes_min": REGISTRATION_WINDOW_TTL_MIN_MINUTES,
        "ttl_minutes_max": settings.registration_window_max_ttl_minutes,
        "max_devices": settings.registration_window_max_devices,
    }
    return status


@router.post("/settings/registration-window", status_code=201)
def open_registration_window(req: OpenRegistrationWindowRequest, request: Request):
    """开启注册窗口（部署期）：TTL 上限来自声明 spec.registration（不可配置为永久），
    注册只在窗口期可发生。max_devices 为放行额度（台），省略/null = 不限；已放行数
    派生自设备台账（窗口期内 source=ipxe 且 first_seen >= 开启时刻的条目），不另存计数器。
    已开启 → 409（先关闭再开）；过期残留记录可直接重开（覆盖）。"""
    ttl_max = settings.registration_window_max_ttl_minutes
    devices_max = settings.registration_window_max_devices
    if not (REGISTRATION_WINDOW_TTL_MIN_MINUTES <= req.ttl_minutes <= ttl_max):
        raise HTTPException(
            400,
            f"ttl_minutes must be within {REGISTRATION_WINDOW_TTL_MIN_MINUTES}-{ttl_max}",
        )
    if req.max_devices is not None and not (1 <= req.max_devices <= devices_max):
        raise HTTPException(400, f"max_devices must be within 1-{devices_max}")
    record_ = {"opened_at": now_iso(), "ttl_minutes": req.ttl_minutes, "max_devices": req.max_devices}
    if window_open():
        raise HTTPException(409, "registration window already open")
    runtime_settings.set("registration_window", record_)
    record("settings.registration_window", "open", ttl_minutes=req.ttl_minutes,
           max_devices=req.max_devices, client=client_host(request))
    return _window_payload()


@router.delete("/settings/registration-window")
def close_registration_window(request: Request):
    """提前关闭注册窗口：窗口期外注册被拒。从未开启/无记录 → 409。"""
    if not window_record():
        raise HTTPException(409, "registration window is not open")
    runtime_settings.set("registration_window", None)
    record("settings.registration_window", "close", client=client_host(request))
    return {"open": False}


def _platform_payload() -> dict:
    """平台注册窗口 + 已完成密钥注册的 MAC 清单（按注册时间新到旧）。

    窗口自开启起 60 分钟自动关闭；closes_at / remaining_seconds 供管理端展示。"""
    window = platform_window()
    is_open = platform_window_open()
    enrolled = [
        {"mac": mac, "at": entry.get("at")}
        for mac, entry in sorted(
            platform_enrolled().items(),
            key=lambda item: str((item[1] or {}).get("at") or ""),
            reverse=True,
        )
        if isinstance(entry, dict)
    ]
    closes_at = None
    remaining = 0
    if window and is_open:
        try:
            closes = _dt.datetime.fromisoformat(window["opened_at"]) + _dt.timedelta(
                minutes=PLATFORM_WINDOW_TTL_MINUTES)
            closes_at = closes.isoformat()
            remaining = max(0, int((closes - _dt.datetime.now().astimezone()).total_seconds()))
        except (ValueError, TypeError):
            closes_at = None
    return {
        "open": is_open,
        "opened_at": window.get("opened_at") if window else None,
        "closes_at": closes_at,
        "remaining_seconds": remaining,
        "enrolled": enrolled,
    }


@router.get("/settings/platform-enrollment")
def get_platform_enrollment():
    """查询平台注册窗口：开启期间签名固件会执行 sbenroll 写入 Secure Boot 密钥
    （PK/KEK/db）。enrolled 为已完成注册的设备清单，关闭窗口后保留。"""
    return _platform_payload()


@router.post("/settings/platform-enrollment", status_code=201)
def open_platform_enrollment(request: Request):
    """开启平台注册窗口：未注册的机器下次引导会写入平台密钥并重启；
    已注册的机器重复执行不会改动变量。窗口自开启起 60 分钟自动关闭；
    已开启 → 409（先关闭再开）。"""
    if platform_window_open():
        raise HTTPException(409, "platform enrollment window already open")
    runtime_settings.set(PLATFORM_ENROLLMENT_KEY, {"opened_at": now_iso()})
    record("settings.platform_enrollment", "open", client=client_host(request))
    return _platform_payload()


@router.delete("/settings/platform-enrollment")
def close_platform_enrollment(request: Request):
    """关闭平台注册窗口：引导脚本不再下发密钥注册流程；已注册设备不受影响。
    已到期但未清理的记录也可手动清除。"""
    if platform_window() is None:
        raise HTTPException(409, "platform enrollment window is not open")
    runtime_settings.set(PLATFORM_ENROLLMENT_KEY, None)
    record("settings.platform_enrollment", "close", client=client_host(request))
    return _platform_payload()


@router.get("/settings/enforcement")
def get_enforcement():
    """查询 TPM 证明强制开关（默认开启；显式关闭仅用于过渡/排障）。"""
    return {"enabled": enforcement_enabled()}


@router.put("/settings/enforcement")
def set_enforcement(req: SetEnforcementRequest, request: Request):
    """切换 TPM 证明强制开关（默认开启）：开启后无 AK 设备 /boot-vars 直接拒绝下发
    （注入四条件第 4 条硬性，已绑定也不放行）；关闭仅用于过渡/排障（存量无密钥设备）。"""
    enabled = bool(runtime_settings.set("enforce_device_auth", req.enabled))
    record("settings.enforcement", "ok", enabled=enabled, client=client_host(request))
    return {"enabled": enabled}
