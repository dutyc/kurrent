"""Worker 管理端点（Bearer 鉴权）：CRUD / 批量 / MAC 换绑与台账投影。

系统盘、默认启动与 NVMe-oF 凭据端点在 routes_worker_disks / routes_credentials。
"""

import logging
from typing import Any

from fastapi import Depends, HTTPException, Query, Request

from .client import AgentAPIError, agent_error_detail
from ..auth.auth import authenticate, authorize_request
from ..core.config import settings
from ..core.models import BatchCreateWorkersRequest, BatchDeleteWorkersRequest, CreateWorkerRequest, UpdateWorkerMacRequest
from ..boot.dnsmasq import DnsmasqHosts
from ..core.ops import record
from .registry import registry as agents
from ..storage import credentials as credentials_repo
from ..storage.tx import tx
from ..storage import devices as devices_repo
from ..storage import workers as workers_repo
from ..core.utils import WORKER_ID_RE, canonical_hostname, canonical_id, canonical_mac, client_host, ensure_hostname_not_in_workers, gen_worker_id, worker_disks
from .routes_devices import _bind_device, _boot_tag, _ensure_device_poolable, _unbind_worker_devices
from .bind_rules import BindError
from ..auth.principal import PrincipalRouter

from .credentials import _credential_meta, _forget_worker_credentials, _push_credentials, fence_worker
from .worker_state import _actual_state, _delete_target, _enrich_worker

log = logging.getLogger("control-plane")
dnsmasq = DnsmasqHosts(settings.dnsmasq_hosts_file)

router = PrincipalRouter(
    dependencies=[Depends(authenticate), Depends(authorize_request)],
    principal={"human", "automation"},
)


def _allocate_worker_id(workers: dict[str, Any]) -> str:
    for _ in range(32):
        worker_id = gen_worker_id()
        if worker_id not in workers:
            return worker_id
    raise HTTPException(500, "failed to allocate a unique worker_id")


@router.get("/workers")
def list_workers():
    return [
        _enrich_worker(worker_id, record_)
        for worker_id, record_ in sorted(workers_repo.load().items())
    ]


@router.get("/workers/{worker_id}")
def get_worker(worker_id: str):
    worker_id = canonical_id(worker_id)
    record_ = workers_repo.get(worker_id)
    if not record_:
        raise HTTPException(404, f"worker not found: {worker_id}")
    return _enrich_worker(worker_id, record_)


@router.get("/workers/{worker_id}/boot-diagnostic")
def get_worker_boot_diagnostic(worker_id: str):
    """引导变量诊断投影：与固件实际下发同一判定，但密钥只返回存在标志与占位符。"""
    worker_id = canonical_id(worker_id)
    record_ = workers_repo.get(worker_id)
    if not record_:
        raise HTTPException(404, f"worker not found: {worker_id}")
    from ..boot.routes import worker_boot_diagnostic
    return worker_boot_diagnostic(worker_id, record_)


@router.get("/workers/{worker_id}/status")
def get_worker_status(worker_id: str):
    worker_id = canonical_id(worker_id)
    record_ = workers_repo.get(worker_id)
    if not record_:
        raise HTTPException(404, f"worker not found: {worker_id}")
    return {
        "worker": _enrich_worker(worker_id, record_),
        "actual": _actual_state(record_),
    }


