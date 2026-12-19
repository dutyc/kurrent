"""NVMe-oF 资源动作策略：写路径与只读投影共用的纯判定函数。"""

from __future__ import annotations

from typing import Any

RESOURCE_ACTIONS = ("remove", "adopt", "discard", "kick", "set_credential")


def owner_kind_of(resource: dict) -> str:
    kind = resource.get("owner_kind")
    if kind:
        return str(kind)
    owner = str(resource.get("owner") or "")
    if owner in ("operator", "foreign"):
        return owner
    if owner.startswith("system"):
        return "system"
    return "unknown"


def is_foreign(resource: dict) -> bool:
    return bool(resource.get("foreign")) or owner_kind_of(resource) == "foreign"


def is_protected_port(resource: dict, default_port: str = "") -> bool:
    kind = resource.get("kind")
    rid = resource.get("id")
    if kind != "port":
        return False
    return bool(resource.get("protected") or (default_port and rid == default_port))


def resource_refs(rows: list[dict], kind: str, rid: str) -> list[str]:
    active = [
        row for row in rows
        if not row.get("deleted") and not (
            row.get("kind") == kind and row.get("resource_id") == rid)
    ]
    refs: list[str] = []
    if kind == "volume":
        refs = [
            f"namespace {row['resource_id']}" for row in active
            if row.get("kind") == "namespace" and row.get("spec", {}).get("volume") == rid
        ]
    elif kind == "subsystem":
        refs = [
            f"{row['kind']} {row['resource_id']}" for row in active
            if row.get("kind") in ("namespace", "grant", "port_link")
            and row.get("spec", {}).get("nqn") == rid
        ]
    elif kind == "port":
        refs = [
            f"port_link {row['resource_id']}" for row in active
            if row.get("kind") == "port_link" and row.get("spec", {}).get("port_id") == rid
        ]
    elif kind == "host":
        refs = [
            f"grant {row['resource_id']}" for row in active
            if row.get("kind") == "grant" and row.get("spec", {}).get("hostnqn") == rid
        ]
    return refs


def _index_resources(resources: dict[str, list] | None) -> dict[tuple[str, str], dict]:
    index: dict[tuple[str, str], dict] = {}
    if not resources:
        return index
    plural = ("volumes", "ports", "subsystems", "namespaces", "hosts", "grants", "port_links")
    for key in plural:
        for item in resources.get(key) or []:
            kind = item.get("kind")
            rid = item.get("id")
            if kind and rid:
                index[(kind, rid)] = item
    return index


def _active_operator(index: dict[tuple[str, str], dict], kind: str, rid: str) -> tuple[bool, str | None]:
    parent = index.get((kind, rid))
    if not parent or parent.get("deleted"):
        return False, "parent_missing"
    if kind == "port" and parent.get("protected"):
        return True, None
    if owner_kind_of(parent) != "operator" or is_foreign(parent):
        return False, "parent_not_operator"
    return True, None


def parent_block_reason(resource: dict, index: dict[tuple[str, str], dict]) -> str | None:
    kind = resource.get("kind")
    spec = resource.get("spec") or {}
    checks: list[tuple[str, str]] = []
    if kind == "namespace":
        checks = [("subsystem", spec.get("nqn", "")), ("volume", spec.get("volume", ""))]
    elif kind == "grant":
        checks = [("subsystem", spec.get("nqn", "")), ("host", spec.get("hostnqn", ""))]
    elif kind == "port_link":
        checks = [("subsystem", spec.get("nqn", "")), ("port", spec.get("port_id", ""))]
    else:
        return None
    for parent_kind, parent_id in checks:
        ok, reason = _active_operator(index, parent_kind, parent_id)
        if not ok:
            return reason
    return None


def _credential_source(resource: dict) -> str:
    spec = resource.get("spec") or {}
    return str(spec.get("credential_source") or resource.get("credential_source") or "local")


def project_actions(
    resource: dict,
    index: dict[str, list] | dict[tuple[str, str], dict],
    *,
    can_write: bool,
    reachable: bool,
    refs: list[str] | None = None,
    protected: bool | None = None,
) -> dict[str, Any]:
    if isinstance(index, dict) and any(isinstance(key, str) for key in index):
        idx = _index_resources(index)
    else:
        idx = index
    kind = resource.get("kind")
    owner = owner_kind_of(resource)
    foreign = is_foreign(resource)
    deleted = bool(resource.get("deleted"))
    is_protected = bool(protected if protected is not None else resource.get("protected"))
    if kind == "port" and is_protected_port(resource):
        is_protected = True
    active_refs = refs or []
    allowed: list[str] = []
    blocked: dict[str, str] = {}

    def decide(action: str, reason: str | None) -> None:
        if reason is None:
            allowed.append(action)
        else:
            blocked[action] = reason

    # remove：不可达节点允许写期望态；系统托管与受保护/被引用对象阻塞
    if not can_write:
        decide("remove", "not_admin")
    elif deleted:
        decide("remove", "deleting")
    elif is_protected:
        decide("remove", "protected")
    elif owner == "system":
        decide("remove", "system_managed")
    elif owner != "operator" or foreign:
        decide("remove", "not_managed")
    elif active_refs:
        decide("remove", "referenced")
    else:
        decide("remove", None)

    # adopt：仅 foreign；受保护对象不可收编；依赖父对象必须为操作员所有
    if not can_write:
        decide("adopt", "not_admin")
    elif not foreign:
        decide("adopt", "not_foreign")
    elif deleted:
        decide("adopt", "deleting")
    elif is_protected:
        decide("adopt", "protected")
    else:
        decide("adopt", parent_block_reason(resource, idx))

    # discard：仅 foreign；期望态写入不因节点不可达隐藏
    if not can_write:
        decide("discard", "not_admin")
    elif not foreign:
        decide("discard", "not_foreign")
    elif deleted:
        decide("discard", "deleting")
    elif is_protected:
        decide("discard", "protected")
    else:
        decide("discard", None)

    # kick：实时动作，必须节点可达
    if not can_write:
        decide("kick", "not_admin")
    elif kind != "subsystem":
        decide("kick", "not_subsystem")
    elif deleted:
        decide("kick", "deleting")
    elif not reachable:
        decide("kick", "node_unreachable")
    else:
        decide("kick", None)

    # set_credential：仅 host；worker 托管的 host 由 Worker 工作流管理
    if not can_write:
        decide("set_credential", "not_admin")
    elif kind != "host":
        decide("set_credential", "not_host")
    elif deleted:
        decide("set_credential", "deleting")
    elif owner == "system":
        decide("set_credential", "credential_managed_by_worker")
    elif owner != "operator" or foreign:
        decide("set_credential", "not_managed")
    elif _credential_source(resource) != "local":
        decide("set_credential", "not_local_credential")
    else:
        decide("set_credential", None)

    return {"allowed_actions": allowed, "blocked_actions": blocked}
