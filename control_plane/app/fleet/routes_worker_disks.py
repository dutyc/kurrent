"""Worker 系统盘与默认启动端点：单盘/批量建删、默认盘切换（含菜单覆盖）。"""

import logging
import threading
from typing import Any

from fastapi import Depends, HTTPException, Query, Request

from .client import AgentAPIError, agent_error_detail
from ..auth.auth import authenticate, authorize_request
from ..core.models import BatchCreateWorkerDiskRequest, BatchDeleteWorkerDiskRequest, BatchDiskTarget, BatchSetDefaultBootRequest, CreateWorkerDiskRequest, DiskPlacementRequest, SetWorkerDefaultBootRequest
from .registry import registry as agents
from ..core.ops import record
from ..storage.tx import tx
from ..storage import workers as workers_repo
from ..core.utils import NQN_BASE_RE, add_worker_disk, build_disk_filename, build_nqn, canonical_id, canonical_os, canonical_os_tag, canonical_os_version, client_host, disk_source, find_disk_by_os_version, find_disk_by_tag, gen_os_tag, nqn_to_iqn, validate_disk, worker_disks
from .placement import PlacementError, resolve as resolve_placement
from ..auth.principal import PrincipalRouter

from .credentials import _host_nqn_for, _issue_credential, _push_credentials
from . import storage_resources as storage_svc
from .worker_state import MENU_ITEMS, _batch_default_decision, _delete_target, _enrich_worker, _match_disk, _remove_disk_from_record

log = logging.getLogger("control-plane")

# 同一 (worker, os, os_version) 的建盘在进程内串行：网络调用已移出写事务，
# 不加锁会让两个并发请求各建一个 target（后者落账冲突才补偿）。控制面单实例，
# 分条带锁避免按 key 无限增长；跨进程互斥不在本机制范围内。
_CREATE_LOCKS = tuple(threading.Lock() for _ in range(256))


def _create_lock(worker_id: str, os_name: str, os_version: str) -> threading.Lock:
    return _CREATE_LOCKS[hash((worker_id, os_name, os_version)) % len(_CREATE_LOCKS)]

router = PrincipalRouter(
    dependencies=[Depends(authenticate), Depends(authorize_request)],
    principal={"human", "automation"},
)


def _validated_base_nqn(agent, caps: dict[str, Any]) -> str:
    """节点自报的 base_nqn 直接进其他设备的引导脚本，按声明同款格式校验。"""
    base_nqn = str(caps.get("base_nqn") or "")
    if not NQN_BASE_RE.fullmatch(base_nqn):
        raise HTTPException(502, f"agent {agent.id} reports an invalid base_nqn")
    return base_nqn


def _discard_created_disk(client, iqn: str, worker_id: str, agent_id: str) -> None:
    """台账提交失配（并发建盘/登记消失）时回收刚建的 target，避免留下孤儿盘。"""
    if client is None or not iqn:
        return
    try:
        client.delete_lun(iqn, delete_file=True)
    except Exception as exc:
        log.warning("failed to discard orphan disk %s: %s", iqn, exc)
        record("agent.discard_disk", "failed", worker_id=worker_id,
               agent=agent_id, iqn=iqn, error=str(exc))
    else:
        record("agent.discard_disk", "ok", worker_id=worker_id,
               agent=agent_id, iqn=iqn)




def _nvmet_disk_resources(worker_id: str, agent, caps: dict[str, Any], *,
                          disk_nqn: str, disk_filename: str, req) -> dict[str, Any]:
    """nvmet 系统盘通过节点资源能力声明 volume/subsystem/namespace/host/grant/port_link。"""
    base_nqn = _validated_base_nqn(agent, caps)
    hostnqn = _host_nqn_for(base_nqn, worker_id)
    port_id = str((caps.get("port") or {}).get("port_id") or "")
    try:
        result = storage_svc.provision_system_disk(
            agent.id, worker_id, nqn=disk_nqn, volume_name=disk_filename,
            master=req.name if req.type == "master" else "",
            size=req.size if req.type != "master" else "",
            hostnqn=hostnqn, port_id=port_id,
        )
    except storage_svc.StorageError as exc:
        record("agent.create_disk", "failed", worker_id=worker_id, agent=agent.id,
               iqn=nqn_to_iqn(disk_nqn), error=exc.detail)
        raise HTTPException(exc.status_code, {"agent": agent.id, "error": exc.detail, "code": "storage_error"}) from None
    if result.get("status") != "ok":
        detail = result.get("error") or "nvmet resource provisioning failed"
        iqn = nqn_to_iqn(disk_nqn)
        try:
            cleanup = storage_svc.remove_system_disk_by_nqn(
                agent.id, disk_nqn, delete_file=True, volume_name=disk_filename)
            if cleanup.get("status") in ("ok", "skipped"):
                record("agent.discard_disk", "ok", worker_id=worker_id,
                       agent=agent.id, iqn=iqn)
            else:
                cleanup_err = (cleanup.get("error")
                               or f"delete resources failed: {cleanup.get('status')}")
                record("agent.discard_disk", "failed", worker_id=worker_id,
                       agent=agent.id, iqn=iqn, error=cleanup_err)
        except Exception as exc:
            log.warning("failed to discard nvmet disk resources %s: %s", iqn, exc)
            record("agent.discard_disk", "failed", worker_id=worker_id,
                   agent=agent.id, iqn=iqn, error=str(exc))
        record("agent.create_disk", "failed", worker_id=worker_id, agent=agent.id,
               iqn=iqn, error=detail)
        raise HTTPException(502, {"agent": agent.id, "error": detail, "code": "storage_error"})
    return {"backing": disk_filename, "hostnqn": hostnqn, "backend": "nvmet"}