@router.get("/workers/{worker_id}/disks/status")
def get_worker_disks_status(worker_id: str):
    """逐盘运行时状态：导出在线、凭据在位、活跃会话、盘占用（逻辑大小 + 物理分配）。

    盘可能分布在不同 Agent（放置策略均摊）：按盘所属 Agent 分组各取一次盘状态，
    再按盘 NQN 对齐。凭据为 Worker 级，关联展示、不重复取数。"""
    worker_id = canonical_id(worker_id)
    record_ = workers_repo.get(worker_id)
    if not record_:
        raise HTTPException(404, f"worker not found: {worker_id}")
    disks = worker_disks(record_)

    status_by_nqn: dict[str, dict[str, Any]] = {}
    agent_errors: dict[str, str] = {}
    for agent_id in {d.get("agent") for d in disks if d.get("agent")}:
        try:
            agent = agents.get(agent_id)
            client = agents.client(agent)
            backend = str((client.capabilities() or {}).get("backend", ""))
        except KeyError:
            agent_errors[agent_id] = f"agent not registered: {agent_id}"
            continue
        except AgentAPIError as exc:
            agent_errors[agent_id] = exc.detail
            continue
        except Exception as exc:
            agent_errors[agent_id] = str(exc)
            continue
        if backend == "nvmet":
            from . import storage_resources as storage_svc
            try:
                view = storage_svc.topology_view(agent_id)
            except Exception as exc:
                agent_errors[agent_id] = str(exc)
                continue
            node = view.get("node") or {}
            if not node.get("reachable"):
                agent_errors[agent_id] = node.get("last_error") or f"agent unreachable: {agent_id}"
                continue
            volumes = {v["id"]: v.get("actual") or {}
                       for v in view["resources"].get("volumes", [])}
            for s in view["resources"].get("subsystems", []):
                actual = s.get("actual") or {}
                nqn = s["id"]
                namespaces = actual.get("namespaces") or []
                luns = []
                for ns in namespaces:
                    backing = ns.get("device_path") or ""
                    vol = volumes.get(ns.get("volume") or "") or {}
                    luns.append({"nsid": ns.get("nsid"), "backing": backing,
                                 "size": vol.get("size"),
                                 "physical_bytes": vol.get("allocated_bytes")})
                controllers = actual.get("controllers") or []
                if isinstance(controllers, list):
                    controllers = [c.get("id") if isinstance(c, dict) else str(c)
                                   for c in controllers]
                status_by_nqn[nqn] = {
                    "nqn": nqn,
                    "exported": bool(actual.get("ports")),
                    "hosts": [h.get("hostnqn") if isinstance(h, dict) else str(h)
                              for h in actual.get("hosts", [])],
                    "controllers": controllers,
                    "luns": luns,
                }
            continue
        try:
            targets = client.disk_status()
        except AgentAPIError as exc:
            agent_errors[agent_id] = exc.detail
            continue
        for t in targets:
            key = t.get("nqn") or t.get("iqn")
            if key:
                status_by_nqn[key] = t

    items = []
    for d in disks:
        st = status_by_nqn.get(d.get("nqn")) or status_by_nqn.get(d.get("iqn")) or {}
        luns = st.get("luns") or []
        lun = luns[0] if luns else {}
        items.append({
            "os_tag": d.get("os_tag"),
            "os": d.get("os"),
            "nqn": d.get("nqn"),
            "iqn": d.get("iqn"),
            "exported": st.get("exported"),
            "hosts": st.get("hosts", []),
            "controllers": st.get("controllers", []),
            "size": lun.get("size"),
            "physical_bytes": lun.get("physical_bytes"),
            "error": agent_errors.get(d.get("agent")),
        })

    entry = credentials_repo.get(worker_id)
    credential = _credential_meta(entry) if entry else {"worker_id": worker_id, "exists": False}
    return {"worker_id": worker_id, "credential": credential, "disks": items}


