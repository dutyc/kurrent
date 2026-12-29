"""存储节点 NVMe-oF 资源服务：期望状态、归属、协调、实际状态投影与操作审计。

控制面是期望状态与归属的唯一权威；Agent 以带 revision 的完整快照幂等收敛。
单实例控制面使用进程内 per-agent 锁串行协调，不引入 lease/HA。
"""

import datetime as _dt
import ipaddress
import logging
import os
import re
import threading
import time
import uuid

from fastapi import HTTPException

from ..core import ops as core_ops
from ..storage import credentials as credentials_repo
from ..storage import storage_resources as repo
from ..storage import tx as tx_mod
from ..storage import workers as workers_repo
from . import client as agent_client_mod
from . import registry as agent_registry
from . import storage_policy
from .credentials import _derive_tls_psk, _generate_dhhc1, _issue_credential, _secret_hash, _validate_dhhc1

log = logging.getLogger("control-plane")

_NQN_RE = re.compile(r"^nqn\.[0-9]{4}-[0-9]{2}\.[a-z0-9][a-z0-9.-]*(:[a-z0-9._:-]+)?$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._:-]{0,254}$")
_PORT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

BACKOFF_BASE_SECONDS = 15
BACKOFF_MAX_SECONDS = 300

_locks_guard = threading.Lock()
_node_locks: dict[str, threading.Lock] = {}


class StorageError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _node_lock(agent_id: str) -> threading.Lock:
    with _locks_guard:
        return _node_locks.setdefault(agent_id, threading.Lock())


def new_operation_id() -> str:
    return uuid.uuid4().hex


def _nqn(value: str, field: str = "nqn") -> str:
    v = (value or "").strip().lower()
    if (not _NQN_RE.fullmatch(v) or len(v) > 300 or ".." in v
            or v.endswith(":") or "::" in v):
        raise StorageError(400, f"invalid {field}")
    return v


def _name(value: str, field: str) -> str:
    v = (value or "").strip()
    if not _NAME_RE.fullmatch(v) or ".." in v:
        raise StorageError(400, f"invalid {field}")
    return v


def _port_id(value: str) -> str:
    v = (value or "").strip()
    if not _PORT_RE.fullmatch(v) or v in (".", ".."):
        raise StorageError(400, "invalid port_id")
    return v


def _volume_name(value: str, field: str = "volume name") -> str:
    v = _name(value, field)
    if "_tpl_" in v.lower():
        raise StorageError(400, "volume name must not target a master image")
    return v


def _nsid(value) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise StorageError(400, "invalid nsid") from None
    if v < 1 or v > 0xFFFFFFFF:
        raise StorageError(400, "invalid nsid")
    return v


def _rid(kind: str, spec: dict) -> str:
    if kind == "volume":
        return spec["name"]
    if kind == "port":
        return spec["port_id"]
    if kind == "subsystem":
        return spec["nqn"]
    if kind == "namespace":
        return f"{spec['nqn']}/{spec['nsid']}"
    if kind == "host":
        return spec["hostnqn"]
    if kind == "grant":
        return f"{spec['nqn']}/{spec['hostnqn']}"
    if kind == "port_link":
        return f"{spec['port_id']}/{spec['nqn']}"
    raise StorageError(400, f"unknown resource kind: {kind}")


def _canonical_rid(kind: str, rid: str) -> str:
    if kind == "volume":
        return _volume_name(rid, "volume name")
    if kind == "port":
        return _port_id(rid)
    if kind == "subsystem":
        return _nqn(rid, "subsystem nqn")
    if kind == "host":
        return _nqn(rid, "hostnqn")
    if kind == "namespace":
        nqn, sep, nsid = rid.rpartition("/")
        if not sep:
            raise StorageError(400, "invalid namespace id")
        return f"{_nqn(nqn, 'subsystem nqn')}/{_nsid(nsid)}"
    if kind == "grant":
        nqn, sep, hostnqn = rid.rpartition("/")
        if not sep:
            raise StorageError(400, "invalid grant id")
        return f"{_nqn(nqn, 'subsystem nqn')}/{_nqn(hostnqn, 'hostnqn')}"
    if kind == "port_link":
        pid, sep, nqn = rid.partition("/")
        if not sep:
            raise StorageError(400, "invalid port_link id")
        return f"{_port_id(pid)}/{_nqn(nqn, 'subsystem nqn')}"
    raise StorageError(400, f"unknown resource kind: {kind}")


def _owner_label(owner_kind: str, owner_ref: str) -> str:
    return "operator" if owner_kind == "operator" else f"{owner_kind}:{owner_ref}"


def _public_spec(kind: str, spec: dict) -> dict:
    if kind == "host":
        return {
            "hostnqn": spec.get("hostnqn", ""),
            "credential_source": spec.get("credential_source", "local"),
        }
    return dict(spec)


def _record(op: str, status: str, *, operation_id: str, agent_id: str,
            resource_kind: str = "", resource_id: str = "", trigger: str = "api",
            chan: str | None = None, **extra) -> dict | None:
    return core_ops.record(
        op, status, operation_id=operation_id, agent_id=agent_id,
        resource_kind=resource_kind or None, resource_id=resource_id or None,
        trigger=trigger, **extra)


def _ensure_agent(agent_id: str):
    try:
        return agent_registry.registry.get(agent_id)
    except KeyError:
        raise StorageError(404, f"agent not found: {agent_id}") from None


def _default_port_id(agent_id: str) -> str:
    state = repo.get_node_state(agent_id)
    caps = ((state.get("observed") or {}).get("capabilities") or {}) if state else {}
    port = caps.get("port") or {}
    if port.get("port_id"):
        return str(port["port_id"])
    try:
        agent = _ensure_agent(agent_id)
        caps = agent_registry.registry.client(agent).capabilities()
        port_id = str((caps.get("port") or {}).get("port_id") or "")
        if port_id:
            return port_id
    except Exception:
        pass
    return ""


def _validate_spec(agent_id: str, kind: str, spec: dict, *,
                   owner_kind: str = "operator") -> tuple[str, dict]:
    spec = dict(spec or {})
    if kind == "volume":
        name = _volume_name(spec.get("name", ""), "volume name")
        size = str(spec.get("size") or "").strip()
        master = str(spec.get("master") or "").strip()
        if master:
            master = _name(master, "master name")
        if not size and not master:
            raise StorageError(400, "volume requires size or master")
        if size and master:
            raise StorageError(400, "volume accepts either size or master")
        if size and not re.fullmatch(r"[0-9]+(\.[0-9]+)?[KMGTkmgt]?", size):
            raise StorageError(400, "invalid volume size")
        clean = {"name": name, "size": size, "master": master}
    elif kind == "port":
        pid = _port_id(spec.get("port_id", ""))
        trsvcid = str(spec.get("trsvcid") or "").strip()
        if not trsvcid.isdigit() or not (1 <= int(trsvcid) <= 65535):
            raise StorageError(400, "invalid trsvcid")
        adrfam = str(spec.get("adrfam") or "ipv4").strip()
        if adrfam not in ("ipv4", "ipv6"):
            raise StorageError(400, "invalid adrfam")
        traddr = str(spec.get("traddr") or
                     ("0.0.0.0" if adrfam == "ipv4" else "::")).strip()
        if "%" in traddr:
            raise StorageError(400, "invalid traddr")
        try:
            addr = ipaddress.ip_address(traddr)
        except ValueError:
            raise StorageError(400, "invalid traddr") from None
        if addr.version == 6 and addr.ipv4_mapped is not None:
            raise StorageError(400, "invalid traddr")
        if (adrfam == "ipv4" and addr.version != 4) or (adrfam == "ipv6" and addr.version != 6):
            raise StorageError(400, "traddr does not match adrfam")
        traddr = str(addr)
        if owner_kind != "system":
            default_port = _default_port_id(agent_id)
            if not default_port:
                raise StorageError(409, "default data-plane port is not observable; "
                                        "refresh node state before managing ports")
            if pid == default_port:
                raise StorageError(409, "default data-plane port is protected")
        clean = {"port_id": pid, "trsvcid": trsvcid, "traddr": traddr,
                 "adrfam": adrfam, "trtype": "tcp", "tsas": "tls1.3"}
    elif kind == "subsystem":
        clean = {"nqn": _nqn(spec.get("nqn", ""), "subsystem nqn")}
    elif kind == "namespace":
        nqn = _nqn(spec.get("nqn", ""), "subsystem nqn")
        nsid = _nsid(spec.get("nsid"))
        volume = _volume_name(spec.get("volume", ""), "volume")
        clean = {"nqn": nqn, "nsid": nsid, "volume": volume}
    elif kind == "host":
        hostnqn = _nqn(spec.get("hostnqn", ""), "hostnqn")
        source = str(spec.get("credential_source") or "local")
        if not (source == "local" or re.fullmatch(r"worker:[a-zA-Z0-9._:-]+", source)):
            raise StorageError(400, "invalid credential_source")
        clean = {"hostnqn": hostnqn, "credential_source": source}
    elif kind == "grant":
        clean = {"nqn": _nqn(spec.get("nqn", ""), "subsystem nqn"),
                 "hostnqn": _nqn(spec.get("hostnqn", ""), "hostnqn")}
    elif kind == "port_link":
        clean = {"port_id": _port_id(spec.get("port_id", "")),
                 "nqn": _nqn(spec.get("nqn", ""), "subsystem nqn")}
    else:
        raise StorageError(400, f"unknown resource kind: {kind}")
    return _rid(kind, clean), clean


