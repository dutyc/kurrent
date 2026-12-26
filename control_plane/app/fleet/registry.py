"""Agent 登记台账的领域服务：持久化经 storage.agents，HTTP 面经 fleet.client。"""

import logging
from concurrent.futures import ThreadPoolExecutor

from ..core.config import settings
from ..storage import agents as _agents
from ..storage.tx import tx

log = logging.getLogger("control-plane")

_PROBE_WORKERS = 8


class AgentRegistry:
    def __init__(self, timeout: float = 5.0) -> None:
        self.timeout = timeout

    def load(self):
        from .client import AgentConfig
        result = []
        for agent_id, raw in _agents.load().items():
            role = raw.get("role") or {}
            result.append(
                AgentConfig(
                    id=str(agent_id),
                    base_url=str(raw.get("base_url", "")).rstrip("/"),
                    role_disk=bool(role.get("disk", False)),
                    role_cd=bool(role.get("cd", False)),
                    storager_ip=raw.get("storager_ip") or None,
                    enabled=bool(raw.get("enabled", True)),
                    tags=tuple(raw.get("tags") or ()),
                    remark=str(raw.get("remark", "")),
                )
            )
        return result

    def get(self, agent_id: str):
        for agent in self.load():
            if agent.id == agent_id:
                return agent
        raise KeyError(agent_id)

    def _entry(self, base_url: str, role_disk: bool, role_cd: bool,
               storager_ip: str | None, enabled: bool, tags: tuple[str, ...],
               remark: str) -> dict:
        return {
            "base_url": base_url,
            "role": {"disk": role_disk, "cd": role_cd},
            "storager_ip": storager_ip or "",
            "enabled": enabled,
            "tags": list(tags),
            "remark": remark,
        }

    def add(self, agent_id: str, base_url: str, *, role_disk: bool = False,
            role_cd: bool = False, storager_ip: str | None = None,
            enabled: bool = True, tags: tuple[str, ...] = (), remark: str = "") -> None:
        _agents.upsert(agent_id, self._entry(base_url, role_disk, role_cd, storager_ip,
                                             enabled, tags, remark))

    def update(self, agent_id: str, base_url: str, *, role_disk: bool = False,
               role_cd: bool = False, storager_ip: str | None = None,
               enabled: bool = True, tags: tuple[str, ...] = (), remark: str = "") -> None:
        with tx() as conn:
            if _agents.get(agent_id, conn) is None:
                raise KeyError(agent_id)
            _agents.upsert(agent_id, self._entry(base_url, role_disk, role_cd, storager_ip,
                                                 enabled, tags, remark), conn)

    def refresh_from_declaration(self, agent_id: str,
                                 role_cd: bool | None) -> bool:
        """按节点声明刷新非地址字段（地址归管理面，不随请求变化）。"""
        with tx() as conn:
            entry = _agents.get(agent_id, conn)
            if entry is None:
                raise KeyError(agent_id)
            changed = False
            if role_cd is not None and bool((entry.get("role") or {}).get("cd", False)) != role_cd:
                entry.setdefault("role", {})["cd"] = role_cd
                changed = True
            if changed:
                _agents.upsert(agent_id, entry, conn)
            return changed

    def delete(self, agent_id: str) -> None:
        with tx() as conn:
            if _agents.get(agent_id, conn) is None:
                raise KeyError(agent_id)
            _agents.delete(agent_id, conn)

    def client(self, agent):
        from .client import AgentClient
        return AgentClient(agent, self.timeout)

    def _public_with_probe(self, agent) -> dict:
        item = agent.public_dict()
        if not (agent.enabled and agent.base_url):
            return item
        try:
            client = self.client(agent)
            hz = client.healthz()
            item["health"] = "ok"
            if hz.get("backend") and hz.get("backend_ready") is False:
                item["health"] = "degraded"
                item["error"] = hz.get("backend_detail", "backend not ready")
            try:
                item["capabilities"] = client.capabilities()
            except Exception as exc:
                if item["health"] != "ok":
                    item.setdefault("error", str(exc))
                else:
                    item["health"] = "error"
                    item["error"] = str(exc)
        except Exception as exc:
            item["health"] = "error"
            item["error"] = str(exc)
        return item

    def list_public(self, live: bool = True) -> list[dict]:
        loaded = self.load()
        if not live:
            return [agent.public_dict() for agent in loaded]
        if not loaded:
            return []
        workers = min(_PROBE_WORKERS, len(loaded))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(self._public_with_probe, loaded))

    def storager_ip_for(self, agent_id: str) -> str:
        import ipaddress

        from ..core.netaddr import parse_http_url, validate_data_plane_ip

        agent = self.get(agent_id)
        if agent.storager_ip:
            return agent.storager_ip
        try:
            host = parse_http_url(agent.base_url, field="agent base_url").host
        except ValueError as exc:
            raise ValueError(f"agent {agent.id} base_url is invalid: {exc}") from None
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return host
        try:
            return validate_data_plane_ip(host, field="storager_ip")
        except ValueError as exc:
            raise ValueError(
                f"agent {agent.id} has no usable data-plane address: {exc}") from None


registry = AgentRegistry(timeout=settings.agent_timeout)