@router.post("/workers", status_code=201)
def create_worker(req: CreateWorkerRequest, request: Request):
    """注册 Worker 身份：控制面分配 12 位 hex worker_id，写入台账 + hostname 绑定。
    mac 可选：不传 = 纯空转 Worker；传 = 校验设备在设备池中并直接绑定（一对一授权）。
    存储与身份分离：系统盘须另调 POST /workers/{worker_id}/luns/disk。"""
    raw_hostname = (req.hostname or "").strip()
    hostname = canonical_hostname(raw_hostname) if raw_hostname else ""
    if hostname and WORKER_ID_RE.match(hostname):
        raise HTTPException(400, f"hostname must not be a worker_id: {hostname}")
    arch = req.arch or settings.default_arch
    mac = canonical_mac(req.mac) if req.mac else None

    with tx() as conn:
        workers = workers_repo.load(conn)
        worker_id = _allocate_worker_id(workers)
        if hostname:
            ensure_hostname_not_in_workers(workers, hostname)
        if mac:
            _ensure_device_poolable(mac)
            try:
                dnsmasq.ensure_free(mac, hostname)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc

        client_ip = client_host(request)
        record("create_worker", "started", worker_id=worker_id, client=client_ip)

        worker_record = {
            "hostname": hostname,
            "arch": arch,
            "state": "registered",
            "disks": [],
        }
        if req.boot:
            worker_record["boot"] = req.boot.dict(exclude_none=True)
        workers_repo.upsert(worker_id, worker_record, conn)
        record("workers.write", "ok", worker_id=worker_id)

        if mac:
            # 绑定设备（设备↔worker 一对一授权）：复用绑定核心流程
            bind_result = _bind_device(mac, worker_id, force=False)
            record("device.bind", "ok", mac=mac, worker_id=worker_id, force=False,
                   old_worker_id=bind_result.get("old_worker_id"),
                   old_device_mac=bind_result.get("old_device_mac"), client=client_ip)
        else:
            record("create_worker", "idle", worker_id=worker_id, hostname=hostname,
                   mac=None, client=client_ip)

        record("create_worker", "succeeded", worker_id=worker_id, client=client_ip)
        created = workers_repo.get(worker_id, conn) or worker_record
        return _enrich_worker(worker_id, created)


@router.post("/workers/batch")
def batch_create_workers(req: BatchCreateWorkersRequest, request: Request):
    """批量创建 Worker（逐项独立）：每项 worker_id 由控制面分配，hostname 留空；
    macs 与 count 等长时逐项绑定（设备须在池中，不传 = 全部纯空转）。
    设备不可绑定 → failed 且该项不创建（可修正后重试）。"""
    if req.macs is not None and len(req.macs) != req.count:
        raise HTTPException(400, f"macs length {len(req.macs)} must equal count {req.count}")

    succeeded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    client_ip = client_host(request)
    record("create_worker.batch", "started", count=req.count, client=client_ip)

    with tx() as conn:
        workers = workers_repo.load(conn)
        for index in range(req.count):
            worker_id = _allocate_worker_id(workers)
            hostname = ""
            raw_mac = req.macs[index] if req.macs else None
            mac = None
            device_before = None
            created = False
            try:
                if raw_mac:
                    try:
                        mac = canonical_mac(raw_mac)
                    except HTTPException as exc:
                        raise BindError(400, str(exc.detail), code="invalid_mac",
                                        params={"mac": raw_mac}) from exc
                if mac:
                    device_before = devices_repo.get(mac, conn)
                    _ensure_device_poolable(mac)
                    try:
                        dnsmasq.ensure_free(mac, hostname)
                    except ValueError as exc:
                        raise BindError(409, str(exc), code="dnsmasq_conflict") from exc
                worker_record = {
                    "hostname": hostname,
                    "arch": req.arch or settings.default_arch,
                    "state": "registered",
                    "disks": [],
                }
                if req.boot:
                    worker_record["boot"] = req.boot.dict(exclude_none=True)
                workers[worker_id] = worker_record
                workers_repo.upsert(worker_id, worker_record, conn)
                created = True
                record("workers.write", "ok", worker_id=worker_id)
                if mac:
                    bind_result = _bind_device(mac, worker_id, force=False)
                    record("device.bind", "ok", mac=mac, worker_id=worker_id, force=False,
                           old_worker_id=bind_result.get("old_worker_id"),
                           old_device_mac=bind_result.get("old_device_mac"), client=client_ip)
                succeeded.append({"worker_id": worker_id, "hostname": hostname, "mac": mac})
            except Exception as exc:
                detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
                if device_before is not None:
                    devices_repo.upsert(device_before, conn)
                if created:
                    # 绑定阶段失败：回滚该项台账与设备状态（dnsmasq 由 _bind_device 内部尽力恢复），可修正后重试
                    workers.pop(worker_id, None)
                    workers_repo.delete(worker_id, conn)
                    record("create_worker.batch", "rollback", worker_id=worker_id,
                           error=str(detail), client=client_ip)
                code = getattr(exc, "code", "") or "worker_create_failed"
                params = getattr(exc, "params", None) or {}
                item = {
                    "index": index,
                    "worker_id": worker_id,
                    "hostname": hostname,
                    "mac": mac if mac is not None else raw_mac,
                    "error": str(detail),
                    "code": code,
                }
                if params:
                    item["params"] = params
                failed.append(item)

    record("create_worker.batch", "ok", created=len(succeeded),
           failed=len(failed), client=client_ip)
    return {"succeeded": succeeded, "failed": failed}


