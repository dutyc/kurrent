"""设备池管理端点（Bearer 鉴权）：CRUD / 导入 / 绑定 / 批量绑定 / 吊销，及绑定核心逻辑。"""

import copy
import logging
from typing import Any

from fastapi import Depends, HTTPException, Query, Request

from ..trust.attestation import PCR_SELECTION
from ..auth.auth import authenticate, authorize_request
from ..core.models import BatchBindRequest, BindPair, CreateDeviceRequest, ImportDevicesRequest, SetDeviceBootFirmwareRequest, UpdateDeviceMacRequest
from ..boot.dnsmasq import DnsmasqHosts
from ..core.config import settings
from ..core.ops import record
from ..storage.tx import tx
from ..storage import devices as devices_repo
from ..storage import workers as workers_repo
from ..core.utils import canonical_mac, clean_str, client_host, now_iso

log = logging.getLogger("control-plane")

from ..auth.principal import PrincipalRouter

router = PrincipalRouter(
    dependencies=[Depends(authenticate), Depends(authorize_request)],
    principal={"human", "automation"},
)
dnsmasq = DnsmasqHosts(settings.dnsmasq_hosts_file)


@router.get("/devices")
def list_devices(state: str = Query("all")):
    """设备池列表：state 过滤（all/pooled/bound/revoked），含指纹与绑定关系。"""
    if state not in {"all", "pooled", "bound", "revoked"}:
        raise HTTPException(400, "state must be one of: all, pooled, bound, revoked")
    items: list[dict[str, Any]] = []
    for mac, record_ in sorted(devices_repo.load().items()):
        if state != "all" and record_.get("state") != state:
            continue
        items.append(_device_entry(mac, record_))
    return items


@router.get("/devices/{mac}")
def get_device(mac: str):
    """单设备详情：绑定 worker、指纹、首/末次上报。"""
    mac = canonical_mac(mac)
    record_ = devices_repo.get(mac)
    if not record_:
        raise HTTPException(404, f"device not found: {mac}")
    return _device_entry(mac, record_)


def _device_entry(mac: str, record_: dict[str, Any]) -> dict[str, Any]:
    """设备记录投影：存量记录补默认首跳固件，保持字段契约一致。"""
    item = copy.deepcopy(record_)
    item["mac"] = mac
    item.setdefault("boot_firmware", "snponly")
    return item


@router.post("/devices", status_code=201)
def create_device(req: CreateDeviceRequest, request: Request):
    """手动注册设备：MAC（+可选 UUID）入池。重复注册（含已吊销）返回 409。"""
    mac = canonical_mac(req.mac)
    with tx() as conn:
        existing = devices_repo.get(mac, conn)
        if existing is not None:
            raise HTTPException(409, f"device already exists: {mac} (state={existing.get('state')})")
        now = now_iso()
        dev = {
            "mac": mac,
            "uuid": clean_str(req.uuid),
            "state": "pooled",
            "bound_worker_id": None,
            "identity": None,
            "attestation": {"state": "unproven", "last_at": None, "last_reason": None},
            "source": "manual",
            "boot_firmware": req.boot_firmware,
            "fingerprint": {k: v for k, v in {
                "manufacturer": clean_str(req.manufacturer),
                "product": clean_str(req.product),
                "serial": clean_str(req.serial),
            }.items() if v is not None},
            "first_seen": now,
            "last_seen": None,
        }
        devices_repo.upsert(dev, conn)
    record("device.register", "ok", mac=mac, source="manual", client=client_host(request))
    return copy.deepcopy(dev)