def _check_parent(agent_id: str, kind: str, spec: dict, owner_kind: str,
                  owner_ref: str, conn, default_port: str = "") -> None:
    """人工操作不得改挂到系统托管父对象下；引用对象必须存在且活跃。"""
    if kind in ("namespace", "grant", "port_link"):
        sub = repo.get_resource(agent_id, "subsystem", spec["nqn"], conn)
        if not sub or sub["deleted"]:
            raise StorageError(404, f"subsystem not found: {spec['nqn']}")
        if owner_kind == "operator" and sub["owner_kind"] != "operator":
            raise StorageError(409, f"subsystem {spec['nqn']} is system-managed")
    if kind == "namespace":
        vol = repo.get_resource(agent_id, "volume", spec["volume"], conn)
        if not vol or vol["deleted"]:
            raise StorageError(404, f"volume not found: {spec['volume']}")
        if owner_kind == "operator" and vol["owner_kind"] != "operator":
            raise StorageError(409, f"volume {spec['volume']} is system-managed")
    if kind == "grant":
        host = repo.get_resource(agent_id, "host", spec["hostnqn"], conn)
        if not host or host["deleted"]:
            raise StorageError(404, f"host not found: {spec['hostnqn']}")
        if owner_kind == "operator" and host["owner_kind"] != "operator":
            raise StorageError(409, f"host {spec['hostnqn']} is system-managed")
    if kind == "port_link":
        pid = spec["port_id"]
        if owner_kind == "operator" and not default_port:
            raise StorageError(409, "default data-plane port is not observable; "
                                    "refresh node state before managing ports")
        if pid != default_port:
            port = repo.get_resource(agent_id, "port", pid, conn)
            if not port or port["deleted"]:
                raise StorageError(404, f"port not found: {pid}")
            if owner_kind == "operator" and port["owner_kind"] != "operator":
                raise StorageError(409, f"port {pid} is system-managed")


def _check_owner(row: dict, internal_owner: tuple[str, str] | None) -> None:
    if row["owner_kind"] != "operator" and internal_owner is None:
        if row["owner_kind"] == "system":
            raise StorageError(
                409, f"resource is system-managed ({row['owner_ref']}); "
                     "change it through the owning Worker/system-disk workflow")


def _resource_view(row: dict, observed: dict, node: dict, steps: list[dict],
                   default_port: str = "") -> dict:
    kind, rid, spec = row["kind"], row["resource_id"], row["spec"]
    actual = _observed_for(observed, kind, rid, spec)
    failed = [s for s in steps if s.get("kind") == kind and s.get("id") == rid
              and s.get("status") == "failed"]
    if row["deleted"]:
        state = "deleting"
        err = failed[0].get("error", "") if failed else ""
    elif not node.get("reachable"):
        state, err = "stale", node.get("last_error", "")
    elif failed:
        state, err = "error", failed[0].get("error", "")
    elif actual is not None:
        state, err = "synced", ""
    else:
        state, err = "pending", node.get("last_error", "")
    view = {
        "kind": kind,
        "id": rid,
        "spec": _public_spec(kind, spec),
        "owner": _owner_label(row["owner_kind"], row["owner_ref"]),
        "owner_kind": row["owner_kind"],
        "owner_ref": row["owner_ref"],
        "generation": row["generation"],
        "deleted": row["deleted"],
        "state": state,
        "error": err,
        "actual": actual,
        "foreign": False,
        "desired": True,
    }
    if kind == "port":
        view["protected"] = bool(default_port and rid == default_port)
    if kind == "host":
        source = spec.get("credential_source", "local")
        view["credential_source"] = source
        if source.startswith("worker:"):
            wid = source.split(":", 1)[1]
            entry = credentials_repo.get(wid)
            if entry:
                view["credential_generation"] = entry.get("generation", 0)
            elif not row["deleted"] and node.get("reachable") and state != "error":
                view["state"] = "credential_missing"
                view["error"] = "worker credential is not issued or revoked"
        else:
            local = repo.get_host_credential(row["agent_id"], spec["hostnqn"])
            if local:
                view["credential_generation"] = local.get("generation", 0)
            elif not row["deleted"] and node.get("reachable") and state != "error":
                view["state"] = "credential_missing"
                view["error"] = "host credential is missing"
    return view


def _observed_for(observed: dict, kind: str, rid: str, spec: dict):
    if kind == "volume":
        for v in observed.get("volumes", []):
            if v.get("name") == spec.get("name"):
                return v
    elif kind == "port":
        for p in observed.get("ports", []):
            if p.get("port_id") == spec.get("port_id"):
                return p
    elif kind == "subsystem":
        for s in observed.get("subsystems", []):
            if s.get("nqn") == spec.get("nqn"):
                return s
    elif kind == "namespace":
        for s in observed.get("subsystems", []):
            if s.get("nqn") != spec.get("nqn"):
                continue
            for ns in s.get("namespaces", []):
                if int(ns.get("nsid", 0)) == int(spec.get("nsid", 0)):
                    return ns
    elif kind == "host":
        for h in observed.get("hosts", []):
            if h.get("hostnqn") == spec.get("hostnqn"):
                return h
        for s in observed.get("subsystems", []):
            for h in s.get("hosts", []):
                if h.get("hostnqn") == spec.get("hostnqn"):
                    return h
    elif kind == "grant":
        for s in observed.get("subsystems", []):
            if s.get("nqn") != spec.get("nqn"):
                continue
            for h in s.get("hosts", []):
                hn = h.get("hostnqn") if isinstance(h, dict) else str(h)
                if hn == spec.get("hostnqn"):
                    return h
    elif kind == "port_link":
        for p in observed.get("ports", []):
            if p.get("port_id") == spec.get("port_id") and \
                    spec.get("nqn") in (p.get("subsystems") or []):
                return {"port_id": p["port_id"], "nqn": spec["nqn"]}
    return None


