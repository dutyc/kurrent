"""引导链检查领域判定：纯函数，输入台账快照与探针结果，输出检查项与整体结论。"""

from __future__ import annotations

import calendar
from datetime import datetime


def _parse_timestamp(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return calendar.timegm(parsed.timetuple())
    return parsed.timestamp()


def _unknown(detail: dict | None = None) -> dict:
    return {"status": "unknown", "detail": detail or {}}


def _firmware_check(assets: dict | None) -> dict:
    if not assets:
        return _unknown()
    firmware = assets.get("firmware") or []
    if not firmware:
        return {"status": "blocked", "detail": {"declared": False}}
    firmwares = []
    for item in firmware:
        caps = item.get("capabilities") or []
        firmwares.append({
            "file": item.get("file"),
            "tag": item.get("tag") or None,
            "label": item.get("label") or None,
            "fileStatus": item.get("status"),
            "version": item.get("version") or None,
            "hostPath": item.get("host_path") or None,
            "capsPresent": sum(1 for cap in caps if cap.get("present")),
            "capsTotal": len(caps),
            "capabilities": [
                {
                    "id": cap.get("id"),
                    "label": cap.get("label") or cap.get("id"),
                    "present": bool(cap.get("present")),
                }
                for cap in caps
            ],
            "missing": [
                cap.get("label") or cap.get("id")
                for cap in caps if not cap.get("present")
            ],
        })
    first = firmwares[0]
    detail = {
        "declared": True,
        "firmwares": firmwares,
        "file": first["file"],
        "fileStatus": first["fileStatus"],
        "version": first["version"],
        "hostPath": first["hostPath"],
        "capsPresent": first["capsPresent"],
        "capsTotal": first["capsTotal"],
        "missing": first["missing"],
    }
    if any(it["fileStatus"] not in ("ok", "incomplete") for it in firmwares):
        return {"status": "blocked", "detail": detail}
    if any(it["fileStatus"] == "incomplete" for it in firmwares):
        return {"status": "degraded", "detail": detail}
    return {"status": "normal", "detail": detail}


def _service_check(assets: dict | None, probes: dict | None, probe_code: str | None) -> dict:
    if not assets:
        return _unknown()
    chain = assets.get("stage2") or []
    issues = [item for item in chain if item.get("status") != "ok"]
    paths = [item.get("path") for item in chain]
    menu = assets.get("menu") or {}
    results = [probes.get(path) for path in paths] if probes is not None else []
    verified = sum(1 for value in results if value is True or value is False)
    ok = sum(1 for value in results if value is True)
    unreachable = [path for path in paths if probes is not None and probes.get(path) is False]
    detail = {
        "total": len(chain),
        "ok": ok,
        "verified": verified,
        "issues": issues,
        "unreachable": unreachable,
        "menuStatus": menu.get("status") or "unavailable",
        "menuItems": menu.get("items") or 0,
        "probe_code": probe_code,
    }
    if len(chain) == 0 or issues:
        return {"status": "blocked", "detail": detail}
    if probes is not None and unreachable:
        return {"status": "blocked", "detail": detail}
    if detail["menuStatus"] != "ok":
        return {"status": "degraded", "detail": detail}
    if probes is None:
        return {"status": "unknown", "detail": detail}
    if verified == 0:
        detail["probe_code"] = probe_code or "probe_unavailable"
        return {"status": "unknown", "detail": detail}
    if verified < len(paths):
        return {"status": "degraded", "detail": detail}
    return {"status": "normal", "detail": detail}


def _port_adrfam(port) -> str | None:
    if not isinstance(port, dict):
        return None
    raw = port.get("adrfam")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return raw.strip().lower()


def _data_plane_check(agents: list | None) -> dict:
    if agents is None:
        return _unknown()
    nvmet = [
        agent for agent in agents
        if agent.get("enabled", True) is not False
        and (agent.get("capabilities") or {}).get("backend") == "nvmet"
    ]
    down = [
        agent for agent in nvmet
        if agent.get("health") != "ok"
        or (agent.get("capabilities") or {}).get("port", {}).get("ready") is not True
    ]
    ready = len(nvmet) - len(down)
    sample = next(
        (agent["capabilities"]["port"] for agent in nvmet
         if isinstance(agent.get("capabilities"), dict) and agent["capabilities"].get("port")),
        None,
    )
    detail = {
        "total": len(nvmet),
        "ready": ready,
        "port": None if sample is None else {
            "adrfam": _port_adrfam(sample),
            "trsvcid": sample.get("trsvcid") or None,
            "tsas": sample.get("tsas") or None,
        },
        "down": [
            {
                "id": agent.get("id"),
                "health": agent.get("health") or None,
                "hasPort": bool((agent.get("capabilities") or {}).get("port")),
                "portReady": (agent.get("capabilities") or {}).get("port", {}).get("ready") is True,
                "port": (agent.get("capabilities") or {}).get("port", {}).get("trsvcid") or None,
                "adrfam": _port_adrfam((agent.get("capabilities") or {}).get("port")),
            }
            for agent in down
        ],
    }
    if not nvmet:
        return {"status": "blocked", "detail": detail}
    if ready == 0:
        return {"status": "blocked", "detail": detail}
    if down:
        return {"status": "degraded", "detail": detail}
    return {"status": "normal", "detail": detail}


def _worker_check(workers: list | None) -> dict:
    if workers is None:
        return _unknown()
    if not workers:
        return _unknown({"empty": True, "total": 0, "ready": 0, "notReady": []})
    not_ready = [worker for worker in workers if worker.get("readiness") != "ready"]
    ready = len(workers) - len(not_ready)
    detail = {
        "total": len(workers),
        "ready": ready,
        "notReady": [
            {"id": worker.get("worker_id"), "readiness": worker.get("readiness") or "idle"}
            for worker in not_ready
        ],
    }
    if ready == 0:
        return {"status": "blocked", "detail": detail}
    if not_ready:
        return {"status": "degraded", "detail": detail}
    return {"status": "normal", "detail": detail}


def _report_check(devices: list | None) -> dict:
    if devices is None:
        return _unknown({"reason": "load-failed"})
    reported = []
    for device in devices:
        at = _parse_timestamp(device.get("last_seen"))
        if at is not None:
            reported.append((at, device))
    if not reported:
        return _unknown({"reason": "no-report"})
    reported.sort(key=lambda entry: entry[0], reverse=True)
    latest = reported[0][1]
    return {
        "status": "normal",
        "detail": {
            "mac": latest.get("mac"),
            "worker": latest.get("bound_worker_id") or None,
            "at": latest.get("last_seen"),
            "last_seen": latest.get("last_seen"),
        },
    }


def _secure_boot_check(assets: dict | None) -> dict | None:
    secureboot = (assets or {}).get("secureboot")
    if not secureboot or not secureboot.get("present"):
        return None
    artifacts = secureboot.get("artifacts") if isinstance(secureboot.get("artifacts"), dict) else {}
    artifact_rows = [
        {
            "key": key,
            "file": item.get("file"),
            "present": item.get("present") is True,
            "matches": item.get("matches") is True,
            "sha256": item.get("sha256"),
            "size": item.get("size"),
        }
        for key, item in artifacts.items() if isinstance(item, dict)
    ]
    detail = {
        "file": ", ".join(item["file"] for item in artifact_rows if item.get("file")) or None,
        "files": [item["file"] for item in artifact_rows if item.get("file")],
        "artifacts": artifact_rows,
        "status": secureboot.get("status"),
        "signer": secureboot.get("signer") or None,
        "signerPresent": secureboot.get("signer_present") is True,
        "manifestMatches": secureboot.get("manifest_matches") is True,
        "noshellMatches": secureboot.get("noshell_matches") is True,
        "portMatches": secureboot.get("port_matches") is True,
        "caPresent": secureboot.get("boot_ca_present") is True,
        "caMatches": secureboot.get("boot_ca_matches") is True,
        "port": secureboot.get("boot_https_port") or None,
        "caSha256": secureboot.get("boot_ca_sha256") or None,
        "controllerSource": secureboot.get("controller_source") or None,
        "controller": secureboot.get("controller") or None,
        "controllerUrlHost": secureboot.get("controller_url_host") or None,
        "controllerMatches": secureboot.get("controller_matches") is True,
    }
    if secureboot.get("status") == "ok":
        return {"status": "normal", "detail": detail}
    return {"status": "degraded", "detail": detail}


def build_boot_checks(
    *,
    assets: dict | None = None,
    agents: list | None = None,
    workers: list | None = None,
    devices: list | None = None,
    probes: dict | None = None,
    probe_code: str | None = None,
) -> dict:
    service = _service_check(assets, probes, probe_code)
    checks = [
        {"id": "firmware", **_firmware_check(assets)},
        {"id": "service", **service},
        {"id": "dataPlane", **_data_plane_check(agents)},
        {"id": "workers", **_worker_check(workers)},
        {"id": "report", **_report_check(devices)},
    ]
    secure_boot = _secure_boot_check(assets)
    if secure_boot:
        checks.insert(1, {"id": "secureBoot", **secure_boot})
    counted = [check for check in checks if check["status"] != "unknown"]
    normal = sum(1 for check in counted if check["status"] == "normal")
    if any(check["status"] == "blocked" for check in counted):
        overall = "blocked"
    elif any(check["status"] == "degraded" for check in counted):
        overall = "degraded"
    elif any(check["status"] == "unknown" for check in checks):
        overall = "unknown"
    else:
        overall = "normal" if counted else "unknown"
    return {"checks": checks, "overall": overall, "counted": len(counted), "normal": normal}
