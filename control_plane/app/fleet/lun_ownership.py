"""Agent LUN 归属读模型：从 Worker 台账投影绑定与母盘引用（纯函数）。"""

from __future__ import annotations

from typing import Any

from ..core.utils import worker_disks


def _aliases(*values: Any) -> list[str]:
    out: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def build_ownership(agent_id: str, workers: dict[str, dict]) -> dict[str, Any]:
    bindings: list[dict[str, Any]] = []
    master_uses: dict[str, list[str]] = {}
    for worker_id, record in sorted(workers.items()):
        for disk in worker_disks(record):
            if disk.get("agent") != agent_id:
                continue
            aliases = _aliases(disk.get("iqn"), disk.get("nqn"))
            bindings.append({
                "aliases": aliases,
                "iqn": str(disk.get("iqn") or ""),
                "nqn": str(disk.get("nqn") or ""),
                "worker_id": worker_id,
                "kind": "disk",
                "os": str(disk.get("os") or ""),
                "os_version": str(disk.get("os_version") or ""),
                "os_tag": str(disk.get("os_tag") or ""),
                "remark": str(disk.get("remark") or ""),
                "source": disk.get("source") or None,
            })
            source = disk.get("source")
            if isinstance(source, dict) and source.get("type") == "master" and source.get("name"):
                name = str(source["name"])
                users = master_uses.setdefault(name, [])
                if worker_id not in users:
                    users.append(worker_id)
        cd = record.get("cd")
        if isinstance(cd, dict) and cd.get("agent") == agent_id:
            aliases = _aliases(cd.get("iqn"), cd.get("nqn"))
            bindings.append({
                "aliases": aliases,
                "iqn": str(cd.get("iqn") or ""),
                "nqn": str(cd.get("nqn") or ""),
                "worker_id": worker_id,
                "kind": "cd",
                "os": "",
                "os_version": "",
                "os_tag": "",
                "remark": "",
                "source": None,
            })
    return {"agent_id": agent_id, "bindings": bindings, "master_uses": master_uses}