@router.put("/devices/{mac}/mac")
def update_device_mac(mac: str, req: UpdateDeviceMacRequest, request: Request):
    """变更设备 MAC（网卡更换）：台账按新 MAC 重建，保留 TPM 身份、绑定、证明基线与指纹；
    已绑定设备的 dnsmasq 投影同步换 MAC。新 MAC 已入池 → 409。"""
    old_mac = canonical_mac(mac)
    new_mac = canonical_mac(req.mac)
    if old_mac == new_mac:
        return _device_record(old_mac)
    client_ip = client_host(request)
    with tx() as conn:
        dev = devices_repo.get(old_mac, conn)
        if not dev:
            raise HTTPException(404, f"device not found: {old_mac}")
        if dev.get("state") == "revoked":
            raise HTTPException(409, f"device revoked: {old_mac}")
        if devices_repo.get(new_mac, conn) is not None:
            raise HTTPException(409, f"device already exists: {new_mac}")
        hostname = None
        if dev.get("state") == "bound" and dev.get("bound_worker_id"):
            worker = workers_repo.get(dev["bound_worker_id"], conn)
            if worker:
                hostname = str(worker["hostname"])
        moved = copy.deepcopy(dev)
        moved["mac"] = new_mac
        devices_repo.upsert(moved, conn)
        devices_repo.delete(old_mac, conn)
        if hostname:
            try:
                dnsmasq.set_binding(new_mac, hostname, _boot_tag(moved.get("boot_firmware")))
            except Exception as exc:
                raise HTTPException(500, f"dnsmasq binding failed: {exc}") from exc
    record("device.mac", "ok", mac=new_mac, old_mac=old_mac, client=client_ip)
    return _device_record(new_mac)


@router.post("/devices/import")
def import_devices(req: ImportDevicesRequest, request: Request):
    """批量导入设备清单（MAC 清单预导入）：逐项独立，重复跳过，非法/吊销计 failed。"""
    if not req.entries:
        raise HTTPException(400, "entries must not be empty")
    created: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []
    now = now_iso()
    with tx() as conn:
        devs = devices_repo.load(conn)
        for entry in req.entries:
            try:
                mac = canonical_mac(entry.mac)
            except HTTPException:
                failed.append({"mac": entry.mac, "reason": "invalid mac"})
                continue
            existing = devs.get(mac)
            if existing:
                if existing.get("state") == "revoked":
                    failed.append({"mac": mac, "reason": "device revoked"})
                else:
                    skipped.append({"mac": mac, "reason": f"already {existing.get('state')}"})
                continue
            dev = {
                "mac": mac,
                "uuid": clean_str(entry.uuid),
                "state": "pooled",
                "bound_worker_id": None,
                "identity": None,
                "attestation": {"state": "unproven", "last_at": None, "last_reason": None},
                "source": "manual",
                "boot_firmware": entry.boot_firmware,
                "fingerprint": {k: v for k, v in {
                    "manufacturer": clean_str(entry.manufacturer),
                    "product": clean_str(entry.product),
                    "serial": clean_str(entry.serial),
                }.items() if v is not None},
                "first_seen": now,
                "last_seen": None,
            }
            devices_repo.upsert(dev, conn)
            created.append({"mac": mac})
    record("device.import", "ok", client=client_host(request),
           created=len(created), skipped=len(skipped), failed=len(failed))
    return {"created": created, "skipped": skipped, "failed": failed}


@router.post("/devices/{mac}/bind")
def bind_device(
    mac: str,
    request: Request,
    worker_id: str = Query(..., description="Target worker to bind the device to."),
    force: bool = Query(False, description="Atomic rebind when device or worker is already bound."),
):
    """绑定设备到 Worker（设备↔worker 一对一授权）。默认 409（设备或 worker 已绑定）；
    force=true 原子换绑：预校验 → 新绑定落盘 → 旧绑定清除（旧设备回池）→ 失败回滚。
    幂等：重复绑定同 worker 直接返回。"""
    mac = canonical_mac(mac)
    result = _bind_device(mac, worker_id, force)
    record("device.bind", "ok", mac=mac, worker_id=worker_id, force=force,
           old_worker_id=result.get("old_worker_id"), old_device_mac=result.get("old_device_mac"),
           client=client_host(request))
    # 凭据推送：host NQN/PSK 按 worker 派生、与设备无关；换绑后重放一次，
    # 保证节点侧 hosts 登记与台账一致（旧 worker 的设备已回池，一并推送）
    # 围栏旧 Worker：吊销凭据并踢断既有连接（未关机的旧机器不得继续读写）；
    # 新 Worker 侧照常推送其绑定凭据。
    from .routes_workers import _push_credentials
    from .credentials import fence_worker
    old_worker = result.get("old_worker_id")
    old_device = result.get("old_device_mac")
    if old_worker and old_worker != worker_id:
        fence_worker(old_worker, mac=mac, reason="device_rebind")
    if old_device and old_device != mac:
        fence_worker(worker_id, mac=old_device, reason="target_device_evicted")
    else:
        _push_credentials(worker_id)
    return _device_record(mac)


