"""设备↔Worker 绑定前置规则（预览、单条绑定与批量执行共用）。"""

from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException


@dataclass(frozen=True)
class BindProblem:
    code: str
    message: str
    params: dict[str, Any] = field(default_factory=dict)
    bucket: str = "conflict"
    status_code: int = 409


class BindError(HTTPException):
    """带稳定 code/params 的绑定错误；对外仍是普通 HTTPException detail 字符串。"""

    def __init__(self, status_code: int, detail: str, *, code: str,
                 params: dict[str, Any] | None = None):
        super().__init__(status_code, detail)
        self.code = code
        self.params = params or {}


def invalid_mac_problem(raw_mac: str) -> BindProblem:
    return BindProblem("invalid_mac", "invalid mac", {"mac": raw_mac},
                       bucket="not_found", status_code=400)


def duplicate_problem(mac: str, worker_id: str) -> BindProblem:
    return BindProblem("duplicate_in_manifest", "duplicate in manifest",
                       {"mac": mac, "worker_id": worker_id}, bucket="conflict")


def device_bound_to_worker(devs: dict[str, Any], worker_id: str) -> str | None:
    """反查绑定到该 worker 的设备 mac（设备台账权威面）。"""
    for mac, dev in devs.items():
        if dev.get("bound_worker_id") == worker_id:
            return mac
    return None


def bind_preconditions(
    mac: str,
    worker_id: str,
    dev: dict[str, Any] | None,
    workers: dict[str, Any],
    devs: dict[str, Any],
    *,
    context: str = "preview",
) -> BindProblem | None:
    """返回第一个阻止绑定的问题；绑定时 bound 状态由调用方按 force/幂等处理。"""
    bind_context = context == "bind"
    if bind_context and worker_id not in workers:
        return BindProblem("worker_not_found", f"worker not found: {worker_id}",
                           {"worker_id": worker_id}, bucket="failed", status_code=404)
    if dev is None:
        message = f"device not found: {mac}" if bind_context else "device not in pool"
        return BindProblem("device_not_registered", message, {"mac": mac},
                           bucket="not_found", status_code=404)
    if dev.get("state") == "revoked":
        message = f"device revoked: {mac}" if bind_context else "device revoked"
        return BindProblem("device_revoked", message, {"mac": mac}, bucket="not_found")
    if not bind_context and dev.get("state") == "bound":
        bound = str(dev.get("bound_worker_id") or "")
        return BindProblem("device_already_bound",
                           f"device already bound to {bound}",
                           {"worker_id": bound}, bucket="conflict")
    identity = dev.get("identity") or {}
    if not identity.get("ak_public"):
        message = ("device has no TPM identity: " + mac +
                   "; boot once to claim it before binding") if bind_context else (
            "device has no TPM identity; boot once to claim it before binding")
        return BindProblem("device_no_tpm_identity", message, {"mac": mac})
    if not identity.get("tpm_fingerprint"):
        message = ("device has no pinned TPM fingerprint: " + mac +
                   "; boot once during enrollment window before binding") if bind_context else (
            "device has no pinned TPM fingerprint; boot once during enrollment window")
        return BindProblem("device_no_tpm_fingerprint", message, {"mac": mac})
    if not bind_context and worker_id not in workers:
        return BindProblem("worker_not_found", f"worker not found: {worker_id}",
                           {"worker_id": worker_id}, bucket="not_found", status_code=404)
    bound = device_bound_to_worker(devs, worker_id)
    if bound and not bind_context:
        return BindProblem("worker_already_bound", f"worker already bound to {bound}",
                           {"mac": bound}, bucket="conflict")
    return None


def bind_problem_item(problem: BindProblem, *, mac: str, worker_id: str,
                      key: str = "reason", **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"mac": mac, "worker_id": worker_id, key: problem.message, "code": problem.code, **extra}
    if problem.params:
        item["params"] = problem.params
    return item