@router.put("/workers/{worker_id}/mac")
def update_worker_mac(worker_id: str, req: UpdateWorkerMacRequest, request: Request):
    """修改 Worker 的 MAC 绑定（hostname 不变）：映射为设备换绑——
    新 MAC 须在设备池中（pooled），绑定新设备；旧设备解绑回池。
    绑定关系以设备台账为权威：旧设备从 `devices 表` 反查，dnsmasq 绑定是派生投影，
    缺失不影响换绑（本端点负责补写）。审计记 device.bind + worker.mac.update（兼容）。"""
    worker_id = canonical_id(worker_id)
    new_mac = canonical_mac(req.mac)

    client_ip = client_host(request)
    try:
        with tx() as conn:
            record_ = workers_repo.get(worker_id, conn)
            if not record_:
                raise HTTPException(404, f"worker not found: {worker_id}")
            hostname = str(record_.get("hostname") or "")
            record("worker.mac.update", "started", worker_id=worker_id, client=client_ip)

            devs = devices_repo.load(conn)
            new_dev = devs.get(new_mac)
            if not new_dev:
                raise HTTPException(409, f"device not in pool, register first: {new_mac}")
            new_state = new_dev.get("state")
            if new_state == "revoked":
                raise HTTPException(409, f"device revoked: {new_mac}")
            bound_worker = new_dev.get("bound_worker_id") if new_state == "bound" else None
            if bound_worker and bound_worker != worker_id:
                raise HTTPException(409, f"device already bound to {bound_worker}: {new_mac}")
            # 身份前置（与 _bind_device 同口径）：新绑定要求设备已有 TPM 身份；
            # 已是本 worker 的幂等路径不拦（允许补写丢失的投影）
            if bound_worker != worker_id and not (new_dev.get("identity") or {}).get("ak_public"):
                raise HTTPException(409, f"device has no TPM identity: {new_mac}; "
                                         "boot once to claim it before binding")

            old_mac = next((mac for mac, dev in devs.items()
                            if dev.get("state") == "bound" and dev.get("bound_worker_id") == worker_id), None)
            changed = bound_worker != worker_id
            old_released: str | None = None
            if changed:
                new_dev["state"] = "bound"
                new_dev["bound_worker_id"] = worker_id
                devices_repo.upsert(new_dev, conn)
                if old_mac and old_mac != new_mac:
                    old_dev = devs[old_mac]
                    old_dev["state"] = "pooled"
                    old_dev["bound_worker_id"] = None
                    devices_repo.upsert(old_dev, conn)
                    old_released = old_mac

            # dnsmasq 是设备台账的派生投影：缺失补写、已有替换（hostname 不变，仅换 MAC）；
            # 空 hostname 不产生 dnsmasq 绑定；文件写失败 → 抛错回滚台账
            if hostname:
                try:
                    dnsmasq.set_binding(new_mac, hostname, _boot_tag(new_dev.get("boot_firmware")))
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
                except Exception as exc:
                    raise HTTPException(500, f"dnsmasq binding failed: {exc}") from exc

            record("worker.mac.update", "ok", worker_id=worker_id, hostname=hostname,
                   old_mac=old_mac, new_mac=new_mac, changed=changed, client=client_ip)
            if old_released:
                record("device.unbind", "ok", mac=old_released, worker_id=worker_id,
                       reason="worker.mac.update", client=client_ip)
            if changed:
                record("device.bind", "ok", mac=new_mac, worker_id=worker_id, force=True,
                       old_worker_id=worker_id, old_device_mac=old_released, client=client_ip)
        # 换设备（旧 MAC 让位）：旧机器仍握有本 Worker 的 PSK，围栏吊销并踢连接；
        # 新设备引导前须重签发凭据。仅幂等重放（无设备让位）时照常推送。
        if old_released:
            fence_worker(worker_id, mac=old_released, reason="worker_device_swap")
        else:
            _push_credentials(worker_id)
        return _enrich_worker(worker_id, record_)
    except HTTPException as exc:
        record("worker.mac.update", "failed", worker_id=worker_id, client=client_ip,
               error=str(exc.detail))
        raise


