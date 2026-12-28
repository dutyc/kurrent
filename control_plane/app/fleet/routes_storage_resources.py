"""存储节点 NVMe-oF 资源 HTTP 接口（挂在现有 /agents/{agent_id} 下）。

读允许已认证用户；写要求 admin（authorize_request）；系统托管资源的配置修改由
领域服务返回 409，恢复动作（retry/kick）对 admin 开放。所有变更生成 operation_id
并记录分阶段操作审计。
"""

from typing import Literal

from fastapi import Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ..auth.auth import authenticate, authorize_request
from ..auth.principal import PrincipalRouter
from ..storage import operations as operations_store
from . import storage_resources as svc
from .credentials import _generate_dhhc1

router = PrincipalRouter(
    dependencies=[Depends(authenticate), Depends(authorize_request)],
    principal={"human", "automation"},
    prefix="/agents",
    tags=["agents"],
)


class VolumeReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    size: str = ""
    master: str = ""


class PortReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    port_id: str
    trsvcid: str
    traddr: str = ""
    adrfam: str = "ipv4"


class SubsystemReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nqn: str


class NamespaceReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nsid: int
    volume: str


class HostReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hostnqn: str
    secret: str = ""
    generate_secret: bool = False
    credential_source: str = "local"


class SecretReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    secret: str = Field(min_length=1)


class AdoptReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str
    id: str
    secret: str = ""
    credential_source: str = "local"


def _run(fn):
    try:
        return fn()
    except svc.StorageError as exc:
        from fastapi import HTTPException
        raise HTTPException(exc.status_code, exc.detail) from None


@router.get("/{agent_id}/nvmeof")
def get_nvmeof(agent_id: str, request: Request):
    identity = getattr(request.state, "identity", None)
    can_write = bool(identity and identity.is_admin)
    return _run(lambda: svc.topology_view(agent_id, can_write=can_write))


@router.post("/{agent_id}/nvmeof/retry")
def retry_nvmeof(agent_id: str):
    return _run(lambda: svc.retry_node(agent_id))


@router.post("/{agent_id}/nvmeof/adopt", status_code=201)
def adopt_nvmeof_resource(agent_id: str, req: AdoptReq):
    return _run(lambda: svc.adopt_resource(
        agent_id, req.kind, req.id, secret=req.secret,
        credential_source=req.credential_source))


@router.post("/{agent_id}/nvmeof/discard")
def discard_nvmeof_resource(agent_id: str, req: AdoptReq):
    return _run(lambda: svc.discard_foreign_resource(agent_id, req.kind, req.id))


@router.get("/{agent_id}/nvmeof/operations")
def get_nvmeof_operations(
        agent_id: str, since: int = 0, limit: int = Query(200, ge=0),
        order: Literal["asc", "desc"] = "desc",
        operation_id: str | None = None, resource_kind: str | None = None,
        resource_id: str | None = None, actor: str | None = None,
        status: str | None = None, op: str | None = None,
        q: str | None = None,
        before: int | None = Query(None, ge=0)):
    return _run(lambda: operations_store.read(
        since=since, limit=limit, desc=order == "desc", agent_id=agent_id,
        operation_id=operation_id, resource_kind=resource_kind,
        resource_id=resource_id, actor=actor, status=status, op=op,
        before=before, q=q))


@router.post("/{agent_id}/nvmeof/volumes", status_code=201)
def create_volume(agent_id: str, req: VolumeReq):
    return _run(lambda: svc.create_resource(
        agent_id, "volume",
        {"name": req.name, "size": req.size, "master": req.master}))


@router.delete("/{agent_id}/nvmeof/volumes/{name}")
def delete_volume(agent_id: str, name: str):
    return _run(lambda: svc.delete_resource(agent_id, "volume", name))


@router.post("/{agent_id}/nvmeof/ports", status_code=201)
def create_port(agent_id: str, req: PortReq):
    spec = {"port_id": req.port_id, "trsvcid": req.trsvcid,
            "adrfam": req.adrfam}
    if req.traddr:
        spec["traddr"] = req.traddr
    return _run(lambda: svc.create_resource(agent_id, "port", spec))