@router.delete("/devices/{mac}/bind")
def unbind_device(mac: str, request: Request):
    """解绑设备：设备回池（state=pooled）、移除 dnsmasq 绑定；系统盘保留在 Worker（readiness 降级 partial/idle）。"""
    mac = canonical_mac(mac)
    client_ip = client_host(request)
    with tx() as conn:
        dev = devices_repo.get(mac, conn)
        if not dev:
            raise HTTPException(404, f"device not found: {mac}")
        if dev.get("state") != "bound":
            raise HTTPException(409, f"device not bound: {mac} (state={dev.get('state')})")
        worker_id = dev["bound_worker_id"]
        workers = workers_repo.load(conn)
        hostname = _hostname_of(workers, worker_id)

        dev["state"] = "pooled"
        dev["bound_worker_id"] = None
        devices_repo.upsert(dev, conn)
        if hostname:
            try:
                removed = dnsmasq.remove_hostname(hostname)
                record("dnsmasq.hosts.delete", "ok", worker_id=worker_id, hostname=hostname, removed=removed)
            except Exception as exc:
                raise HTTPException(500, f"dnsmasq unbind failed: {exc}") from exc
    record("device.unbind", "ok", mac=mac, worker_id=worker_id, client=client_ip)
    # 凭据推送：解绑后该 worker 无绑定设备，host_nqns 清空
    from .routes_workers import _push_credentials
    _push_credentials(worker_id)
    return _device_record(mac)


@router.post("/devices/bind/batch/preview")
def batch_bind_preview(req: BatchBindRequest):
    """批量绑定预览（只读）：manifest 清单配对 / sequential 顺序配对 → 配对表。
    冲突项（设备已绑定/worker 已绑定/清单内重复）与池外设备（not_found）不产生任何写入。"""
    pairs = _resolve_pairs(req)
    with tx() as conn:
        workers = workers_repo.load(conn)
        devs = devices_repo.load(conn)
        matched: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        not_found: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_mac, worker_id, pair in pairs:
            try:
                mac = canonical_mac(raw_mac)
            except HTTPException:
                not_found.append({"mac": raw_mac, "worker_id": worker_id, "reason": "invalid mac"})
                continue
            if mac in seen:
                conflicts.append({"mac": mac, "worker_id": worker_id, "reason": "duplicate in manifest"})
                continue
            seen.add(mac)
            dev = devs.get(mac)
            if not dev:
                not_found.append({"mac": mac, "worker_id": worker_id, "reason": "device not in pool"})
                continue
            if dev.get("state") == "revoked":
                not_found.append({"mac": mac, "worker_id": worker_id, "reason": "device revoked"})
                continue
            if dev.get("state") == "bound":
                conflicts.append({"mac": mac, "worker_id": worker_id,
                                  "reason": f"device already bound to {dev.get('bound_worker_id')}"})
                continue
            if not (dev.get("identity") or {}).get("ak_public"):
                conflicts.append({"mac": mac, "worker_id": worker_id,
                                  "reason": "device has no TPM identity; boot once to claim it before binding"})
                continue
            if not (dev.get("identity") or {}).get("tpm_fingerprint"):
                conflicts.append({"mac": mac, "worker_id": worker_id,
                                  "reason": "device has no pinned TPM fingerprint; boot once during enrollment window"})
                continue
            if worker_id not in workers:
                conflicts.append({"mac": mac, "worker_id": worker_id, "reason": f"worker not found: {worker_id}"})
                continue
            bound = _device_bound_to_worker(devs, worker_id)
            if bound:
                conflicts.append({"mac": mac, "worker_id": worker_id,
                                  "reason": f"worker already bound to {bound}"})
                continue
            mismatch = _fingerprint_mismatch(dev, pair)
            matched.append({
                "mac": mac,
                "worker_id": worker_id,
                "device_state": dev.get("state", "pooled"),
                "worker_state": workers[worker_id].get("state", "registered"),
                "fingerprint_mismatch": mismatch,
            })
        return {
            "matched": matched,
            "conflicts": conflicts,
            "not_found": not_found,
            "summary": {
                "total": len(pairs),
                "ok": len(matched),
                "conflict": len(conflicts),
                "not_found": len(not_found),
            },
        }