def _foreign_spec(kind: str, rid: str, observed: dict, *,
                  secret: str = "", credential_source: str = "local") -> dict:
    rid = (rid or "").strip()
    if kind == "volume":
        actual = next((v for v in observed.get("volumes", []) if v.get("name") == rid), None)
        if not actual:
            raise StorageError(404, f"volume not found on node: {rid}")
        spec = {"name": rid, "size": str(int(actual.get("size") or 0)) or "0", "master": ""}
    elif kind == "port":
        actual = next((p for p in observed.get("ports", [])
                       if str(p.get("port_id") or "") == rid), None)
        if not actual:
            raise StorageError(404, f"port not found on node: {rid}")
        spec = {"port_id": rid, "trsvcid": str(actual.get("trsvcid") or ""),
                "traddr": str(actual.get("traddr") or ""),
                "adrfam": str(actual.get("adrfam") or "ipv4")}
    elif kind == "subsystem":
        if not any(s.get("nqn") == rid for s in observed.get("subsystems", [])):
            raise StorageError(404, f"subsystem not found on node: {rid}")
        spec = {"nqn": rid}
    elif kind == "namespace":
        nqn, _, nsid_raw = rid.rpartition("/")
        actual = None
        for s in observed.get("subsystems", []):
            if s.get("nqn") != nqn:
                continue
            for ns in s.get("namespaces", []):
                if str(ns.get("nsid")) == nsid_raw:
                    actual = ns
                    break
        if not actual:
            raise StorageError(404, f"namespace not found on node: {rid}")
        spec = {"nqn": nqn, "nsid": int(nsid_raw),
                "volume": str(actual.get("volume") or
                              os.path.basename(str(actual.get("device_path") or "")))}
    elif kind == "host":
        actual = next((h for h in observed.get("hosts", []) if h.get("hostnqn") == rid), None)
        if not actual:
            raise StorageError(404, f"host not found on node: {rid}")
        spec = {"hostnqn": rid, "credential_source": credential_source, "secret": secret}
    elif kind == "grant":
        nqn, _, hostnqn = rid.rpartition("/")
        found = any(s.get("nqn") == nqn and any(
            (h.get("hostnqn") if isinstance(h, dict) else str(h)) == hostnqn
            for h in s.get("hosts", [])) for s in observed.get("subsystems", []))
        if not found:
            raise StorageError(404, f"grant not found on node: {rid}")
        spec = {"nqn": nqn, "hostnqn": hostnqn}
    elif kind == "port_link":
        pid, _, nqn = rid.partition("/")
        found = any(
            (str(p.get("port_id")) == pid and nqn in (p.get("subsystems") or []))
            or (s.get("nqn") == nqn and pid in (s.get("ports") or []))
            for p in observed.get("ports", []) for s in observed.get("subsystems", []))
        if not found:
            raise StorageError(404, f"port_link not found on node: {rid}")
        spec = {"port_id": pid, "nqn": nqn}
    else:
        raise StorageError(400, f"unknown resource kind: {kind}")
    return spec


def _observed_or_refresh(agent_id: str) -> dict:
    try:
        refresh_node_state(agent_id)
    except StorageError:
        pass
    return (repo.get_node_state(agent_id) or {}).get("observed") or {}


def adopt_resource(agent_id: str, kind: str, rid: str, *,
                   secret: str = "", credential_source: str = "local",
                   operation_id: str | None = None,
                   trigger: str = "adopt") -> dict:
    """把节点上实际存在但无期望记录的 foreign 对象纳入操作员期望状态。"""
    _ensure_agent(agent_id)
    observed = _observed_or_refresh(agent_id)
    rid = (rid or "").strip()
    if kind == "host" and credential_source == "local" and not secret:
        raise StorageError(400, "adopting a host requires its DHHC-1 secret")
    spec = _foreign_spec(kind, rid, observed, secret=secret,
                         credential_source=credential_source)
    return create_resource(agent_id, kind, spec, owner_kind="operator",
                           owner_ref="", operation_id=operation_id,
                           trigger=trigger)


def discard_foreign_resource(agent_id: str, kind: str, rid: str, *,
                             operation_id: str | None = None,
                             trigger: str = "discard") -> dict:
    """对 foreign 实际对象写入删除墓碑并收敛，不先 adopt 为 desired 资源。"""
    _ensure_agent(agent_id)
    if kind not in ("volume", "port", "subsystem", "namespace", "host", "grant", "port_link"):
        raise StorageError(400, f"unknown resource kind: {kind}")
    observed = _observed_or_refresh(agent_id)
    rid = (rid or "").strip()
    spec = _foreign_spec(kind, rid, observed)
    rid, clean = _validate_spec(agent_id, kind, spec, owner_kind="operator")
    opid = operation_id or new_operation_id()
    with tx_mod.tx() as conn:
        existing = repo.get_resource(agent_id, kind, rid, conn)
        if existing:
            raise StorageError(409, f"resource is already managed: {rid}")
        repo.upsert_resource(agent_id, kind, rid, clean, owner_kind="operator",
                             owner_ref="", deleted=True, conn=conn)
        repo.bump_desired_revision(agent_id, conn)
        _record(f"storage.resource.discard.{kind}", "pending", operation_id=opid,
                agent_id=agent_id, resource_kind=kind, resource_id=rid,
                trigger=trigger,
                change={"before": _public_spec(kind, clean), "after": None})
    result = reconcile_node(agent_id, opid, trigger=trigger, allow_fail=True)
    status = _final_status(result)
    _record(f"storage.resource.discard.{kind}", status, operation_id=opid,
            agent_id=agent_id, resource_kind=kind, resource_id=rid,
            trigger=trigger, steps=result.get("steps", []),
            error=result.get("error", ""))
    return {"operation_id": opid, "status": status,
            "error": result.get("error", ""), "steps": result.get("steps", []),
            "resource_id": rid}