def _discard_disk_resources(client, disk_result: dict[str, Any], disk_nqn: str,
                            iqn: str, worker_id: str, agent_id: str) -> None:
    if disk_result.get("backend") == "nvmet":
        try:
            res = storage_svc.remove_system_disk_by_nqn(
                agent_id, disk_nqn, delete_file=True,
                volume_name=str(disk_result.get("backing") or ""))
            if res.get("status") in ("ok", "skipped"):
                record("agent.discard_disk", "ok", worker_id=worker_id,
                       agent=agent_id, iqn=iqn)
            else:
                detail = res.get("error") or f"delete resources failed: {res.get('status')}"
                log.warning("failed to discard nvmet disk resources %s: %s", iqn, detail)
                record("agent.discard_disk", "failed", worker_id=worker_id,
                       agent=agent_id, iqn=iqn, error=detail)
        except Exception as exc:
            log.warning("failed to discard nvmet disk resources %s: %s", iqn, exc)
            record("agent.discard_disk", "failed", worker_id=worker_id,
                   agent=agent_id, iqn=iqn, error=str(exc))
        return
    _discard_created_disk(client, iqn, worker_id, agent_id)

@router.post("/workers/{worker_id}/luns/disk", status_code=201)
def create_worker_disk(worker_id: str, req: CreateWorkerDiskRequest, request: Request):
    """给指定 Worker 创建系统盘 LUN：传 master 走母盘克隆，传 size 建空白盘。
    os/os_version 为系统备注（人类理解用），同 (os, os_version) 至多一块；
    盘唯一标识 = os_tag（随机 12 hex），进盘 NQN/文件名（数据面）。
    首块盘自动设为默认启动盘（多盘时用 default-disk 端点切换）。"""
    worker_id = canonical_id(worker_id)
    os_name = canonical_os(req.os)
    os_version = canonical_os_version(req.os_version)
    with _create_lock(worker_id, os_name, os_version):
        return _create_worker_disk_locked(worker_id, os_name, os_version, req, request)