@router.post("/devices/bind/batch")
def batch_bind(req: BatchBindRequest, request: Request):
    """批量绑定执行（幂等，逐项独立）：已绑定配对 = skipped；池外设备 = failed（须先入池）；
    指纹不符不阻断（succeeded 项带 fingerprint_mismatch 标记）。"""
    pairs = _resolve_pairs(req)
    client_ip = client_host(request)
    succeeded: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_mac, worker_id, pair in pairs:
        try:
            mac = canonical_mac(raw_mac)
        except HTTPException:
            failed.append({"mac": raw_mac, "worker_id": worker_id, "reason": "invalid mac"})
            continue
        if mac in seen:
            skipped.append({"mac": mac, "worker_id": worker_id, "reason": "duplicate in manifest"})
            continue
        seen.add(mac)
        # 幂等预检：已绑定目标 worker → skipped
        devs = devices_repo.load()
        dev = devs.get(mac)
        if dev and dev.get("state") == "bound" and dev.get("bound_worker_id") == worker_id:
            skipped.append({"mac": mac, "worker_id": worker_id, "reason": "already bound"})
            continue
        try:
            _bind_device(mac, worker_id, force=False)
        except HTTPException as exc:
            if exc.status_code == 404:
                failed.append({"mac": mac, "worker_id": worker_id, "reason": str(exc.detail)})
            else:
                skipped.append({"mac": mac, "worker_id": worker_id, "reason": str(exc.detail)})
            continue
        item: dict[str, Any] = {"mac": mac, "worker_id": worker_id}
        dev = devices_repo.get(mac)
        mismatch = _fingerprint_mismatch(dev, pair)
        if mismatch:
            item["fingerprint_mismatch"] = mismatch
        succeeded.append(item)
        record("device.bind", "ok", mac=mac, worker_id=worker_id, force=False,
               old_worker_id=None, old_device_mac=None, client=client_ip)
    record("device.bind.batch", "ok", client=client_ip, ok=len(succeeded),
           skipped=len(skipped), failed=len(failed))
    return {"succeeded": succeeded, "skipped": skipped, "failed": failed}


@router.delete("/devices/revoked")
def purge_revoked_devices(request: Request, dry_run: bool = False,
                          mac: list[str] = Query(default=[])) -> dict:
    """清除已吊销设备（revoked → 删除条目）；`dry_run=true` 只列出将被清除的 MAC。

    `mac` 可重复给出以限定范围（未吊销的 MAC 会被忽略）；缺省清除全部 revoked。
    只做台账清理，不改变绑定关系（revoked 设备本就不允许绑定）；凭据域无条目可清。
    返回按 MAC 排序的列表，便于核对（探测残留、误吊销的清理路径）。
    """
    wanted = {canonical_mac(item) for item in mac} or None
    with tx() as conn:
        devs = devices_repo.load(conn)
        targets = sorted(m for m, dev in devs.items()
                         if dev.get("state") == "revoked"
                         and (wanted is None or m in wanted))
        if targets and not dry_run:
            for target in targets:
                devices_repo.delete(target, conn)
            # 与绑定共享同一把台账锁：避免并发改 dnsmasq 文件时相互覆盖
            for target in targets:
                try:
                    dnsmasq.unblock(target)
                except Exception:
                    log.exception("device.purge: dnsmasq unblock failed for %s", target)
                    record("device.dhcp_unblock", "error", mac=target)
    if targets and not dry_run:
        record("device.purge", "ok", macs=targets, client=client_host(request))
    return {"purged": targets, "count": len(targets), "dry_run": dry_run}