def topology_view(agent_id: str, *, can_write: bool = False) -> dict:
    _ensure_agent(agent_id)
    try:
        refresh_node_state(agent_id)
    except StorageError:
        pass
    node = repo.get_node_state(agent_id) or {}
    observed = node.get("observed") or {}
    executor = observed.get("executor") or {}
    last_result = executor.get("last_result") or {}
    steps = last_result.get("steps") or []
    rows = repo.list_resources(agent_id)
    desired_ids = {(r["kind"], r["resource_id"]) for r in rows}
    resources: dict[str, list] = {
        "volumes": [], "ports": [], "subsystems": [], "namespaces": [],
        "hosts": [], "grants": [], "port_links": [],
    }
    kind_key = {
        "volume": "volumes", "port": "ports", "subsystem": "subsystems",
        "namespace": "namespaces", "host": "hosts", "grant": "grants",
        "port_link": "port_links",
    }
    default_port = _default_port_id(agent_id)
    for row in rows:
        resources[kind_key[row["kind"]]].append(
            _resource_view(row, observed, node, steps, default_port=default_port))

    # 实际存在但无对应期望记录的对象：foreign（默认端口为系统内置，不作为 foreign）
    for v in observed.get("volumes", []):
        if ("volume", v.get("name", "")) not in desired_ids:
            resources["volumes"].append({
                "kind": "volume", "id": v.get("name", ""), "spec": {"name": v.get("name", "")},
                "owner": "foreign", "owner_kind": "foreign", "owner_ref": "",
                "generation": 0, "deleted": False, "state": "foreign",
                "error": "", "actual": v, "foreign": True, "desired": False,
            })
    for p in observed.get("ports", []):
        pid = str(p.get("port_id") or "")
        if ("port", pid) in desired_ids:
            continue
        protected = bool(p.get("protected") or (default_port and pid == default_port))
        resources["ports"].append({
            "kind": "port", "id": pid,
            "spec": {"port_id": pid, "trsvcid": p.get("trsvcid", ""),
                     "traddr": p.get("traddr", ""), "adrfam": p.get("adrfam", "")},
            "owner": "system" if protected else "foreign",
            "owner_kind": "system" if protected else "foreign", "owner_ref": "",
            "generation": 0, "deleted": False,
            "state": ("synced" if node.get("reachable") else "stale") if protected else "foreign",
            "error": "", "actual": p, "foreign": not protected,
            "desired": False, "protected": protected,
        })
    for s in observed.get("subsystems", []):
        nqn = s.get("nqn", "")
        if ("subsystem", nqn) not in desired_ids:
            resources["subsystems"].append({
                "kind": "subsystem", "id": nqn, "spec": {"nqn": nqn},
                "owner": "foreign", "owner_kind": "foreign", "owner_ref": "",
                "generation": 0, "deleted": False, "state": "foreign",
                "error": "", "actual": s, "foreign": True, "desired": False,
            })
        for ns in s.get("namespaces", []):
            nsid = int(ns.get("nsid", 0))
            rid = f"{nqn}/{nsid}"
            if ("namespace", rid) not in desired_ids:
                spec = {"nqn": nqn, "nsid": nsid,
                        "volume": ns.get("volume") or os.path.basename(
                            str(ns.get("device_path") or ""))}
                resources["namespaces"].append({
                    "kind": "namespace", "id": rid, "spec": spec,
                    "owner": "foreign", "owner_kind": "foreign", "owner_ref": "",
                    "generation": 0, "deleted": False, "state": "foreign",
                    "error": "", "actual": ns, "foreign": True, "desired": False,
                })
        for h in s.get("hosts", []):
            hn = h.get("hostnqn") if isinstance(h, dict) else str(h)
            rid = f"{nqn}/{hn}"
            if ("grant", rid) not in desired_ids:
                resources["grants"].append({
                    "kind": "grant", "id": rid,
                    "spec": {"nqn": nqn, "hostnqn": hn},
                    "owner": "foreign", "owner_kind": "foreign", "owner_ref": "",
                    "generation": 0, "deleted": False, "state": "foreign",
                    "error": "", "actual": h, "foreign": True, "desired": False,
                })
        for pid in s.get("ports", []):
            rid = f"{pid}/{nqn}"
            if ("port_link", rid) not in desired_ids:
                resources["port_links"].append({
                    "kind": "port_link", "id": rid,
                    "spec": {"port_id": pid, "nqn": nqn},
                    "owner": "foreign", "owner_kind": "foreign", "owner_ref": "",
                    "generation": 0, "deleted": False, "state": "foreign",
                    "error": "", "actual": {"port_id": pid, "nqn": nqn},
                    "foreign": True, "desired": False,
                })
    for h in observed.get("hosts", []):
        hn = h.get("hostnqn") if isinstance(h, dict) else str(h)
        if ("host", hn) not in desired_ids:
            resources["hosts"].append({
                "kind": "host", "id": hn, "spec": {"hostnqn": hn},
                "owner": "foreign", "owner_kind": "foreign", "owner_ref": "",
                "generation": 0, "deleted": False, "state": "foreign",
                "error": "", "actual": h, "foreign": True, "desired": False,
            })
    reachable = bool(node.get("reachable"))
    rows_by_ref = {(row["kind"], row["resource_id"]): storage_policy.resource_refs(
        rows, row["kind"], row["resource_id"]) for row in rows}
    for key, items in resources.items():
        for resource in items:
            kind = resource.get("kind")
            rid = resource.get("id")
            resource.update(storage_policy.project_actions(
                resource,
                resources,
                can_write=can_write,
                reachable=reachable,
                refs=rows_by_ref.get((kind, rid), []),
                protected=bool(resource.get("protected")),
            ))
    sessions = []
    for s in observed.get("subsystems", []):
        for c in s.get("controllers", []):
            sid = c.get("id") if isinstance(c, dict) else str(c)
            sessions.append({"subsystem": s.get("nqn", ""), "controller": sid})
    desired_rev = int(node.get("desired_revision") or 0)
    observed_rev = int(node.get("observed_revision") or 0)
    return {
        "agent_id": agent_id,
        "backend": (observed.get("capabilities") or {}).get("backend", ""),
        "capabilities": observed.get("capabilities") or {},
        "node": {
            "desired_revision": desired_rev,
            "observed_revision": observed_rev,
            "observed_at": node.get("observed_at", ""),
            "last_sync_at": node.get("last_sync_at", ""),
            "next_retry_at": node.get("next_retry_at", ""),
            "retry_count": int(node.get("retry_count") or 0),
            "last_error": node.get("last_error", ""),
            "last_operation_id": node.get("last_operation_id", ""),
            "reachable": bool(node.get("reachable")),
            "stale": not bool(node.get("reachable")),
            "synced": bool(node.get("reachable")) and observed_rev >= desired_rev,
            "executor": executor,
        },
        "permissions": {"can_write": bool(can_write)},
        "resources": resources,
        "sessions": sessions,
    }


def _actual_ids(observed: dict) -> dict[str, set]:
    ids = {
        "volumes": set(), "ports": set(), "subsystems": set(),
        "namespaces": set(), "hosts": set(), "grants": set(), "port_links": set(),
    }
    for v in observed.get("volumes", []):
        ids["volumes"].add(v.get("name"))
    for p in observed.get("ports", []):
        pid = str(p.get("port_id") or "")
        ids["ports"].add(pid)
        for nqn in p.get("subsystems", []):
            ids["port_links"].add(f"{pid}/{nqn}")
    for s in observed.get("subsystems", []):
        nqn = s.get("nqn", "")
        ids["subsystems"].add(nqn)
        for ns in s.get("namespaces", []):
            ids["namespaces"].add(f"{nqn}/{int(ns.get('nsid', 0))}")
        for h in s.get("hosts", []):
            hn = h.get("hostnqn") if isinstance(h, dict) else str(h)
            ids["grants"].add(f"{nqn}/{hn}")
            ids["hosts"].add(hn)
        for pid in s.get("ports", []):
            ids["port_links"].add(f"{pid}/{nqn}")
    for h in observed.get("hosts", []):
        hn = h.get("hostnqn") if isinstance(h, dict) else str(h)
        ids["hosts"].add(hn)
    return ids


def _cleanup_tombstones(agent_id: str, observed: dict) -> None:
    ids = _actual_ids(observed)
    key_map = {
        "volume": "volumes", "port": "ports", "subsystem": "subsystems",
        "namespace": "namespaces", "host": "hosts", "grant": "grants",
        "port_link": "port_links",
    }
    for row in repo.list_resources(agent_id):
        if not row["deleted"]:
            continue
        if row["resource_id"] not in ids[key_map[row["kind"]]]:
            delete_cred = (row["kind"] == "host"
                           and row["spec"].get("credential_source", "local") == "local")
            repo.delete_resource_if_tombstone(
                agent_id, row["kind"], row["resource_id"], row["generation"],
                delete_host_credential=delete_cred)


def _resolve_host(agent_id: str, row: dict, overrides: dict | None) -> tuple[str, int] | None:
    hn = row["spec"]["hostnqn"]
    if row["deleted"]:
        return None
    if overrides and hn in overrides:
        return overrides[hn]
    source = row["spec"].get("credential_source", "local")
    if source.startswith("worker:"):
        wid = source.split(":", 1)[1]
        entry = credentials_repo.get(wid)
        if not entry:
            return None
        return str(entry["secret"]), int(entry.get("generation") or 0)
    local = repo.get_host_credential(agent_id, hn)
    if not local:
        return None
    return str(local["secret"]), int(local["generation"])


def build_snapshot(agent_id: str, *, host_overrides: dict | None = None,
                   revision: int | None = None) -> dict:
    rows = repo.list_resources(agent_id)
    by = {(r["kind"], r["resource_id"]): r for r in rows}
    node = repo.get_node_state(agent_id) or {}
    rev = int(revision if revision is not None else (node.get("desired_revision") or 0))
    if rev < 1:
        rev = 1
    snap = {
        "revision": rev, "operation_id": "",
        "ports": [], "volumes": [], "subsystems": [], "namespaces": [],
        "hosts": [], "grants": [], "port_links": [],
    }
    deleted_hosts: set[str] = set()
    deleted_subs: set[str] = {
        r["spec"]["nqn"] for r in rows if r["kind"] == "subsystem" and r["deleted"]
    }
    deleted_vols: set[str] = {
        r["spec"]["name"] for r in rows if r["kind"] == "volume" and r["deleted"]
    }
    deleted_ports: set[str] = {
        r["spec"]["port_id"] for r in rows if r["kind"] == "port" and r["deleted"]
    }
    for r in rows:
        if r["kind"] == "host":
            resolved = _resolve_host(agent_id, r, host_overrides)
            if resolved is None:
                deleted_hosts.add(r["spec"]["hostnqn"])
                snap["hosts"].append({"hostnqn": r["spec"]["hostnqn"], "deleted": True})
            else:
                secret, gen = resolved
                snap["hosts"].append({
                    "hostnqn": r["spec"]["hostnqn"], "secret": secret,
                    "tls_psk": _derive_tls_psk(secret), "generation": gen,
                    "deleted": False,
                })
    for r in rows:
        kind, spec = r["kind"], r["spec"]
        if kind == "volume":
            snap["volumes"].append({
                "name": spec["name"], "size": spec.get("size", ""),
                "master": spec.get("master", ""), "deleted": bool(r["deleted"]),
            })
        elif kind == "port":
            snap["ports"].append({
                **spec, "deleted": bool(r["deleted"]),
            })
        elif kind == "subsystem":
            snap["subsystems"].append({"nqn": spec["nqn"], "deleted": bool(r["deleted"])})
        elif kind == "namespace":
            deleted = bool(r["deleted"]) or spec["nqn"] in deleted_subs \
                or spec["volume"] in deleted_vols
            snap["namespaces"].append({
                "nqn": spec["nqn"], "nsid": spec["nsid"],
                "volume": spec["volume"], "deleted": deleted,
            })
        elif kind == "grant":
            deleted = bool(r["deleted"]) or spec["nqn"] in deleted_subs \
                or spec["hostnqn"] in deleted_hosts
            snap["grants"].append({
                "nqn": spec["nqn"], "hostnqn": spec["hostnqn"], "deleted": deleted,
            })
        elif kind == "port_link":
            deleted = bool(r["deleted"]) or spec["nqn"] in deleted_subs \
                or spec["port_id"] in deleted_ports
            snap["port_links"].append({
                "port_id": spec["port_id"], "nqn": spec["nqn"], "deleted": deleted,
            })
    return snap