def _create_worker_disk_locked(worker_id: str, os_name: str, os_version: str,
                               req: CreateWorkerDiskRequest, request: Request):
    validate_disk(req.type, req.name, req.size)

    record_ = workers_repo.load().get(worker_id)
    if not record_:
        raise HTTPException(404, f"worker not found: {worker_id}")
    if find_disk_by_os_version(record_, os_name, os_version):
        label = f"{os_name} {os_version}".strip()
        raise HTTPException(409, f"worker already has a {label} system disk: {worker_id}")

    client_ip = client_host(request)
    record("worker.disk.create", "started", worker_id=worker_id, client=client_ip)

    disk_client = None
    disk_iqn = ""
    try:
        if req.disk_agent:
            disk_agent = agents.get(req.disk_agent)
            if not disk_agent.role_disk:
                raise HTTPException(400, f"agent {req.disk_agent} not configured for disk role")
            if not disk_agent.enabled:
                # enabled = 排空语义（只拦新增，不碰存量：已有盘照常服务/引导）
                raise HTTPException(409, f"agent {req.disk_agent} disabled: not accepting new disks")
            client = agents.client(disk_agent)
            try:
                client.healthz()
                disk_caps = client.capabilities()
            except Exception as exc:
                raise HTTPException(503, f"agent {req.disk_agent} not reachable: {exc}") from exc
        else:
            # 未点名节点 → 交给放置策略（候选须启用、磁盘角色、数据面就绪，且母盘在该节点本地存在）
            try:
                plan = resolve_placement(agents, [worker_id], disk_type=req.type, master=req.name)
            except PlacementError as exc:
                raise HTTPException(503, {"error": exc.detail, "excluded": exc.excluded}) from exc
            chosen = plan.candidates[plan.assignments[worker_id]]
            disk_agent, disk_caps = chosen.agent, chosen.caps

        # 盘标识权威 = NQN（NVMe-oF 首选）：build_nqn 生成盘 NQN（后缀带 os_tag，
        # 同系统多版本/多盘靠随机标识区分），IQN 由其派生（不参与定义）
        os_tag = gen_os_tag()
        disk_nqn = build_nqn(_validated_base_nqn(disk_agent, disk_caps), worker_id, f"{os_name}.{os_tag}")
        disk_iqn = nqn_to_iqn(disk_nqn)
        disk_filename = build_disk_filename(worker_id, os_name, os_tag)
        disk_client = agents.client(disk_agent)
        backend = disk_caps.get("backend", "")
        if backend == "nvmet":
            disk_result = _nvmet_disk_resources(
                worker_id, disk_agent, disk_caps, disk_nqn=disk_nqn,
                disk_filename=disk_filename, req=req)
        else:
            if req.type == "master":
                disk_result = disk_client.create_disk(disk_iqn, disk_filename, master=req.name)
            else:
                disk_result = disk_client.create_disk(disk_iqn, disk_filename, size=req.size)
        disk_record = {
            "agent": disk_agent.id,
            "nqn": disk_nqn,                              # NVMe-oF 数据面标识（权威）
            "iqn": nqn_to_iqn(disk_nqn),                  # iSCSI 数据面标识（由 NQN 派生）
            "filename": disk_filename,
            "backing": disk_result.get("backing"),
            "backend": backend,
            "hostnqn": disk_result.get("hostnqn", ""),
            "os": os_name,                                # 系统备注（人类理解用）
            "os_version": os_version,                     # 版本备注（'' = 无版本）
            "os_tag": os_tag,                             # 盘级随机标识（数据面唯一键）
            "remark": req.remark,                          # 盘备注（自由文本，可空）
            "source": disk_source(req.type, req.name, req.size),
        }
        record("agent.create_disk", "ok", worker_id=worker_id, agent=disk_agent.id, iqn=disk_record["iqn"])

        # 台账只做短事务：写锁不覆盖上面的网络步骤；提交前重查并发冲突
        try:
            with tx() as conn:
                current = workers_repo.load(conn).get(worker_id)
                if not current:
                    raise HTTPException(404, f"worker not found: {worker_id}")
                if find_disk_by_os_version(current, os_name, os_version):
                    label = f"{os_name} {os_version}".strip()
                    raise HTTPException(409, f"worker already has a {label} system disk: {worker_id}")
                add_worker_disk(current, disk_record)
                if current.get("state") == "registered":
                    current["state"] = "ready"
                workers_repo.upsert(worker_id, current, conn)
                record("workers.disk.write", "ok", worker_id=worker_id, iqn=disk_record["iqn"])
        except Exception:
            _discard_disk_resources(disk_client, disk_result, disk_nqn, disk_iqn, worker_id, disk_agent.id)
            raise

        record("worker.disk.create", "succeeded", worker_id=worker_id, client=client_ip)
        # 建盘即签发：nvmet 子系统与其认证密钥同时就位（已有密钥保留，不轮换）
        try:
            _issue_credential(worker_id, disk_caps.get("backend", ""))
            _push_credentials(worker_id)  # 新子系统须登记 hosts（有密钥即注入）
        except Exception as exc:
            log.warning("credential step failed after disk commit for %s: %s", worker_id, exc)
            record("credential.push", "failed", worker_id=worker_id, error=str(exc))
        return _enrich_worker(worker_id, workers_repo.get(worker_id) or record_)
    except HTTPException:
        raise  # 校验类错误（agent 角色/排空 4xx）原样透出，不落 500
    except AgentAPIError as exc:
        record("worker.disk.create", "failed", worker_id=worker_id, client=client_ip, error=exc.detail)
        raise HTTPException(exc.status_code, agent_error_detail(exc)) from exc
    except Exception as exc:
        record("worker.disk.create", "failed", worker_id=worker_id, client=client_ip, error=str(exc))
        raise HTTPException(500, str(exc)) from exc