@router.delete("/devices/{mac}")
def revoke_device(mac: str, request: Request):
    """注销设备（吊销）：pooled → revoked；已绑定需先解绑（bound → 409）；已吊销 409。"""
    mac = canonical_mac(mac)
    with tx() as conn:
        record_ = devices_repo.get(mac, conn)
        if not record_:
            raise HTTPException(404, f"device not found: {mac}")
        if record_.get("state") == "revoked":
            raise HTTPException(409, f"device already revoked: {mac}")
        if record_.get("state") == "bound":
            raise HTTPException(
                409, f"device is bound to worker {record_.get('bound_worker_id')}, unbind first: {mac}"
            )
        record_["state"] = "revoked"
        devices_repo.upsert(record_, conn)
        try:
            dnsmasq.block(mac)
        except Exception:
            log.exception("device.revoke: dnsmasq block failed for %s", mac)
            record("device.dhcp_block", "error", mac=mac)
    record("device.revoke", "ok", mac=mac, client=client_host(request))
    return copy.deepcopy(record_)


@router.post("/devices/{mac}/approve-baseline")
def approve_device_baseline(mac: str, request: Request):
    """批准设备最近一次证明上报的 PCR 基线（管理员动作）。

    固件或启动配置变化后，证明会因 pcr_mismatch 被拒并留下待批摘要；管理员核对变更后
    批准，该摘要写为新的平台基线，设备下次启动重新证明。
    """
    mac = canonical_mac(mac)
    with tx() as conn:
        device = devices_repo.get(mac, conn)
        if not device:
            raise HTTPException(404, f"device not found: {mac}")
        if device.get("state") == "revoked":
            raise HTTPException(403, "device revoked")
        attestation = device.get("attestation") or {}
        pending = attestation.get("pending_digest")
        if not pending:
            raise HTTPException(409, "no pending PCR baseline to approve")
        device["pcr_baseline"] = {
            "selection": list(PCR_SELECTION),
            "digest_sha256": pending,
            "recorded_at": now_iso(),
        }
        device["attestation"] = {
            "state": "unproven",
            "last_at": attestation.get("last_at"),
            "last_reason": "baseline_approved",
        }
        devices_repo.upsert(device, conn)
        approved = copy.deepcopy(device)
    record("device.pcr_baseline.approve", "ok", mac=mac,
           digest=pending, client=client_host(request))
    return approved


@router.put("/devices/{mac}/boot-firmware")
def set_device_boot_firmware(mac: str, req: SetDeviceBootFirmwareRequest, request: Request):
    """切换设备首跳固件（snponly / full）。写入设备台账；设备已绑定时重投影该 Worker 的
    dnsmasq dhcp-host 标签（full → set:full），下次 DHCP 首跳即按新固件下发。"""
    mac = canonical_mac(mac)
    with tx() as conn:
        dev = devices_repo.get(mac, conn)
        if not dev:
            raise HTTPException(404, f"device not found: {mac}")
        if dev.get("state") == "revoked":
            raise HTTPException(409, f"device revoked: {mac}")
        hostname = None
        if dev.get("state") == "bound" and dev.get("bound_worker_id"):
            worker_id = dev["bound_worker_id"]
            worker = workers_repo.get(worker_id, conn)
            if not worker:
                raise HTTPException(409, f"device bound to unknown worker: {mac} (worker={worker_id})")
            hostname = str(worker["hostname"])
        previous = dev.get("boot_firmware", "snponly")
        dev["boot_firmware"] = req.boot_firmware
        devices_repo.upsert(dev, conn)
        if hostname:
            try:
                dnsmasq.set_binding(mac, hostname, _boot_tag(req.boot_firmware))
            except Exception as exc:
                raise HTTPException(500, f"dnsmasq binding failed: {exc}") from exc

    record("device.boot_firmware", "ok", mac=mac, boot_firmware=req.boot_firmware,
           previous=previous, client=client_host(request))
    return _device_record(mac)


def _boot_tag(boot_firmware: str | None) -> str | None:
    """设备首跳固件 → dnsmasq dhcp-host 标签：full → set:full；snponly（默认）不加标签。"""
    return "full" if boot_firmware == "full" else None


def _device_record(mac: str) -> dict[str, Any]:
    """设备台账记录投影（含 mac 字段）。"""
    record_ = devices_repo.get(mac)
    if not record_:
        raise HTTPException(404, f"device not found: {mac}")
    return _device_entry(mac, record_)


