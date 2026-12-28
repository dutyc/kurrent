"""Worker 在线连接投影：把存储节点实时子系统会话汇聚为 Worker 级状态。

控制面是唯一裁决方：状态码（online / offline / unknown / unconfigured）、
在线盘数、活跃连接数与总体统计均由这里派生；WebUI 只展示这些字段。
"""

from typing import Any

from .client import AgentAPIError
from .registry import registry as agents
from ..core.utils import worker_disks

CONNECTION_STATES = ("online", "offline", "unknown", "unconfigured")


def collect_disk_runtime(agent_ids: set[str]) -> dict[str, Any]:
    """按节点采集一次运行时状态，供逐盘状态与 Worker 连接投影共用。

    返回 statuses[agent_id][target_key]、backends[agent_id] 与 errors[agent_id]。
    """
    statuses: dict[str, dict[str, dict[str, Any]]] = {}
    backends: dict[str, str] = {}
    errors: dict[str, str] = {}
    for agent_id in sorted(agent_ids):
        try:
            agent = agents.get(agent_id)
            client = agents.client(agent)
            backend = str((client.capabilities() or {}).get("backend", ""))
            backends[agent_id] = backend
        except KeyError:
            errors[agent_id] = f"agent not registered: {agent_id}"
            continue
        except AgentAPIError as exc:
            errors[agent_id] = exc.detail
            continue
        except Exception as exc:
            errors[agent_id] = str(exc)
            continue
        if backend == "nvmet":
            from . import storage_resources as storage_svc
            try:
                view = storage_svc.topology_view(agent_id)
            except Exception as exc:
                errors[agent_id] = str(exc)
                continue
            node = view.get("node") or {}
            if not node.get("reachable"):
                errors[agent_id] = node.get("last_error") or f"agent unreachable: {agent_id}"
                continue
            volumes = {v["id"]: v.get("actual") or {}
                       for v in view["resources"].get("volumes", [])}
            by_target: dict[str, dict[str, Any]] = {}
            for s in view["resources"].get("subsystems", []):
                actual = s.get("actual") or {}
                nqn = s["id"]
                luns = []
                for ns in actual.get("namespaces") or []:
                    backing = ns.get("device_path") or ""
                    vol = volumes.get(ns.get("volume") or "") or {}
                    luns.append({"nsid": ns.get("nsid"), "backing": backing,
                                 "size": vol.get("size"),
                                 "physical_bytes": vol.get("allocated_bytes")})
                controllers = actual.get("controllers") or []
                if isinstance(controllers, list):
                    controllers = [c.get("id") if isinstance(c, dict) else str(c)
                                   for c in controllers]
                by_target[nqn] = {
                    "nqn": nqn,
                    "exported": bool(actual.get("ports")),
                    "hosts": [h.get("hostnqn") if isinstance(h, dict) else str(h)
                              for h in actual.get("hosts", [])],
                    "controllers": controllers,
                    "luns": luns,
                }
            statuses[agent_id] = by_target
            continue
        try:
            targets = client.disk_status()
        except AgentAPIError as exc:
            errors[agent_id] = exc.detail
            continue
        except Exception as exc:
            errors[agent_id] = str(exc)
            continue
        by_target = {}
        for t in targets:
            key = t.get("nqn") or t.get("iqn")
            if key:
                by_target[key] = t
        statuses[agent_id] = by_target
    return {"statuses": statuses, "backends": backends, "errors": errors}


def disk_runtime_status(runtime: dict[str, Any], disk: dict[str, Any]) -> dict[str, Any]:
    agent_id = str(disk.get("agent") or "")
    by_target = (runtime.get("statuses") or {}).get(agent_id) or {}
    return by_target.get(disk.get("nqn")) or by_target.get(disk.get("iqn")) or {}


def _controller_ids(status: dict[str, Any]) -> list[str]:
    controllers = status.get("controllers") or []
    if not isinstance(controllers, list):
        return []
    return [c.get("id") if isinstance(c, dict) else str(c) for c in controllers]


def worker_connection_view(worker_id: str, record_: dict[str, Any],
                           runtime: dict[str, Any]) -> dict[str, Any]:
    """单个 Worker 的在线连接投影。

    只用可追踪的 NVMe-oF 系统盘（backend=nvmet）：
      - 任一块有活跃 controller → online；
      - 无活跃连接且至少一个所属节点查询失败 → unknown；
      - 所属节点都可达且活跃连接为 0 → offline；
      - 没有 NVMe-oF 系统盘 → unconfigured。
    """
    statuses = runtime.get("statuses") or {}
    backends = runtime.get("backends") or {}
    errors_by_agent = runtime.get("errors") or {}

    total_disks = 0
    online_disks = 0
    active_connections = 0
    disk_errors: dict[str, str] = {}
    for disk in worker_disks(record_):
        agent_id = str(disk.get("agent") or "")
        has_target = bool(disk.get("nqn") or disk.get("iqn"))
        backend = str(disk.get("backend") or backends.get(agent_id) or "")
        if backend != "nvmet" and not (not backend and agent_id in errors_by_agent and has_target):
            continue
        if not has_target:
            continue
        total_disks += 1
        if agent_id in errors_by_agent:
            disk_errors[agent_id] = errors_by_agent[agent_id]
            continue
        status = disk_runtime_status(runtime, disk)
        controllers = _controller_ids(status)
        active_connections += len(controllers)
        if controllers:
            online_disks += 1

    if total_disks == 0:
        state = "unconfigured"
        disk_errors = {}
    elif online_disks > 0:
        state = "online"
    elif disk_errors:
        state = "unknown"
    else:
        state = "offline"

    errors = [
        {"agent": agent_id, "error": message}
        for agent_id, message in sorted(disk_errors.items())
    ]
    return {
        "worker_id": worker_id,
        "state": state,
        "online_disks": online_disks,
        "total_disks": total_disks,
        "active_connections": active_connections,
        "errors": errors,
    }


def connection_summary(views: list[dict[str, Any]]) -> dict[str, int]:
    summary = {"total": len(views)}
    for state in CONNECTION_STATES:
        summary[state] = sum(1 for view in views if view.get("state") == state)
    return summary