def _resolve_batch_targets(
    req: BatchCreateWorkerDiskRequest,
) -> tuple[list[BatchDiskTarget], list[dict[str, str]], dict[str, tuple[Any, dict[str, Any]]]]:
    """把请求解析成逐项 (worker_id, agent)。返回 (targets, warnings, 已校验 agent 缓存)。

    targets 与 workers 是两种定位方式，二选一：targets 逐项点名（显式覆盖）；
    workers 交给放置策略展开。dry_run 与执行都走这里，保证「预览即执行」。
    """
    if req.targets and req.workers:
        raise HTTPException(400, "specify either targets or workers, not both")
    if req.targets:
        return list(req.targets), [], {}
    if not req.workers:
        raise HTTPException(400, "workers or targets must not be empty")

    placement_req = req.placement or DiskPlacementRequest()
    try:
        plan = resolve_placement(
            agents,
            req.workers,
            disk_type=req.type,
            master=req.name,
            candidates=placement_req.candidates or None,
            pins=placement_req.pins,
        )
    except PlacementError as exc:
        raise HTTPException(503, {"error": exc.detail, "excluded": exc.excluded}) from exc

    targets = [BatchDiskTarget(worker_id=w, agent=plan.assignments[w]) for w in req.workers]
    validated = {agent_id: (c.agent, c.caps) for agent_id, c in plan.candidates.items()}
    return targets, plan.warnings, validated


def _preview_batch_disks(
    targets: list[BatchDiskTarget],
    os_name: str,
    os_version: str,
    warnings: list[dict[str, str]],
) -> dict[str, Any]:
    """dry_run 计划：逐项给出将落到哪个节点、以及是建盘还是跳过（与执行同一套判定）。"""
    data = {"workers": workers_repo.load()}
    label = f"{os_name} {os_version}".strip()
    plan: list[dict[str, Any]] = []
    for target in targets:
        worker_id = canonical_id(target.worker_id)
        record_ = data["workers"].get(worker_id)
        if not record_:
            plan.append({"worker_id": worker_id, "agent": target.agent,
                         "action": "error", "reason": "worker not found"})
        elif find_disk_by_os_version(record_, os_name, os_version):
            plan.append({"worker_id": worker_id, "agent": target.agent,
                         "action": "skip", "reason": f"already has a {label} system disk"})
        else:
            plan.append({"worker_id": worker_id, "agent": target.agent, "action": "create"})
    return {"dry_run": True, "plan": plan, "warnings": warnings}