def _bind_device(mac: str, worker_id: str, force: bool) -> dict[str, Any]:
    """绑定/换绑核心（设备↔worker 一对一授权）。
    force=true 原子换绑：预校验 → 新绑定落盘 → 旧绑定清除（旧设备回池）→ 失败回滚（恢复台账 + 尽力恢复 dnsmasq）。
    幂等：设备已绑该 worker 且 worker 绑定该设备 → 直接返回。返回 {old_worker_id, old_device_mac}。"""
    with tx() as conn:
        workers = workers_repo.load(conn)
        record_ = workers.get(worker_id)
        if not record_:
            raise HTTPException(404, f"worker not found: {worker_id}")
        hostname = str(record_["hostname"])
        devs = devices_repo.load(conn)
        dev = devs.get(mac)
        if not dev:
            raise HTTPException(404, f"device not found: {mac}")
        if dev.get("state") == "revoked":
            raise HTTPException(409, f"device revoked: {mac}")
        # 身份前置：绑定即授权（凭据按绑定下发），设备必须先建立 TPM 身份
        # （窗口期匿名认领只对池中设备开放），否则已绑定盘可被匿名换 AK 冒领
        if not (dev.get("identity") or {}).get("ak_public"):
            raise HTTPException(409, f"device has no TPM identity: {mac}; "
                                     "boot once to claim it before binding")
        if not (dev.get("identity") or {}).get("tpm_fingerprint"):
            raise HTTPException(409, f"device has no pinned TPM fingerprint: {mac}; "
                                     "boot once during enrollment window before binding")

        old_worker = dev.get("bound_worker_id") if dev.get("state") == "bound" else None
        old_device = _device_bound_to_worker(devs, worker_id)
        if old_worker == worker_id and old_device == mac:
            return {"old_worker_id": old_worker, "old_device_mac": old_device}  # 幂等
        if old_worker and not force:
            raise HTTPException(409, f"device already bound to {old_worker}: {mac}")
        if old_device and not force:
            raise HTTPException(409, f"worker already bound to {old_device}: {worker_id}")

        # dnsmasq 预校验（台账与 dhcp 一致性）：非 force 要求双空闲；force 允许旧绑定存在、拒绝第三方占用
        try:
            if force:
                _check_swap_bindings(mac, hostname, old_worker, old_device, workers)
            else:
                dnsmasq.ensure_free(mac, hostname)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

        # 1) 新绑定写库（未提交）+ 旧设备回池
        dev["state"] = "bound"
        dev["bound_worker_id"] = worker_id
        devices_repo.upsert(dev, conn)
        if old_device and old_device != mac:
            old_dev = devs[old_device]
            old_dev["state"] = "pooled"
            old_dev["bound_worker_id"] = None
            devices_repo.upsert(old_dev, conn)

        # 2) dnsmasq：清旧绑定 + 加新绑定（dnsmasq 自己监听 dhcp-hostsfile，无需通知）；
        #    文件写失败 → 抛错回滚事务，并尽力恢复 dnsmasq 投影
        try:
            if old_worker and old_worker != worker_id:
                old_hostname = _hostname_of(workers, old_worker)
                if old_hostname:
                    dnsmasq.remove_hostname(old_hostname)
            if old_device and old_device != mac:
                dnsmasq.remove_hostname(hostname)
            dnsmasq.add_binding(mac, hostname, _boot_tag(dev.get("boot_firmware")))
        except Exception as exc:
            try:
                dnsmasq.remove_hostname(hostname)
                if old_worker and old_worker != worker_id:
                    old_hostname = _hostname_of(workers, old_worker)
                    if old_hostname:
                        dnsmasq.add_binding(mac, old_hostname, _boot_tag(
                            (devs.get(mac) or {}).get("boot_firmware")))
                if old_device and old_device != mac:
                    dnsmasq.add_binding(old_device, hostname, _boot_tag(
                        (devs.get(old_device) or {}).get("boot_firmware")))
            except Exception:
                log.exception("bind rollback: dnsmasq restore failed")
            raise HTTPException(500, f"dnsmasq binding failed: {exc}") from exc

        return {"old_worker_id": old_worker, "old_device_mac": old_device}