def refresh_node_state(agent_id: str) -> dict:
    agent = _ensure_agent(agent_id)
    lock = _node_lock(agent_id)
    with lock:
        try:
            state = agent_registry.registry.client(agent).nvmeof_state()
        except Exception as exc:
            detail = f"node state unavailable: {exc}"
            repo.upsert_node_state(agent_id, reachable=False, last_error=detail)
            raise StorageError(503, detail) from None
        executor = state.get("executor") or {}
        observed_rev = int(executor.get("applied_revision") or 0)
        previous = repo.get_node_state(agent_id) or {}
        desired_rev = int(previous.get("desired_revision") or 0)
        last_status = (executor.get("last_result") or {}).get("status")
        fields = {
            "observed": state,
            "observed_at": state.get("observed_at") or _now(),
            "observed_revision": observed_rev,
            "reachable": True,
        }
        if (observed_rev >= desired_rev and last_status == "ok"
                and not previous.get("reachable")):
            fields.update(last_error="", retry_count=0, next_retry_at="")
        node = repo.upsert_node_state(agent_id, **fields)
        return node


def reconcile_node(agent_id: str, operation_id: str, *, trigger: str = "reconcile",
                   host_overrides: dict | None = None,
                   worker_credential: tuple[str, str | None, int] | None = None,
                   record_op: bool = False, kick_subsystems: list[str] | None = None,
                   allow_fail: bool = True) -> dict:
    try:
        agent = agent_registry.registry.get(agent_id)
    except KeyError:
        return {"status": "failed", "error": f"agent not found: {agent_id}",
                "steps": [], "reachable": False}
    lock = _node_lock(agent_id)
    with lock:
        prev = repo.get_node_state(agent_id) or {}
        if worker_credential is not None:
            worker_id, secret, generation = worker_credential
            latest = credentials_repo.generation(worker_id)
            if latest is not None and int(generation) < int(latest):
                return {"status": "stale", "error": "stale credential generation",
                        "steps": [], "reachable": bool(prev.get("reachable")),
                        "operation_id": operation_id}
            rows = repo.list_resources(agent_id)
            hosts = [r for r in rows if r["kind"] == "host" and not r["deleted"] and
                     r["spec"].get("credential_source") == f"worker:{worker_id}"]
            if not hosts:
                return {"status": "skipped", "error": "", "steps": [],
                        "reachable": bool(prev.get("reachable")),
                        "operation_id": operation_id}
            if secret is None:
                host_overrides = {r["spec"]["hostnqn"]: None for r in hosts}
                revoked_hosts = {r["spec"]["hostnqn"] for r in hosts}
                kick_subsystems = []
                for g in rows:
                    if g["kind"] == "grant" and not g["deleted"] and \
                            g["spec"].get("hostnqn") in revoked_hosts:
                        nqn = g["spec"].get("nqn")
                        if repo.get_resource(agent_id, "subsystem", nqn) and nqn not in kick_subsystems:
                            kick_subsystems.append(nqn)
                kick_subsystems = kick_subsystems or None
            else:
                host_overrides = {r["spec"]["hostnqn"]: (secret, int(generation))
                                  for r in hosts}
            repo.bump_desired_revision(agent_id)
        client = agent_registry.registry.client(agent)
        resp = None
        apply_exc: Exception | None = None
        for attempt in range(3):
            snap = build_snapshot(agent_id, host_overrides=host_overrides)
            snap["operation_id"] = operation_id
            revision = snap["revision"]
            try:
                resp = client.nvmeof_apply(snap)
                apply_exc = None
                break
            except agent_client_mod.AgentAPIError as exc:
                m = re.search(r"accepted(?: revision)?\s+(\d+)", exc.detail or "")
                if exc.status_code == 409 and m and attempt < 2:
                    accepted = int(m.group(1))
                    current = int((repo.get_node_state(agent_id) or {}).get("desired_revision") or 0)
                    repo.upsert_node_state(
                        agent_id, desired_revision=max(current, accepted) + 1)
                    continue
                apply_exc = exc
                break
            except Exception as exc:
                apply_exc = exc
                break
        if apply_exc is not None:
            now = _now()
            retry_count = int(prev.get("retry_count") or 0) + 1
            delay = min(BACKOFF_BASE_SECONDS * (2 ** min(retry_count - 1, 5)),
                        BACKOFF_MAX_SECONDS)
            next_retry = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=delay)
            if isinstance(apply_exc, agent_client_mod.AgentAPIError):
                detail = apply_exc.detail
                status_code = apply_exc.status_code
                reachable = status_code not in (0, 503)
            else:
                detail = str(apply_exc)
                status_code = 503
                reachable = False
            repo.upsert_node_state(
                agent_id, reachable=reachable, retry_count=retry_count,
                next_retry_at=next_retry.isoformat(), last_error=detail,
                last_operation_id=operation_id, last_sync_at=now,
            )
            result = {"status": "failed", "error": detail, "steps": [],
                      "reachable": reachable, "operation_id": operation_id}
            if record_op:
                _record("storage.reconcile", "failed", operation_id=operation_id,
                        agent_id=agent_id, trigger=trigger, error=detail)
            if not allow_fail:
                raise StorageError(status_code or 503, detail) from None
            return result
        status = resp.get("status", "failed")
        error = resp.get("error", "")
        steps = resp.get("steps") or []
        state = resp.get("state") or {}
        executor = state.get("executor") or {}
        observed_rev = int(executor.get("applied_revision") or 0)
        if kick_subsystems:
            for nqn in kick_subsystems:
                try:
                    client.nvmeof_action("kick", operation_id=operation_id, subsystem=nqn)
                    steps.append({"kind": "subsystem", "id": nqn, "action": "kick",
                                  "status": "ok"})
                except Exception as exc:
                    detail = exc.detail if hasattr(exc, "detail") else str(exc)
                    steps.append({"kind": "subsystem", "id": nqn, "action": "kick",
                                  "status": "failed", "error": detail})
                    log.warning("kick %s after credential change failed: %s", nqn, detail)
                    kick_error = f"kick subsystem {nqn} failed: {detail}"
                    error = f"{error}; {kick_error}" if error else kick_error
                    if status == "ok":
                        status = "partial"
        now = _now()
        if status == "ok":
            retry_count, next_retry = 0, ""
            repo.upsert_node_state(
                agent_id, observed=state, observed_at=state.get("observed_at") or now,
                observed_revision=observed_rev, reachable=True,
                last_sync_at=now, retry_count=0, next_retry_at="", last_error="",
                last_operation_id=operation_id,
            )
            _cleanup_tombstones(agent_id, state)
        else:
            retry_count = int(prev.get("retry_count") or 0) + 1
            delay = min(BACKOFF_BASE_SECONDS * (2 ** min(retry_count - 1, 5)),
                        BACKOFF_MAX_SECONDS)
            next_retry = (_dt.datetime.now(_dt.timezone.utc) +
                          _dt.timedelta(seconds=delay)).isoformat()
            repo.upsert_node_state(
                agent_id, observed=state, observed_at=state.get("observed_at") or now,
                observed_revision=observed_rev, reachable=True,
                last_sync_at=now, retry_count=retry_count,
                next_retry_at=next_retry, last_error=error,
                last_operation_id=operation_id,
            )
        result = {"status": status, "error": error, "steps": steps,
                  "reachable": True, "operation_id": operation_id,
                  "revision": revision}
        if record_op:
            _record("storage.reconcile", status, operation_id=operation_id,
                    agent_id=agent_id, trigger=trigger, error=error,
                    steps=steps, revision=revision)
        if status != "ok" and not allow_fail:
            raise StorageError(502, error or "node reconcile failed")
        return result