@router.post("/workers/luns/disk/batch")
def batch_create_worker_disks(req: BatchCreateWorkerDiskRequest, request: Request):
    """批量给多个 Worker 创建系统盘。定位方式二选一：targets 逐项点名存储节点，
    或 workers + placement 由控制面放置（候选筛选含母盘本地存在性，按现有盘数最少均摊；
    pins 逐项钉死）。dry_run=true 只返回计划不建盘。
    与单盘一致：master 走母盘克隆，empty 建空白盘；同一 (os, os_version) 至多一块，已存在则自动跳过（不算失败）。
    创建成功的 Worker 自动将 default_disk 设为本次新建盘（批量部署直接进入默认启动）。
    逐项独立执行，单项失败不影响其余；返回 succeeded / skipped / failed 汇总。"""
    os_name = canonical_os(req.os)
    os_version = canonical_os_version(req.os_version)
    validate_disk(req.type, req.name, req.size)
    targets, warnings, validated = _resolve_batch_targets(req)
    if req.dry_run:
        return _preview_batch_disks(targets, os_name, os_version, warnings)

    client_ip = client_host(request)
    succeeded: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for target in targets:
        worker_id = canonical_id(target.worker_id)
        # 预检、建盘与落账在同一 worker/os 锁内：并发请求不会各建一份再互相回滚
        with _create_lock(worker_id, os_name, os_version):
            record_ = workers_repo.load().get(worker_id)
            if not record_:
                failed.append({"worker_id": worker_id, "error": f"worker not found: {worker_id}"})
                continue
            if find_disk_by_os_version(record_, os_name, os_version):
                label = f"{os_name} {os_version}".strip()
                skipped.append({"worker_id": worker_id, "reason": f"already has a {label} system disk"})
                continue

            record("worker.disk.create", "started", worker_id=worker_id, client=client_ip)
            disk_client = None
            disk_iqn = ""
            backend = ""
            try:
                if target.agent in validated:
                    # 放置阶段已 healthz/capabilities：同一请求内复用，免去逐项重复探测
                    disk_agent, disk_caps = validated[target.agent]
                else:
                    try:
                        disk_agent = agents.get(target.agent)
                    except KeyError:
                        # agents.get 缺失抛 KeyError（不返回 None）：显式转清晰 404，避免落成 500 "'xxx'"
                        raise HTTPException(404, f"agent not found: {target.agent}") from None
                    if not disk_agent.role_disk:
                        raise HTTPException(400, f"agent {target.agent} not configured for disk role")
                    if not disk_agent.enabled:
                        # enabled = 排空语义（只拦新增，不碰存量）
                        raise HTTPException(409, f"agent {target.agent} disabled: not accepting new disks")
                    client = agents.client(disk_agent)
                    try:
                        client.healthz()
                        disk_caps = client.capabilities()
                    except Exception as exc:
                        raise HTTPException(503, f"agent {target.agent} not reachable: {exc}") from exc
                    validated[target.agent] = (disk_agent, disk_caps)

                # 盘标识权威 = NQN（NVMe-oF 首选）：build_nqn 生成盘 NQN（后缀带 os_tag），IQN 由其派生（不参与定义）
                os_tag = gen_os_tag()
                disk_nqn = build_nqn(_validated_base_nqn(disk_agent, disk_caps), worker_id, f"{os_name}.{os_tag}")
                disk_iqn = nqn_to_iqn(disk_nqn)
                disk_filename = build_disk_filename(worker_id, os_name, os_tag)
                disk_client = agents.client(disk_agent)
                backend = disk_caps.get("backend", "")
                if backend == "nvmet":
                    disk_result = _nvmet_disk_resources(
                        worker_id, disk_agent, disk_caps, disk_nqn=disk_nqn,
                        disk_filename=disk_filename, req=req)
                else:
                    if req.type == "master":
                        disk_result = disk_client.create_disk(disk_iqn, disk_filename, master=req.name)
                    else:
                        disk_result = disk_client.create_disk(disk_iqn, disk_filename, size=req.size)
                disk_record = {
                    "agent": disk_agent.id,
                    "nqn": disk_nqn,                              # NVMe-oF 数据面标识（权威）
                    "iqn": nqn_to_iqn(disk_nqn),                  # iSCSI 数据面标识（由 NQN 派生）
                    "filename": disk_filename,
                    "backing": disk_result.get("backing"),
                    "backend": backend,
                    "hostnqn": disk_result.get("hostnqn", ""),
                    "os": os_name,                                # 系统备注（人类理解用）
                    "os_version": os_version,                     # 版本备注（'' = 无版本）
                    "os_tag": os_tag,                             # 盘级随机标识（数据面唯一键）
                    "remark": req.remark,                          # 盘备注（自由文本，可空）
                    "source": disk_source(req.type, req.name, req.size),
                }
                record("agent.create_disk", "ok", worker_id=worker_id, agent=disk_agent.id, iqn=disk_record["iqn"])
                try:
                    with tx() as conn:
                        current = workers_repo.load(conn).get(worker_id)
                        if not current:
                            raise HTTPException(404, f"worker not found: {worker_id}")
                        if find_disk_by_os_version(current, os_name, os_version):
                            label = f"{os_name} {os_version}".strip()
                            raise HTTPException(409, f"worker already has a {label} system disk: {worker_id}")
                        add_worker_disk(current, disk_record)
                        if current.get("state") == "registered":
                            current["state"] = "ready"
                        # 批量部署约定：创建成功即设为默认启动盘（单盘接口在首块盘时同样自动设置）
                        current["default_disk"] = os_tag
                        workers_repo.upsert(worker_id, current, conn)
                        record("workers.disk.write", "ok", worker_id=worker_id, iqn=disk_record["iqn"])
                        record(
                            "worker.boot.set",
                            "ok",
                            worker_id=worker_id,
                            client=client_ip,
                            changes=f"default_disk:{os_tag}",
                        )
                except Exception:
                    _discard_disk_resources(disk_client, disk_result, disk_nqn, disk_iqn, worker_id, disk_agent.id)
                    raise
                backend = disk_caps.get("backend", "")
            except Exception as exc:
                detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
                if isinstance(detail, dict):
                    detail = detail.get("error") or str(detail)
                record("worker.disk.create", "failed", worker_id=worker_id, client=client_ip, error=str(detail))
                failed.append({"worker_id": worker_id, "agent": target.agent, "error": str(detail)})
                continue

            record("worker.disk.create", "succeeded", worker_id=worker_id, client=client_ip)
            succeeded.append({"worker_id": worker_id, "agent": disk_agent.id, "iqn": disk_record["iqn"]})

        # 建盘即签发：批量 N 台 = N 份密钥一次到位，无需逐台手工设置
        try:
            _issue_credential(worker_id, backend)
            _push_credentials(worker_id)  # 批量建盘后同步 hosts 登记
        except Exception as exc:
            record("credential.push", "failed", worker_id=worker_id, error=str(exc))

    return {"succeeded": succeeded, "skipped": skipped, "failed": failed}