@router.delete("/{agent_id}/nvmeof/ports/{port_id}")
def delete_port(agent_id: str, port_id: str):
    return _run(lambda: svc.delete_resource(agent_id, "port", port_id))


@router.post("/{agent_id}/nvmeof/subsystems", status_code=201)
def create_subsystem(agent_id: str, req: SubsystemReq):
    return _run(lambda: svc.create_resource(agent_id, "subsystem", {"nqn": req.nqn}))


@router.delete("/{agent_id}/nvmeof/subsystems/{nqn}")
def delete_subsystem(agent_id: str, nqn: str):
    return _run(lambda: svc.delete_resource(agent_id, "subsystem", nqn))


@router.post("/{agent_id}/nvmeof/subsystems/{nqn}/namespaces", status_code=201)
def create_namespace(agent_id: str, nqn: str, req: NamespaceReq):
    return _run(lambda: svc.create_resource(
        agent_id, "namespace",
        {"nqn": nqn, "nsid": req.nsid, "volume": req.volume}))


@router.delete("/{agent_id}/nvmeof/subsystems/{nqn}/namespaces/{nsid}")
def delete_namespace(agent_id: str, nqn: str, nsid: int):
    return _run(lambda: svc.delete_resource(agent_id, "namespace", f"{nqn}/{nsid}"))


@router.post("/{agent_id}/nvmeof/hosts", status_code=201)
def create_host(agent_id: str, req: HostReq):
    if req.secret and req.generate_secret:
        raise HTTPException(400, "secret and generate_secret are mutually exclusive")
    if req.generate_secret and req.credential_source != "local":
        raise HTTPException(400, "generate_secret requires credential_source=local")
    secret = req.secret
    if req.generate_secret:
        secret = _generate_dhhc1()
    if req.credential_source == "local" and not secret:
        raise HTTPException(400, "secret or generate_secret is required for local hosts")
    return _run(lambda: svc.create_resource(agent_id, "host", {
        "hostnqn": req.hostnqn, "secret": secret,
        "credential_source": req.credential_source,
    }))


@router.put("/{agent_id}/nvmeof/hosts/{hostnqn}/credential")
def set_host_credential(agent_id: str, hostnqn: str, req: SecretReq):
    return _run(lambda: svc.update_host_credential(agent_id, hostnqn, req.secret))


@router.post("/{agent_id}/nvmeof/hosts/{hostnqn}/credential/generate")
def generate_host_credential(agent_id: str, hostnqn: str):
    return _run(lambda: svc.generate_host_credential(agent_id, hostnqn))


@router.delete("/{agent_id}/nvmeof/hosts/{hostnqn}")
def delete_host(agent_id: str, hostnqn: str):
    return _run(lambda: svc.delete_resource(agent_id, "host", hostnqn))


@router.put("/{agent_id}/nvmeof/subsystems/{nqn}/hosts/{hostnqn}")
def grant_host(agent_id: str, nqn: str, hostnqn: str):
    return _run(lambda: svc.create_resource(
        agent_id, "grant", {"nqn": nqn, "hostnqn": hostnqn}))


@router.delete("/{agent_id}/nvmeof/subsystems/{nqn}/hosts/{hostnqn}")
def revoke_host(agent_id: str, nqn: str, hostnqn: str):
    return _run(lambda: svc.delete_resource(agent_id, "grant", f"{nqn}/{hostnqn}"))


@router.put("/{agent_id}/nvmeof/ports/{port_id}/subsystems/{nqn}")
def attach_port_link(agent_id: str, port_id: str, nqn: str):
    return _run(lambda: svc.create_resource(
        agent_id, "port_link", {"port_id": port_id, "nqn": nqn}))


@router.delete("/{agent_id}/nvmeof/ports/{port_id}/subsystems/{nqn}")
def detach_port_link(agent_id: str, port_id: str, nqn: str):
    return _run(lambda: svc.delete_resource(
        agent_id, "port_link", f"{port_id}/{nqn}"))


@router.post("/{agent_id}/nvmeof/subsystems/{nqn}/kick")
def kick_subsystem(agent_id: str, nqn: str):
    return _run(lambda: svc.kick_subsystem(agent_id, nqn))