def _final_status(result: dict) -> str:
    status = result.get("status")
    if status == "ok":
        return "ok"
    return "partial" if status == "partial" else "failed"


def create_resource(agent_id: str, kind: str, spec: dict, *,
                    owner_kind: str = "operator", owner_ref: str = "",
                    internal: bool = False, operation_id: str | None = None,
                    trigger: str = "api", record: bool = True) -> dict:
    _ensure_agent(agent_id)
    opid = operation_id or new_operation_id()
    rid, clean = _validate_spec(agent_id, kind, spec, owner_kind=owner_kind)
    if kind == "host":
        secret = str(spec.get("secret") or "")
        source = clean["credential_source"]
        if source == "local":
            try:
                _validate_dhhc1(secret)
            except ValueError as exc:
                raise StorageError(400, str(exc)) from None
        elif source.startswith("worker:"):
            wid = source.split(":", 1)[1]
            if credentials_repo.get(wid) is None:
                raise StorageError(409, f"worker credential is not issued or revoked: {wid}")
    default_port = _default_port_id(agent_id) if kind in ("port", "port_link") else ""
    with tx_mod.tx() as conn:
        if repo.get_resource(agent_id, kind, rid, conn):
            raise StorageError(409, f"{kind} already exists: {rid}")
        _check_parent(agent_id, kind, clean, owner_kind, owner_ref, conn, default_port)
        if kind == "host" and clean["credential_source"] == "local":
            repo.upsert_host_credential(agent_id, clean["hostnqn"], secret, conn=conn)
        row = repo.upsert_resource(
            agent_id, kind, rid, clean, owner_kind=owner_kind,
            owner_ref=owner_ref, conn=conn)
        repo.bump_desired_revision(agent_id, conn)
        if record:
            _record(f"storage.resource.create.{kind}", "pending",
                    operation_id=opid, agent_id=agent_id, resource_kind=kind,
                    resource_id=rid, trigger=trigger,
                    change={"before": None, "after": _public_spec(kind, clean)})
    result = reconcile_node(agent_id, opid, trigger=trigger, allow_fail=True,
                            record_op=False)
    status = _final_status(result)
    if record:
        _record(f"storage.resource.create.{kind}", status,
                operation_id=opid, agent_id=agent_id, resource_kind=kind,
                resource_id=rid, trigger=trigger,
                change={"before": None, "after": _public_spec(kind, clean)},
                steps=result.get("steps", []), error=result.get("error", ""))
    node_state = repo.get_node_state(agent_id) or {}
    return {"operation_id": opid, "status": status,
            "error": result.get("error", ""), "steps": result.get("steps", []),
            "resource": _resource_view(
                row, node_state.get("observed") or {}, node_state,
                result.get("steps") or [], default_port=_default_port_id(agent_id))}


def delete_resource(agent_id: str, kind: str, rid: str, *,
                    internal: bool = False, operation_id: str | None = None,
                    trigger: str = "api", record: bool = True) -> dict:
    _ensure_agent(agent_id)
    rid = _canonical_rid(kind, rid)
    default_port = ""
    if kind == "port":
        default_port = _default_port_id(agent_id)
        if not default_port:
            raise StorageError(409, "default data-plane port is not observable; "
                                    "refresh node state before managing ports")
        if rid == default_port:
            raise StorageError(409, "default data-plane port is protected")
    opid = operation_id or new_operation_id()
    with tx_mod.tx() as conn:
        row = repo.get_resource(agent_id, kind, rid, conn)
        if not row or row["deleted"]:
            raise StorageError(404, f"{kind} not found: {rid}")
        refs = _resource_refs(agent_id, kind, rid, conn)
        if not internal:
            decision = storage_policy.project_actions(
                row, {}, can_write=True, reachable=True, refs=refs,
                protected=kind == "port" and bool(default_port and rid == default_port),
            )
            if "remove" not in decision["allowed_actions"]:
                reason = decision["blocked_actions"].get("remove")
                if reason == "system_managed":
                    raise StorageError(
                        409, f"resource is system-managed ({row['owner_ref']}); "
                             "change it through the owning Worker/system-disk workflow")
                if reason == "referenced":
                    raise StorageError(409, f"{kind} is referenced by: {', '.join(refs)}")
                if reason == "protected":
                    raise StorageError(409, "default data-plane port is protected")
                raise StorageError(409, f"{kind} cannot be removed: {reason}")
        repo.set_deleted(agent_id, kind, rid, conn)
        repo.bump_desired_revision(agent_id, conn)
        if record:
            _record(f"storage.resource.delete.{kind}", "pending",
                    operation_id=opid, agent_id=agent_id, resource_kind=kind,
                    resource_id=rid, trigger=trigger,
                    change={"before": _public_spec(kind, row["spec"]), "after": None})
    result = reconcile_node(agent_id, opid, trigger=trigger, allow_fail=True,
                            record_op=False)
    status = _final_status(result)
    if record:
        _record(f"storage.resource.delete.{kind}", status,
                operation_id=opid, agent_id=agent_id, resource_kind=kind,
                resource_id=rid, trigger=trigger,
                change={"before": _public_spec(kind, row["spec"]), "after": None},
                steps=result.get("steps", []), error=result.get("error", ""))
    return {"operation_id": opid, "status": status,
            "error": result.get("error", ""), "steps": result.get("steps", []),
            "resource_id": rid}


def update_host_credential(agent_id: str, hostnqn: str, secret: str, *,
                           operation_id: str | None = None,
                           trigger: str = "api") -> dict:
    _ensure_agent(agent_id)
    hostnqn = _nqn(hostnqn, "hostnqn")
    try:
        _validate_dhhc1(secret)
    except ValueError as exc:
        raise StorageError(400, str(exc)) from None
    opid = operation_id or new_operation_id()
    with tx_mod.tx() as conn:
        row = repo.get_resource(agent_id, "host", hostnqn, conn)
        if not row or row["deleted"]:
            raise StorageError(404, f"host not found: {hostnqn}")
        decision = storage_policy.project_actions(
            row, {}, can_write=True, reachable=False, protected=False)
        if "set_credential" not in decision["allowed_actions"]:
            reason = decision["blocked_actions"].get("set_credential")
            if reason == "credential_managed_by_worker":
                raise StorageError(409, "worker-owned host credentials are managed by the Worker workflow")
            if reason == "system_managed":
                raise StorageError(
                    409, f"resource is system-managed ({row['owner_ref']}); "
                         "change it through the owning Worker/system-disk workflow")
            raise StorageError(409, f"host credential cannot be changed: {reason}")
        cred = repo.upsert_host_credential(agent_id, hostnqn, secret, conn=conn)
        repo.bump_desired_revision(agent_id, conn)
        _record("storage.resource.credential.host", "pending", operation_id=opid,
                agent_id=agent_id, resource_kind="host", resource_id=hostnqn,
                trigger=trigger, credential_generation=cred["generation"])
    result = reconcile_node(agent_id, opid, trigger=trigger, allow_fail=True)
    status = _final_status(result)
    _record("storage.resource.credential.host", status, operation_id=opid,
            agent_id=agent_id, resource_kind="host", resource_id=hostnqn,
            trigger=trigger, credential_generation=cred["generation"],
            steps=result.get("steps", []), error=result.get("error", ""))
    return {"operation_id": opid, "status": status,
            "error": result.get("error", ""), "steps": result.get("steps", [])}