@router.delete("/workers/{worker_id}/luns/disk/{os_tag}")
def delete_worker_disk(
    worker_id: str,
    os_tag: str,
    request: Request,
    delete_file: bool = Query(False, description="Delete the disk backing .img as well."),
    ignore_missing_target: bool = Query(False, description="Ignore 404 from Agent while deleting the target."),
):
    """删除 Worker 的单个系统盘（按盘标识 os_tag 定位）：可保留或删除 .img 文件；
    被删盘若是默认启动，清除 default_disk（menu_default 是显式覆盖，保留不动）；若只剩一块盘，
    它成为默认启动盘；无盘时状态回退 registered。"""
    worker_id = canonical_id(worker_id)
    os_tag = canonical_os_tag(os_tag)
    record_ = workers_repo.load().get(worker_id)
    if not record_:
        raise HTTPException(404, f"worker not found: {worker_id}")
    disk = find_disk_by_tag(record_, os_tag)
    if not disk:
        raise HTTPException(404, f"worker {worker_id} has no system disk with os_tag {os_tag}")
    os_name = str(disk.get("os", ""))

    client_ip = client_host(request)
    record("worker.disk.delete", "started", worker_id=worker_id, client=client_ip, os=os_name, os_tag=os_tag)

    try:
        _delete_target(disk, delete_file=delete_file, ignore_missing=ignore_missing_target)
        record("agent.delete_disk", "ok", worker_id=worker_id, agent=disk.get("agent"),
               iqn=disk.get("iqn"), delete_file=delete_file)
        # 台账只做短事务：Agent 调用已在写锁之外完成
        with tx() as conn:
            current = workers_repo.load(conn).get(worker_id)
            if not current:
                raise HTTPException(404, f"worker not found: {worker_id}")
            current_disk = find_disk_by_tag(current, os_tag)
            if not current_disk:
                raise HTTPException(404, f"worker {worker_id} has no system disk with os_tag {os_tag}")
            _remove_disk_from_record(current, current_disk)
            workers_repo.upsert(worker_id, current, conn)
            record("workers.disk.delete", "ok", worker_id=worker_id, os=os_name, os_tag=os_tag)
        record("worker.disk.delete", "succeeded", worker_id=worker_id, client=client_ip)
        _push_credentials(worker_id)  # 盘已删：同步移除 Agent 侧 hosts 登记
        return _enrich_worker(worker_id, current)
    except AgentAPIError as exc:
        record("worker.disk.delete", "failed", worker_id=worker_id, client=client_ip, error=exc.detail)
        raise HTTPException(exc.status_code, agent_error_detail(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        record("worker.disk.delete", "failed", worker_id=worker_id, client=client_ip, error=str(exc))
        raise HTTPException(500, str(exc)) from exc


@router.post("/workers/luns/disk/batch-delete")
def batch_delete_worker_disks(req: BatchDeleteWorkerDiskRequest, request: Request):
    """批量删除系统盘：targets 逐项点名 或 workers（删除这些 Worker 的全部盘）二选一。
    dry_run=true 只返回计划不删盘；delete_file/ignore_missing_target 与单删一致。
    逐项独立执行，返回 succeeded/skipped/failed 汇总（盘或 worker 已不存在按 skipped）。"""
    if req.targets and req.workers:
        raise HTTPException(400, "specify either targets or workers, not both")
    if not req.targets and not req.workers:
        raise HTTPException(400, "targets or workers must not be empty")

    data = {"workers": workers_repo.load()}
    items: list[tuple[str, str]] = []
    worker_missing: list[dict[str, Any]] = []
    if req.targets:
        items = [(canonical_id(t.worker_id), canonical_os_tag(t.os_tag)) for t in req.targets]
    else:
        for w in req.workers:
            wid = canonical_id(w)
            record_ = data["workers"].get(wid)
            if not record_:
                worker_missing.append({"worker_id": wid, "os_tag": None, "reason": "worker not found"})
                continue
            for d in worker_disks(record_):
                if d.get("os_tag"):
                    items.append((wid, str(d["os_tag"])))

    if req.dry_run:
        plan: list[dict[str, Any]] = []
        for wid, tag in items:
            record_ = data["workers"].get(wid)
            if not record_:
                action, reason = "error", "worker not found"
            elif not find_disk_by_tag(record_, tag):
                action, reason = "skip", "no such disk"
            else:
                action, reason = "delete", ""
            plan.append({"worker_id": wid, "os_tag": tag, "action": action, "reason": reason})
        plan += [{"worker_id": m["worker_id"], "os_tag": None,
                  "action": "error", "reason": m["reason"]} for m in worker_missing]
        return {"dry_run": True, "plan": plan}

    client_ip = client_host(request)
    succeeded: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = list(worker_missing)
    failed: list[dict[str, Any]] = []
    touched: set[str] = set()
    snapshot = workers_repo.load()
    pending: list[dict[str, Any]] = []

    for wid, tag in items:
        record_ = snapshot.get(wid)
        if not record_:
            skipped.append({"worker_id": wid, "os_tag": tag, "reason": f"worker not found: {wid}"})
            continue
        disk = find_disk_by_tag(record_, tag)
        if not disk:
            skipped.append({"worker_id": wid, "os_tag": tag,
                            "reason": f"worker {wid} has no system disk with os_tag {tag}"})
            continue
        try:
            _delete_target(disk, delete_file=req.delete_file,
                           ignore_missing=req.ignore_missing_target)
        except AgentAPIError as exc:
            failed.append({"worker_id": wid, "os_tag": tag, "error": exc.detail})
            continue
        except Exception as exc:
            failed.append({"worker_id": wid, "os_tag": tag, "error": str(exc)})
            continue
        record("agent.delete_disk", "ok", worker_id=wid, agent=disk.get("agent"),
               iqn=disk.get("iqn"), delete_file=req.delete_file)
        pending.append({"worker_id": wid, "os_tag": tag, "disk": disk})

    # 台账短事务：Agent 删除已在写锁外逐项完成
    for item in pending:
        wid, tag = item["worker_id"], item["os_tag"]
        try:
            with tx() as conn:
                current = workers_repo.load(conn).get(wid)
                if not current:
                    raise HTTPException(404, f"worker not found: {wid}")
                current_disk = find_disk_by_tag(current, tag)
                if not current_disk:
                    raise HTTPException(
                        404, f"worker {wid} has no system disk with os_tag {tag}")
                os_name = _remove_disk_from_record(current, current_disk)
                workers_repo.upsert(wid, current, conn)
                record("workers.disk.delete", "ok", worker_id=wid, os=os_name, os_tag=tag)
        except HTTPException as exc:
            skipped.append({"worker_id": wid, "os_tag": tag, "reason": str(exc.detail)})
            continue
        except Exception as exc:
            failed.append({"worker_id": wid, "os_tag": tag, "error": str(exc)})
            continue
        record("worker.disk.delete", "batch", worker_id=wid, os_tag=tag, client=client_ip)
        touched.add(wid)
        succeeded.append({"worker_id": wid, "os_tag": tag, "os": os_name})
    for wid in touched:
        _push_credentials(wid)
    record("workers.disk.delete.batch", "ok", succeeded=len(succeeded),
           skipped=len(skipped), failed=len(failed), client=client_ip)
    return {"succeeded": succeeded, "skipped": skipped, "failed": failed}


@router.put("/workers/{worker_id}/default-disk")
def set_worker_default_boot(worker_id: str, req: SetWorkerDefaultBootRequest, request: Request):
    """设置 Worker 默认启动配置：disk=默认启动盘（os_tag，须为已挂系统盘）；
    menu_default/menu_timeout=菜单项覆盖；传 null 清除对应项。
    推导链：boot.menu_default（显式覆盖，优先）> default_disk > reboot。"""
    worker_id = canonical_id(worker_id)
    fields = req.model_fields_set
    if not (fields & {"disk", "menu_default", "menu_timeout"}):
        raise HTTPException(400, "need at least one of disk / menu_default / menu_timeout")

    with tx() as conn:
        data = {"workers": workers_repo.load(conn)}
        record_ = data["workers"].get(worker_id)
        if not record_:
            raise HTTPException(404, f"worker not found: {worker_id}")

        # 先全部校验，再统一应用，保证原子性
        new_default_disk: str | None = None
        clear_default_disk = False
        if "disk" in fields:
            if req.disk is None or req.disk == "":
                clear_default_disk = True
            else:
                os_tag = canonical_os_tag(req.disk)
                disk = find_disk_by_tag(record_, os_tag)
                if not disk:
                    existing = ", ".join(d.get("os_tag", "?") for d in worker_disks(record_)) or "none"
                    raise HTTPException(
                        400,
                        f"worker has no system disk with os_tag {os_tag} (worker disks: {existing})",
                    )
                new_default_disk = os_tag

        new_menu_default: str | None = None
        clear_menu_default = False
        if "menu_default" in fields:
            if req.menu_default is None or req.menu_default == "":
                clear_menu_default = True
            else:
                menu_default = req.menu_default.strip().lower()
                if menu_default not in MENU_ITEMS:
                    raise HTTPException(
                        400, f"menu_default must be one of {sorted(MENU_ITEMS)}: {req.menu_default}"
                    )
                new_menu_default = menu_default

        new_menu_timeout: int | None = None
        clear_menu_timeout = False
        if "menu_timeout" in fields:
            if req.menu_timeout is None:
                clear_menu_timeout = True
            elif req.menu_timeout < 0:
                raise HTTPException(400, f"menu_timeout must be >= 0: {req.menu_timeout}")
            else:
                new_menu_timeout = req.menu_timeout

        changes: list[str] = []
        if clear_default_disk:
            record_.pop("default_disk", None)
            changes.append("default_disk:cleared")
        elif new_default_disk:
            record_["default_disk"] = new_default_disk
            changes.append(f"default_disk:{new_default_disk}")

        boot = record_.setdefault("boot", {})
        if clear_menu_default:
            boot.pop("menu_default", None)
            changes.append("menu_default:cleared")
        elif new_menu_default:
            boot["menu_default"] = new_menu_default
            changes.append(f"menu_default:{new_menu_default}")
        if clear_menu_timeout:
            boot.pop("menu_timeout", None)
            changes.append("menu_timeout:cleared")
        elif new_menu_timeout is not None:
            boot["menu_timeout"] = new_menu_timeout
            changes.append(f"menu_timeout:{new_menu_timeout}")
        if not boot:
            record_.pop("boot", None)

        workers_repo.upsert(worker_id, record_, conn)
        record(
            "worker.boot.set",
            "ok",
            worker_id=worker_id,
            client=client_host(request),
            changes=",".join(changes),
        )
        return _enrich_worker(worker_id, record_)


@router.put("/workers/default-disk/batch")
def batch_set_default_disk(req: BatchSetDefaultBootRequest, request: Request):
    """批量设默认启动盘：targets 逐项 (worker_id, os_tag) 或 workers + 按 os[/os_version] 匹配 二选一。
    只改 default_disk（菜单覆盖不在批量范围）。dry_run=true 只返回计划。
    逐项独立执行，返回 succeeded/skipped/failed 汇总（已是默认按 skipped，匹配失败/盘不存在按 failed）。"""
    if req.targets and req.workers:
        raise HTTPException(400, "specify either targets or workers, not both")
    if not req.targets and not req.workers:
        raise HTTPException(400, "targets or workers must not be empty")

    os_name = canonical_os(req.os) if req.workers else ""
    os_version = canonical_os_version(req.os_version) if req.workers else ""
    data = {"workers": workers_repo.load()}

    items: list[dict[str, Any]] = []
    if req.targets:
        for t in req.targets:
            items.append({"worker_id": canonical_id(t.worker_id),
                          "os_tag": canonical_os_tag(t.os_tag), "error": ""})
    else:
        for w in req.workers:
            wid = canonical_id(w)
            record_ = data["workers"].get(wid)
            if not record_:
                items.append({"worker_id": wid, "os_tag": None, "error": "worker not found"})
                continue
            disk, err = _match_disk(record_, os_name, os_version)
            items.append({"worker_id": wid,
                          "os_tag": str(disk["os_tag"]) if disk else None, "error": err})

    if req.dry_run:
        plan = []
        for it in items:
            action, reason = _batch_default_decision(
                data, it["worker_id"], it.get("os_tag"), error=it.get("error", ""))
            plan.append({"worker_id": it["worker_id"], "os_tag": it.get("os_tag"),
                         "action": {"set": "set", "skipped": "skip", "failed": "error"}[action],
                         "reason": reason})
        return {"dry_run": True, "plan": plan}

    client_ip = client_host(request)
    succeeded: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    with tx() as conn:
        data = {"workers": workers_repo.load(conn)}
        for it in items:
            wid, tag = it["worker_id"], it.get("os_tag")
            action, reason = _batch_default_decision(data, wid, tag, error=it.get("error", ""))
            if action == "failed":
                failed.append({"worker_id": wid, "os_tag": tag, "error": reason})
                continue
            if action == "skipped":
                skipped.append({"worker_id": wid, "os_tag": tag, "reason": reason})
                continue
            data["workers"][wid]["default_disk"] = tag
            workers_repo.upsert(wid, data["workers"][wid], conn)
            record("worker.boot.set", "batch", worker_id=wid, client=client_ip,
                   changes=f"default_disk:{tag}")
            succeeded.append({"worker_id": wid, "os_tag": tag})
    record("workers.default_disk.batch", "ok", succeeded=len(succeeded),
           skipped=len(skipped), failed=len(failed), client=client_ip)
    return {"succeeded": succeeded, "skipped": skipped, "failed": failed}