def _check_swap_bindings(
    mac: str,
    hostname: str,
    old_worker: str | None,
    old_device: str | None,
    workers: dict[str, Any],
) -> None:
    """force 换绑的 dnsmasq 一致性预检：允许旧绑定存在（mac→旧 worker hostname、hostname→旧设备），
    第三方占用（其他 hostname 用了该 mac、其他 mac 用了该 hostname）→ 拒绝。"""
    old_hostname = _hostname_of(workers, old_worker)
    for binding in dnsmasq.list_bindings():
        if binding.mac == mac:
            if old_hostname and binding.hostname == old_hostname:
                continue
            raise ValueError(f"mac already bound to {binding.hostname}: {mac}")
        if binding.hostname == hostname:
            if old_device == binding.mac:
                continue
            raise ValueError(f"hostname already bound in dnsmasq: {hostname}")


def _device_bound_to_worker(devs: dict[str, Any], worker_id: str) -> str | None:
    """反查绑定到该 worker 的设备 mac（设备台账权威面；devs 为已加载的 devices dict）。"""
    for mac, dev in devs.items():
        if dev.get("bound_worker_id") == worker_id:
            return mac
    return None


def _hostname_of(workers: dict[str, Any], worker_id: str | None) -> str | None:
    if not worker_id:
        return None
    record_ = workers.get(worker_id)
    return str(record_["hostname"]) if record_ else None


def _ensure_device_poolable(mac: str) -> dict[str, Any]:
    """设备池预校验：设备存在、未吊销、未绑定（pooled）→ 返回设备记录；否则 409。"""
    dev = devices_repo.get(mac)
    if not dev:
        raise HTTPException(409, f"device not in pool, register first: {mac}")
    if dev.get("state") == "revoked":
        raise HTTPException(409, f"device revoked: {mac}")
    if dev.get("state") == "bound":
        raise HTTPException(409, f"device already bound to {dev.get('bound_worker_id')}: {mac}")
    return dev


def _unbind_worker_devices(data: dict[str, Any], worker_id: str) -> list[str]:
    """联动解绑：把绑定到该 worker 的设备全部回池（state=pooled），返回解绑 mac 列表。"""
    unbound: list[str] = []
    for mac, dev in data["devices"].items():
        if dev.get("bound_worker_id") == worker_id:
            dev["state"] = "pooled"
            dev["bound_worker_id"] = None
            unbound.append(mac)
    return unbound


def _resolve_pairs(req: BatchBindRequest) -> list[tuple[str, str, BindPair | None]]:
    """解析批量配对方式：manifest（pairs 清单）或 sequential（macs/worker_ids 下标对齐）。"""
    if req.mode == "manifest":
        if not req.pairs:
            raise HTTPException(400, "mode=manifest requires pairs")
        return [(p.mac, p.worker_id, p) for p in req.pairs]
    if req.mode == "sequential":
        if not req.macs or not req.worker_ids:
            raise HTTPException(400, "mode=sequential requires macs and worker_ids")
        if len(req.macs) != len(req.worker_ids):
            raise HTTPException(400, "macs and worker_ids must have the same length")
        return [(m, w, None) for m, w in zip(req.macs, req.worker_ids)]
    raise HTTPException(400, "mode must be manifest or sequential")


def _fingerprint_mismatch(dev: dict[str, Any] | None, pair: BindPair | None) -> dict[str, Any] | None:
    """清单申报列与设备上报指纹比对（申报性质，不阻断绑定）：
    申报值有值且与上报值（已上报）不符 → {"fields": [列名...]}；无比对列或一致 → None。"""
    if pair is None or dev is None:
        return None
    fp = dev.get("fingerprint") or {}
    checks = (
        ("manufacturer", pair.manufacturer, fp.get("manufacturer")),
        ("product", pair.product, fp.get("product")),
        ("serial", pair.serial, fp.get("serial")),
        ("uuid", pair.uuid, dev.get("uuid")),
    )
    fields = [
        name for name, expected, actual in checks
        if expected and actual is not None and str(expected).strip() != str(actual).strip()
    ]
    return {"fields": fields} if fields else None