def generate_host_credential(agent_id: str, hostnqn: str, *,
                             operation_id: str | None = None,
                             trigger: str = "api") -> dict:
    """由控制面生成新的本地 host DHHC-1 密钥并走统一写入/推送/审计路径。"""
    return update_host_credential(agent_id, hostnqn, _generate_dhhc1(),
                                  operation_id=operation_id, trigger=trigger)


def _resource_refs(agent_id: str, kind: str, rid: str, conn) -> list[str]:
    return storage_policy.resource_refs(repo.list_resources(agent_id, conn=conn), kind, rid)


def kick_subsystem(agent_id: str, nqn: str, *, operation_id: str | None = None,
                   trigger: str = "api") -> dict:
    agent = _ensure_agent(agent_id)
    nqn = _nqn(nqn, "subsystem nqn")
    node = repo.get_node_state(agent_id) or {}
    if not node.get("reachable"):
        raise StorageError(409, "node is unreachable; refresh node state before kicking")
    opid = operation_id or new_operation_id()
    _record("storage.action.kick", "pending", operation_id=opid, agent_id=agent_id,
            resource_kind="subsystem", resource_id=nqn, trigger=trigger)
    client = agent_registry.registry.client(agent)
    try:
        res = client.nvmeof_action("kick", operation_id=opid, subsystem=nqn)
    except Exception as exc:
        detail = exc.detail if hasattr(exc, "detail") else str(exc)
        _record("storage.action.kick", "failed", operation_id=opid, agent_id=agent_id,
                resource_kind="subsystem", resource_id=nqn, trigger=trigger,
                error=detail)
        status = getattr(exc, "status_code", 503)
        raise StorageError(status if status else 503, detail) from None
    _record("storage.action.kick", "ok", operation_id=opid, agent_id=agent_id,
            resource_kind="subsystem", resource_id=nqn, trigger=trigger,
            result=res)
    return {"operation_id": opid, "status": "ok", "result": res}


def retry_node(agent_id: str, *, operation_id: str | None = None,
               trigger: str = "retry") -> dict:
    _ensure_agent(agent_id)
    opid = operation_id or new_operation_id()
    _record("storage.reconcile.retry", "pending", operation_id=opid,
            agent_id=agent_id, trigger=trigger)
    result = reconcile_node(agent_id, opid, trigger=trigger, record_op=False)
    status = _final_status(result)
    _record("storage.reconcile.retry", status, operation_id=opid,
            agent_id=agent_id, trigger=trigger, steps=result.get("steps", []),
            error=result.get("error", ""))
    return {"operation_id": opid, "status": status,
            "error": result.get("error", ""), "steps": result.get("steps", [])}


# ============================ 系统盘流程资源组合 ============================

def provision_system_disk(agent_id: str, worker_id: str, *, nqn: str,
                          volume_name: str, master: str, size: str,
                          hostnqn: str, port_id: str,
                          operation_id: str | None = None) -> dict:
    """在同一事务中声明系统盘资源（owner=system:<worker_id>），再触发协调。"""
    _ensure_agent(agent_id)
    opid = operation_id or new_operation_id()
    with tx_mod.tx() as conn:
        if (credentials_repo.get(worker_id, conn) is None
                and credentials_repo.generation(worker_id, conn) is not None):
            raise StorageError(409, f"worker credential is revoked: {worker_id}; reissue it first")
        specs = {
            "volume": {"name": volume_name, "size": size or "", "master": master or ""},
            "subsystem": {"nqn": nqn},
            "namespace": {"nqn": nqn, "nsid": 1, "volume": volume_name},
            "host": {"hostnqn": hostnqn, "credential_source": f"worker:{worker_id}"},
            "grant": {"nqn": nqn, "hostnqn": hostnqn},
        }
        if port_id:
            specs["port_link"] = {"port_id": port_id, "nqn": nqn}
        clean_specs = {}
        for kind, spec in specs.items():
            rid, clean = _validate_spec(agent_id, kind, spec, owner_kind="system")
            existing = repo.get_resource(agent_id, kind, rid, conn)
            if (existing and kind == "host"
                    and existing["owner_kind"] == "system"
                    and existing["owner_ref"] == worker_id):
                # 同一 Worker 的多盘共用 host；未清理的墓碑也在本事务中复活
                clean_specs[kind] = (rid, clean)
                continue
            if existing:
                raise StorageError(409, f"{kind} already exists: {rid}")
            clean_specs[kind] = (rid, clean)
        for kind, (rid, clean) in clean_specs.items():
            repo.upsert_resource(agent_id, kind, rid, clean, owner_kind="system",
                                 owner_ref=worker_id, conn=conn)
        repo.bump_desired_revision(agent_id, conn)
        _record("worker.disk.resources", "pending", operation_id=opid,
                agent_id=agent_id, resource_kind="subsystem", resource_id=nqn,
                trigger="worker-disk",
                change={"resources": {k: _public_spec(k, v) for k, (_, v) in clean_specs.items()}})
    _issue_credential(worker_id, "nvmet")
    result = reconcile_node(agent_id, opid, trigger="worker-disk", allow_fail=True)
    status = _final_status(result)
    _record("worker.disk.resources", status, operation_id=opid,
            agent_id=agent_id, resource_kind="subsystem", resource_id=nqn,
            trigger="worker-disk", steps=result.get("steps", []),
            error=result.get("error", ""))
    return {"operation_id": opid, "status": status,
            "error": result.get("error", ""), "steps": result.get("steps", [])}


def remove_system_disk(agent_id: str, worker_id: str, *, nqn: str,
                       volume_name: str, hostnqn: str,
                       operation_id: str | None = None) -> dict:
    _ensure_agent(agent_id)
    opid = operation_id or new_operation_id()
    with tx_mod.tx() as conn:
        rows = repo.list_resources(agent_id, conn=conn)
        active_grants = [r for r in rows if r["kind"] == "grant" and
                         not r["deleted"] and r["spec"].get("hostnqn") == hostnqn and
                         r["spec"].get("nqn") != nqn]
        for kind, rid in (
            ("namespace", f"{nqn}/1"),
            ("grant", f"{nqn}/{hostnqn}"),
            ("port_link", f"__port__/{nqn}"),
            ("subsystem", nqn),
            ("volume", volume_name),
        ):
            if kind == "port_link":
                for r in rows:
                    if r["kind"] == "port_link" and not r["deleted"] and \
                            r["spec"].get("nqn") == nqn:
                        repo.set_deleted(agent_id, kind, r["resource_id"], conn)
                continue
            row = repo.get_resource(agent_id, kind, rid, conn)
            if row and not row["deleted"]:
                if row["owner_kind"] != "system" or row["owner_ref"] != worker_id:
                    continue
                repo.set_deleted(agent_id, kind, rid, conn)
        if not active_grants:
            host = repo.get_resource(agent_id, "host", hostnqn, conn)
            if host and not host["deleted"] and host["owner_kind"] == "system" and \
                    host["owner_ref"] == worker_id:
                repo.set_deleted(agent_id, "host", hostnqn, conn)
        repo.bump_desired_revision(agent_id, conn)
        _record("worker.disk.resources.delete", "pending", operation_id=opid,
                agent_id=agent_id, resource_kind="subsystem", resource_id=nqn,
                trigger="worker-disk")
    result = reconcile_node(agent_id, opid, trigger="worker-disk", allow_fail=True)
    status = _final_status(result)
    _record("worker.disk.resources.delete", status, operation_id=opid,
            agent_id=agent_id, resource_kind="subsystem", resource_id=nqn,
            trigger="worker-disk", steps=result.get("steps", []),
            error=result.get("error", ""))
    return {"operation_id": opid, "status": status,
            "error": result.get("error", ""), "steps": result.get("steps", [])}


