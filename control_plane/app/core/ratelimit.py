"""匿名端点与审计洪泛限速。

滑动窗口 + 进程内计数：控制面是单实例，重启即清空。用途是抑制扫描、放大、无意义
的无效 AK/quote 喷洒与匿名失败请求刷审计（这些路径都不鉴权），不作为身份或安全边界。
计数按来源 IP（nginx 覆盖写入 X-Real-IP，因此不能被客户端伪造）。

- enroll：POST /enroll 的引导尝试（无匹配 token 的请求每次都会写审计行）；
- audit_deny：匿名请求 4xx 的审计写入（超出后只保留告警，不逐条落库）；
- audit_deny_global：全部来源合计的匿名失败上限（防多 IP 洪泛仍线性写库）；
- management：已认证主体的管理面请求准入（按主体，超限 429 不写审计）；
- alarm：同类告警写入节流（防告警本身成为审计写入放大源）；
- *_alarm：对应限速的告警节流（同一来源每分钟一次，global 为全局限一次）。

阈值可用 HEXCHORA_CP_RATE_LIMIT_<SCOPE> 覆盖（每分钟次数，<=0 关闭）。
"""

import os
import threading
import time
from collections import deque

WINDOW_SECONDS = 60.0
DEFAULT_LIMITS = {"report": 120, "challenge": 120, "rotate": 10, "boot_vars": 240,
                  "boot_ipxe": 240,
                  "boot_phase": 240, "enroll_report": 60,
                  "enroll": 30, "enroll_alarm": 1,
                  "audit_deny": 60, "audit_deny_alarm": 1,
                  "audit_deny_global": 600, "audit_deny_global_alarm": 1,
                  "management": 600, "management_alarm": 1, "alarm": 60}
# 上限防护：来源 IP 很多时清掉窗口内已无请求的桶（正常规模远低于此）
_MAX_BUCKETS = 4096

_LOCK = threading.Lock()
_BUCKETS: dict[tuple[str, str], deque[float]] = {}


def limit_for(scope: str) -> int:
    raw = os.getenv(f"HEXCHORA_CP_RATE_LIMIT_{scope.upper()}")
    default = DEFAULT_LIMITS.get(scope, 0)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def check(scope: str, key: str, *, now: float | None = None) -> float | None:
    """记一次访问：放行返回 None；超限返回建议等待秒数（>=1）。key 为空不限。"""
    key = (key or "").strip()
    limit = limit_for(scope)
    if not key or limit <= 0:
        return None
    now = time.monotonic() if now is None else now
    with _LOCK:
        bucket = _BUCKETS.setdefault((scope, key), deque())
        while bucket and now - bucket[0] >= WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= limit:
            return max(1.0, WINDOW_SECONDS - (now - bucket[0]))
        bucket.append(now)
        if len(_BUCKETS) > _MAX_BUCKETS:
            _sweep(now)
    return None


def _sweep(now: float) -> None:
    for key in [k for k, v in _BUCKETS.items() if not v or now - v[-1] >= WINDOW_SECONDS]:
        _BUCKETS.pop(key, None)


def reset() -> None:
    """清空计数（测试隔离用）。"""
    with _LOCK:
        _BUCKETS.clear()