@router.delete("/workers/{worker_id}")
def delete_worker(
    worker_id: str,
    request: Request,
    delete_disk: bool = Query(False, description="Delete the disk backing .img as well."),
    ignore_missing_target: bool = Query(False, description="Ignore 404 from Agent while deleting LUNs."),
):
    worker_id = canonical_id(worker_id)
    record_ = workers_repo.get(worker_id)
    if record_ is None:
        raise HTTPException(404, f"worker not found: {worker_id}")

    client_ip = client_host(request)
    record("delete_worker", "started", worker_id=worker_id, client=client_ip, delete_disk=delete_disk)

    try:
        # 网络步骤先做、且在台账事务之外：Agent 超时不能占着 SQLite 写锁
        # 吊销凭据推送（删盘前）：Agent 移除该 worker 的 hosts 登记并清缓存
        _push_credentials(worker_id, secret=None)

        if record_.get("cd"):
            _delete_target(record_["cd"], delete_file=False, ignore_missing=ignore_missing_target)
            record("agent.delete_cd", "ok", worker_id=worker_id, agent=record_["cd"]["agent"], iqn=record_["cd"]["iqn"])
        for disk in worker_disks(record_):
            _delete_target(disk, delete_file=delete_disk, ignore_missing=ignore_missing_target)
            record("agent.delete_disk", "ok", worker_id=worker_id, agent=disk["agent"], iqn=disk["iqn"], delete_file=delete_disk)

        # 台账只做原子删除：解绑设备与清凭据与删 worker 同事务，网络副作用不再包裹
        with tx() as conn:
            if workers_repo.get(worker_id, conn) is None:
                raise HTTPException(404, f"worker not found: {worker_id}")

            devs = {"devices": devices_repo.load(conn)}
            unbound = _unbind_worker_devices(devs, worker_id)
            for mac in unbound:
                devices_repo.upsert(devs["devices"][mac], conn)

            hostname = str(record_.get("hostname") or "")
            # 先清凭据（含 audit 留痕）再删 worker：删行会触发凭据表 CASCADE
            _forget_worker_credentials(worker_id)
            workers_repo.delete(worker_id, conn)
            record("workers.delete", "ok", worker_id=worker_id)

        for mac in unbound:
            record("device.unbind", "ok", mac=mac, worker_id=worker_id,
                   reason="worker.delete", client=client_ip)

        removed = dnsmasq.remove_hostname(hostname) if hostname else False
        record("dnsmasq.hosts.delete", "ok", worker_id=worker_id, hostname=hostname, removed=removed)

        record("delete_worker", "succeeded", worker_id=worker_id, client=client_ip)
        return {"deleted": worker_id, "delete_disk": delete_disk, "dnsmasq_removed": removed}
    except AgentAPIError as exc:
        record("delete_worker", "failed", worker_id=worker_id, client=client_ip, error=exc.detail)
        raise HTTPException(exc.status_code, agent_error_detail(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        record("delete_worker", "failed", worker_id=worker_id, client=client_ip, error=str(exc))
        raise HTTPException(500, str(exc)) from exc


@router.post("/workers/delete/batch")
def batch_delete_workers(req: BatchDeleteWorkersRequest, request: Request):
    """批量删除 Worker：逐项独立执行（单项失败不影响其余），返回 succeeded / failed 汇总。
    每项：删 CD/系统盘 target（delete_disk 控制是否连 .img）、移台账、移除 dnsmasq 绑定；
    全部成功项统一保存台账、统一 reload 一次 dnsmasq。"""
    if not req.worker_ids:
        raise HTTPException(400, "worker_ids must not be empty")

    client_ip = client_host(request)
    succeeded: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    removed_hostnames: list[str] = []

    # 网络步骤（吊销推送、删 target）在事务外逐项完成；Agent 超时不占 SQLite 写锁
    for raw_id in req.worker_ids:
        worker_id = canonical_id(raw_id)
        record_ = workers_repo.get(worker_id)
        if not record_:
            failed.append({"worker_id": worker_id, "error": f"worker not found: {worker_id}"})
            continue

        record("delete_worker", "started", worker_id=worker_id, client=client_ip,
               delete_disk=req.delete_disk)
        try:
            # 吊销凭据推送（删盘前）：Agent 移除该 worker 的 hosts 登记并清缓存
            _push_credentials(worker_id, secret=None)
            if record_.get("cd"):
                _delete_target(record_["cd"], delete_file=False, ignore_missing=req.ignore_missing_target)
                record("agent.delete_cd", "ok", worker_id=worker_id,
                       agent=record_["cd"]["agent"], iqn=record_["cd"]["iqn"])
            for disk in worker_disks(record_):
                _delete_target(disk, delete_file=req.delete_disk, ignore_missing=req.ignore_missing_target)
                record("agent.delete_disk", "ok", worker_id=worker_id,
                       agent=disk["agent"], iqn=disk["iqn"], delete_file=req.delete_disk)
            pending.append({"worker_id": worker_id, "hostname": str(record_.get("hostname") or "")})
        except Exception as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            if isinstance(detail, dict):
                detail = detail.get("error") or str(detail)
            record("delete_worker", "failed", worker_id=worker_id,
                   client=client_ip, error=str(detail))
            failed.append({"worker_id": worker_id, "error": str(detail)})

    # 台账短事务：逐项解绑设备、清凭据、删 worker
    for item in pending:
        worker_id = item["worker_id"]
        try:
            with tx() as conn:
                if workers_repo.get(worker_id, conn) is None:
                    raise HTTPException(404, f"worker not found: {worker_id}")
                # 联动解绑设备（设备回池，不吊销）：解绑失败则该 worker 不删除
                devs = {"devices": devices_repo.load(conn)}
                unbound = _unbind_worker_devices(devs, worker_id)
                for mac in unbound:
                    devices_repo.upsert(devs["devices"][mac], conn)
                _forget_worker_credentials(worker_id)
                workers_repo.delete(worker_id, conn)
                record("workers.delete", "ok", worker_id=worker_id)
                for mac in unbound:
                    record("device.unbind", "ok", mac=mac, worker_id=worker_id,
                           reason="worker.delete", client=client_ip)
            if item["hostname"]:
                removed_hostnames.append(item["hostname"])
            record("delete_worker", "succeeded", worker_id=worker_id, client=client_ip)
            succeeded.append({"worker_id": worker_id, "hostname": item["hostname"]})
        except Exception as exc:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            if isinstance(detail, dict):
                detail = detail.get("error") or str(detail)
            record("delete_worker", "failed", worker_id=worker_id,
                   client=client_ip, error=str(detail))
            failed.append({"worker_id": worker_id, "error": str(detail)})

    for hostname in removed_hostnames:
        removed = dnsmasq.remove_hostname(hostname)
        record("dnsmasq.hosts.delete", "ok", hostname=hostname, removed=removed)

    return {"succeeded": succeeded, "failed": failed}