def remove_system_disk_by_nqn(agent_id: str, nqn: str, *, delete_file: bool = True,
                              volume_name: str | None = None,
                              operation_id: str | None = None) -> dict:
    """按子系统 NQN 清理系统盘资源；delete_file=False 时保留卷文件（移除卷期望，
    实际文件以 foreign 卷保留可见）。"""
    _ensure_agent(agent_id)
    nqn = _nqn(nqn, "subsystem nqn")
    opid = operation_id or new_operation_id()
    with tx_mod.tx() as conn:
        sub = repo.get_resource(agent_id, "subsystem", nqn, conn)
        if not sub:
            if not delete_file or not volume_name:
                return {"operation_id": opid, "status": "skipped", "error": "",
                        "steps": [], "missing": True}
            volume = _volume_name(volume_name.strip(), "volume name")
            existing_vol = repo.get_resource(agent_id, "volume", volume, conn)
            if existing_vol is not None and existing_vol["owner_kind"] != "system":
                return {"operation_id": opid, "status": "skipped", "error": "",
                        "steps": [], "missing": True}
            repo.upsert_resource(
                agent_id, "subsystem", nqn, {"nqn": nqn},
                owner_kind="system", owner_ref="", deleted=True, conn=conn)
            if existing_vol is None:
                repo.upsert_resource(
                    agent_id, "volume", volume,
                    {"name": volume, "size": "", "master": ""},
                    owner_kind="system", owner_ref="", deleted=True, conn=conn)
            elif not existing_vol["deleted"]:
                repo.set_deleted(agent_id, "volume", volume, conn)
            repo.bump_desired_revision(agent_id, conn)
            _record("worker.disk.resources.delete", "pending", operation_id=opid,
                    agent_id=agent_id, resource_kind="subsystem", resource_id=nqn,
                    trigger="worker-disk")
        else:
            worker_id = sub["owner_ref"]
            rows = repo.list_resources(agent_id, conn=conn)
            volumes: set[str] = set()
            hosts: set[str] = set()
            for r in rows:
                if r["deleted"]:
                    continue
                if r["kind"] == "namespace" and r["spec"].get("nqn") == nqn:
                    volumes.add(r["spec"].get("volume", ""))
                    repo.set_deleted(agent_id, "namespace", r["resource_id"], conn)
                elif r["kind"] == "grant" and r["spec"].get("nqn") == nqn:
                    hosts.add(r["spec"].get("hostnqn", ""))
                    repo.set_deleted(agent_id, "grant", r["resource_id"], conn)
                elif r["kind"] == "port_link" and r["spec"].get("nqn") == nqn:
                    repo.set_deleted(agent_id, "port_link", r["resource_id"], conn)
            if volume_name:
                volumes.add(volume_name.strip())
            if not sub["deleted"]:
                repo.set_deleted(agent_id, "subsystem", nqn, conn)
            for v in volumes:
                if not v:
                    continue
                row = repo.get_resource(agent_id, "volume", v, conn)
                if delete_file:
                    if row is None:
                        repo.upsert_resource(
                            agent_id, "volume", v, {"name": v, "size": "", "master": ""},
                            owner_kind="system", owner_ref=worker_id,
                            deleted=True, conn=conn)
                    elif (row["owner_kind"] == "system" and row["owner_ref"] == worker_id
                          and not row["deleted"]):
                        repo.set_deleted(agent_id, "volume", v, conn)
                elif row and not row["deleted"] and row["owner_kind"] == "system" and \
                        row["owner_ref"] == worker_id:
                    # 保留实际文件：移除期望卷，文件由节点作为 foreign volume 展示
                    refs = [r for r in rows if r["kind"] == "namespace" and
                            not r["deleted"] and r["spec"].get("volume") == v and
                            r["spec"].get("nqn") != nqn]
                    if not refs:
                        repo.delete_resource(agent_id, "volume", v, conn)
            # 若该 host 不再有任何活跃 grant，则墓碑化 host
            after_rows = repo.list_resources(agent_id, conn=conn)
            for hn in hosts:
                active_refs = [r for r in after_rows if r["kind"] == "grant" and
                               not r["deleted"] and r["spec"].get("hostnqn") == hn]
                host = repo.get_resource(agent_id, "host", hn, conn)
                if not active_refs and host and not host["deleted"] and \
                        host["owner_kind"] == "system" and host["owner_ref"] == worker_id:
                    repo.set_deleted(agent_id, "host", hn, conn)
            repo.bump_desired_revision(agent_id, conn)
            _record("worker.disk.resources.delete", "pending", operation_id=opid,
                    agent_id=agent_id, resource_kind="subsystem", resource_id=nqn,
                    trigger="worker-disk")
    result = reconcile_node(agent_id, opid, trigger="worker-disk", allow_fail=True)
    status = _final_status(result)
    _record("worker.disk.resources.delete", status, operation_id=opid,
            agent_id=agent_id, resource_kind="subsystem", resource_id=nqn,
            trigger="worker-disk", steps=result.get("steps", []),
            error=result.get("error", ""))
    return {"operation_id": opid, "status": status, "error": result.get("error", ""),
            "steps": result.get("steps", [])}

def worker_credential_agents(worker_id: str) -> list[str]:
    source = f"worker:{worker_id}"
    agents_set: set[str] = set()
    for r in repo.list_resources():
        if r["kind"] == "host" and not r["deleted"] and \
                r["spec"].get("credential_source") == source:
            agents_set.add(r["agent_id"])
    return sorted(agents_set)


def sync_worker_credential_agent(worker_id: str, agent_id: str, secret: str | None,
                                 generation: int, *, operation_id: str,
                                 trigger: str = "credential",
                                 record_op: bool = False) -> dict:
    """把 worker 凭据变化应用到该 Agent 上引用它的 system host 资源。

    secret=None 表示吊销：快照将 host 与 grant 作为删除墓碑下发，成功后对仍活跃的
    子系统执行 kick 断开既有连接。"""
    return reconcile_node(
        agent_id, operation_id, trigger=trigger, record_op=record_op,
        worker_credential=(worker_id, secret, int(generation)), allow_fail=True)


def reconcile_due_once(now: _dt.datetime | None = None) -> dict:
    """后台对账：重试未收敛/离线节点；状态变化时记操作，正常已同步节点不刷屏。"""
    now_dt = now or _dt.datetime.now(_dt.timezone.utc)
    agent_ids = {r["agent_id"] for r in repo.list_resources()}
    for st in repo.get_node_state():
        if st.get("desired_revision") and st.get("observed_revision", 0) < st["desired_revision"]:
            agent_ids.add(st["agent_id"])
    processed = failed = 0
    for agent_id in sorted(agent_ids):
        st = repo.get_node_state(agent_id) or {}
        desired = int(st.get("desired_revision") or 0)
        observed = int(st.get("observed_revision") or 0)
        if st.get("reachable") and observed >= desired and not st.get("last_error"):
            continue
        nxt = st.get("next_retry_at") or ""
        if nxt:
            try:
                if _dt.datetime.fromisoformat(nxt) > now_dt:
                    continue
            except ValueError:
                pass
        before = (st.get("reachable"), st.get("observed_revision"), st.get("last_error"))
        opid = new_operation_id()
        result = reconcile_node(agent_id, opid, trigger="reconcile",
                                allow_fail=True, record_op=False)
        processed += 1
        after = repo.get_node_state(agent_id) or {}
        changed = (before != (after.get("reachable"), after.get("observed_revision"),
                              after.get("last_error")))
        if result.get("status") != "ok":
            failed += 1
        if changed:
            _record("storage.reconcile", _final_status(result), operation_id=opid,
                    agent_id=agent_id, trigger="reconcile",
                    steps=result.get("steps", []), error=result.get("error", ""))
    return {"processed": processed, "failed": failed}


_reconcile_started = False


def start_storage_reconciler() -> None:
    global _reconcile_started
    try:
        interval = float(os.getenv("HEXCHORA_CP_STORAGE_RECONCILE_INTERVAL", "15"))
    except ValueError:
        interval = 15.0
    if interval <= 0 or _reconcile_started:
        return
    _reconcile_started = True

    def _loop() -> None:
        while True:
            time.sleep(interval)
            try:
                summary = reconcile_due_once()
                if summary["processed"]:
                    log.info("storage reconcile: %s", summary)
            except Exception:
                log.exception("storage reconcile failed")

    threading.Thread(target=_loop, name="storage-reconcile", daemon=True).start()
    log.info("storage reconcile loop started: interval=%ss", interval)
