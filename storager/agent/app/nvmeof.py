"""NVMe-oF 节点资源执行器：期望快照收敛、实际拓扑读取与动作执行。

控制面是期望状态权威；Agent 接收带 revision 的完整 NVMe-oF 快照（含 volume/
port/subsystem/namespace/host/grant/port_link，deleted 表示删除墓碑），按节点级
互斥锁幂等收敛到 nvmet-host 与盘文件，并把最后一次接受的快照及恢复所需凭据
原子写入 0600 缓存，用于节点/宿主服务重启后恢复 configfs 与 keyring。
"""

import datetime as _dt
import hashlib
import ipaddress
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from . import disks
from .nvmet import NvmetHostError, disk_gpt_layout, operation_context
from .oplog import oplog

log = logging.getLogger("agent")

_PORT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_PSK_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _grant_tls_key(nqn: str, hostnqn: str) -> str:
    return f"{nqn}\x00{hostnqn}"


def _psk_digest(psk: str) -> str:
    return hashlib.sha256(str(psk).encode("utf-8")).hexdigest()


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


class StaleRevision(ValueError):
    def __init__(self, current: int, requested: int):
        super().__init__(
            f"stale revision {requested}; node has already accepted revision {current}")
        self.current = current
        self.requested = requested


def _port_id(value: str) -> str:
    v = (value or "").strip()
    if not _PORT_ID_RE.fullmatch(v) or v in (".", ".."):
        raise HTTPException(400, "invalid port_id")
    return v


def _nqn(value: str, field: str = "nqn") -> str:
    return disks.safe_nqn(value, field)


def _volume_name(value: str) -> str:
    name = disks.safe_name(value, "volume")
    if "_tpl_" in name.lower():
        raise HTTPException(400, "volume name must not target a master image")
    return name


def _check_nsid(value: Any) -> int:
    try:
        nsid = int(value)
    except (TypeError, ValueError):
        raise HTTPException(400, "invalid nsid") from None
    if nsid < 1 or nsid > 0xFFFFFFFF:
        raise HTTPException(400, "invalid nsid")
    return nsid


class NvmeofExecutor:
    """节点级 NVMe-oF 资源执行器（仅 nvmet 后端实例化）。"""

    def __init__(self, host, disk_dir: str, cache_file: str,
                 default_port_id: str = "", interval: float = 60.0):
        self.host = host
        self.disk_dir = disk_dir
        self.cache_file = cache_file
        self.default_port_id = default_port_id
        self.interval = interval
        self.lock = threading.Lock()
        self._snapshot: dict | None = None
        self._accepted_revision = 0
        self._applied_revision = 0
        self._cache_loaded = False
        self._last_result: dict | None = None
        self._last_sync_at = ""
        self._last_error = ""
        self._host_generations: dict[str, int] = {}
        self._grant_tls: dict[str, dict[str, Any]] = {}
        self._load()

    def _volume_path(self, name: str) -> str:
        return os.path.join(self.disk_dir, disks.safe_name(name, "volume"))

    def _load(self) -> None:
        path = Path(self.cache_file)
        if not path.is_file():
            return
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(doc, dict) or not isinstance(doc.get("desired"), dict):
                raise ValueError("invalid cache structure")
            self._snapshot = doc["desired"]
            self._accepted_revision = int(doc.get("revision") or 0)
            self._applied_revision = int(doc.get("applied_revision") or 0)
            hg = doc.get("host_generations") or {}
            if isinstance(hg, dict):
                self._host_generations = {str(k): int(v) for k, v in hg.items()}
            gt = doc.get("grant_tls") or {}
            if isinstance(gt, dict):
                self._grant_tls = {
                    str(k): {"generation": int(v.get("generation") or 0),
                             "psk_sha256": str(v.get("psk_sha256") or "")}
                    for k, v in gt.items() if isinstance(v, dict)
                }
            self._cache_loaded = True
        except Exception as exc:
            log.warning("ignoring invalid NVMe-oF desired cache %s: %s", path, exc)

    def _save(self) -> None:
        path = Path(self.cache_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        doc = {
            "revision": self._accepted_revision,
            "applied_revision": self._applied_revision,
            "host_generations": self._host_generations,
            "grant_tls": self._grant_tls,
            "desired": self._snapshot,
        }
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def metadata(self) -> dict:
        return {
            "desired_revision": self._accepted_revision,
            "applied_revision": self._applied_revision,
            "cache_loaded": self._cache_loaded,
            "last_sync_at": self._last_sync_at,
            "last_error": self._last_error,
            "last_result": self._last_result,
        }

    def _actual_volumes(self) -> list[dict]:
        items = []
        try:
            names = sorted(os.listdir(self.disk_dir))
        except OSError:
            return items
        for name in names:
            if name.startswith(".") or "_tpl_" in name.lower():
                continue
            path = os.path.join(self.disk_dir, name)
            if not os.path.isfile(path):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            items.append({
                "name": name,
                "size": st.st_size,
                "allocated_bytes": st.st_blocks * 512,
                "master": "_tpl_" in name.lower(),
            })
        return items

    def state(self) -> dict:
        topo = self.host.topology()
        caps = self.host.capabilities()
        default_port = self.default_port_id or str(
            (caps.get("port") or {}).get("port_id") or "")
        ports = []
        for p in topo.get("ports", []):
            q = dict(p)
            if default_port and str(q.get("port_id")) == default_port:
                q["protected"] = True
            ports.append(q)
        subsystems = []
        for s in topo.get("subsystems", []):
            q = dict(s)
            q["namespaces"] = [
                {**ns, "volume": os.path.basename(str(ns.get("device_path") or ""))}
                for ns in s.get("namespaces", [])
            ]
            q["hosts"] = [
                {"hostnqn": h.get("hostnqn", ""),
                 "dhchap_configured": h.get("dhchap_configured", False),
                 "tls_psk_present": h.get("tls_psk_present", False)}
                if isinstance(h, dict) else {"hostnqn": str(h)}
                for h in s.get("hosts", [])
            ]
            subsystems.append(q)
        hosts = []
        for h in topo.get("hosts", []):
            if isinstance(h, dict):
                hosts.append(dict(h))
        return {
            "observed_at": _now(),
            "boot_id": _boot_id(),
            "capabilities": caps,
            "executor": self.metadata(),
            "ports": ports,
            "subsystems": subsystems,
            "hosts": hosts,
            "volumes": self._actual_volumes(),
        }

    def _validate(self, req: dict) -> dict:
        """校验并归一化期望快照；未知字段由 Pydantic 层拒绝。"""
        def entries(key: str) -> list[dict]:
            raw = req.get(key) or []
            if not isinstance(raw, list):
                raise HTTPException(400, f"{key} must be a list")
            return [dict(x) for x in raw if isinstance(x, dict)]

        doc = {
            "ports": [],
            "volumes": [],
            "subsystems": [],
            "namespaces": [],
            "hosts": [],
            "grants": [],
            "port_links": [],
        }
        seen: set[tuple] = set()

        def unique(kind: str, key: tuple) -> None:
            if (kind,) + key in seen:
                raise HTTPException(400, f"duplicate {kind} resource: {key}")
            seen.add((kind,) + key)

        for p in entries("ports"):
            pid = _port_id(p.get("port_id", ""))
            unique("port", (pid,))
            trsvcid = str(p.get("trsvcid") or "").strip()
            if not trsvcid.isdigit() or not (1 <= int(trsvcid) <= 65535):
                raise HTTPException(400, f"invalid trsvcid for port {pid}")
            adrfam = str(p.get("adrfam") or "ipv4").strip()
            if adrfam not in ("ipv4", "ipv6"):
                raise HTTPException(400, f"invalid adrfam for port {pid}")
            traddr = str(p.get("traddr") or ("0.0.0.0" if adrfam == "ipv4" else "::")).strip()
            if "%" in traddr:
                raise HTTPException(400, f"invalid traddr for port {pid}")
            try:
                addr = ipaddress.ip_address(traddr)
            except ValueError:
                raise HTTPException(400, f"invalid traddr for port {pid}") from None
            if addr.version == 6 and addr.ipv4_mapped is not None:
                raise HTTPException(400, f"invalid traddr for port {pid}")
            if (adrfam == "ipv4" and addr.version != 4) or (adrfam == "ipv6" and addr.version != 6):
                raise HTTPException(400, f"traddr does not match adrfam for port {pid}")
            doc["ports"].append({
                "port_id": pid, "trsvcid": trsvcid, "traddr": str(addr),
                "adrfam": adrfam, "trtype": "tcp", "tsas": "tls1.3",
                "deleted": bool(p.get("deleted")),
            })

        for v in entries("volumes"):
            name = _volume_name(v.get("name", ""))
            unique("volume", (name,))
            size = str(v.get("size") or "").strip()
            master = str(v.get("master") or "").strip()
            if master:
                master = disks.safe_name(master, "master")
            if size:
                try:
                    disks.parse_size(size)
                except (TypeError, ValueError, OverflowError):
                    raise HTTPException(400, f"invalid size for volume {name}") from None
            if size and master:
                raise HTTPException(400, f"volume {name} accepts either size or master")
            doc["volumes"].append({
                "name": name,
                "size": size,
                "master": master,
                "deleted": bool(v.get("deleted")),
            })

        for s in entries("subsystems"):
            nqn = _nqn(s.get("nqn", "subsystem"))
            unique("subsystem", (nqn,))
            doc["subsystems"].append({"nqn": nqn, "deleted": bool(s.get("deleted"))})

        for ns in entries("namespaces"):
            nqn = _nqn(ns.get("nqn", "subsystem"))
            nsid = _check_nsid(ns.get("nsid"))
            volume = _volume_name(ns.get("volume", ""))
            unique("namespace", (nqn, nsid))
            doc["namespaces"].append({
                "nqn": nqn, "nsid": nsid, "volume": volume,
                "deleted": bool(ns.get("deleted")),
            })

        for h in entries("hosts"):
            hostnqn = _nqn(h.get("hostnqn", "hostnqn"), "hostnqn")
            unique("host", (hostnqn,))
            deleted = bool(h.get("deleted"))
            secret = str(h.get("secret") or "")
            psk = str(h.get("tls_psk") or "")
            if not deleted:
                if not secret:
                    raise HTTPException(400, f"missing host secret for {hostnqn}")
                if not _PSK_RE.fullmatch(psk):
                    raise HTTPException(400, f"invalid tls_psk for {hostnqn}")
            doc["hosts"].append({
                "hostnqn": hostnqn,
                "secret": secret,
                "tls_psk": psk.lower(),
                "generation": int(h.get("generation") or 0),
                "deleted": deleted,
            })

        for g in entries("grants"):
            nqn = _nqn(g.get("nqn", "subsystem"))
            hostnqn = _nqn(g.get("hostnqn", "hostnqn"), "hostnqn")
            unique("grant", (nqn, hostnqn))
            doc["grants"].append({
                "nqn": nqn, "hostnqn": hostnqn, "deleted": bool(g.get("deleted")),
            })

        for l in entries("port_links"):
            pid = _port_id(l.get("port_id", ""))
            nqn = _nqn(l.get("nqn", "subsystem"))
            unique("port_link", (pid, nqn))
            doc["port_links"].append({
                "port_id": pid, "nqn": nqn, "deleted": bool(l.get("deleted")),
            })
        return doc

    def apply(self, req: dict, operation_id: str = "") -> dict:
        revision = int(req.get("revision") or 0)
        if revision < 1:
            raise HTTPException(400, "revision must be a positive integer")
        snapshot = self._validate(req)
        with self.lock, operation_context(operation_id):
            if revision < self._accepted_revision:
                raise StaleRevision(self._accepted_revision, revision)
            previous = self._snapshot
            self._snapshot = snapshot
            self._accepted_revision = revision
            self._save()
            result = self._converge(snapshot, revision, operation_id, previous)
            self._last_result = result
            self._last_sync_at = _now()
            if result["status"] == "ok":
                self._applied_revision = revision
                self._last_error = ""
            else:
                self._last_error = result.get("error", "converge partially failed")
            if result["steps"] or result["status"] != "ok":
                oplog.record(
                    "nvmeof_apply", {"revision": revision, "operation_id": operation_id},
                    result["status"], "control-plane",
                    steps=result["steps"], error=result.get("error", ""),
                )
            self._save()
            try:
                current_state = self.state()
            except NvmetHostError:
                current_state = {}
            return {**result, "state": current_state}

    def reconcile(self) -> dict:
        """周期/启动恢复：用本地缓存快照幂等重放。"""
        with self.lock, operation_context("reconcile"):
            if not self._snapshot:
                return {"status": "skipped", "steps": []}
            result = self._converge(
                self._snapshot, self._accepted_revision, "reconcile", self._snapshot)
            self._last_result = result
            self._last_sync_at = _now()
            if result["status"] == "ok":
                self._applied_revision = self._accepted_revision
                self._last_error = ""
            else:
                self._last_error = result.get("error", "reconcile partially failed")
            self._save()
            if result["steps"] or result["status"] != "ok":
                oplog.record(
                    "nvmeof_reconcile", {"revision": self._accepted_revision},
                    result["status"], "local", steps=result["steps"],
                    error=result.get("error", ""),
                )
            return result

    def _converge(self, snap: dict, revision: int, operation_id: str,
                  previous: dict | None) -> dict:
        steps: list[dict] = []
        failed = False

        def err_text(exc: Exception) -> str:
            if isinstance(exc, NvmetHostError):
                return exc.detail
            if isinstance(exc, HTTPException):
                return str(exc.detail)
            return str(exc)

        def step(kind: str, rid: str, action: str, fn) -> bool:
            nonlocal failed
            try:
                fn()
                steps.append({"kind": kind, "id": rid, "action": action,
                              "status": "ok"})
                return True
            except Exception as exc:
                failed = True
                detail = err_text(exc)
                steps.append({"kind": kind, "id": rid, "action": action,
                              "status": "failed", "error": detail})
                log.warning("nvmeof %s %s %s failed: %s", kind, rid, action, detail)
                return False

        try:
            topo = self.host.topology()
            caps = self.host.capabilities()
        except Exception as exc:
            detail = err_text(exc)
            steps.append({"kind": "node", "id": "nvmet-host", "action": "topology",
                          "status": "failed", "error": detail})
            return {
                "revision": revision, "operation_id": operation_id,
                "status": "failed", "steps": steps, "error": detail,
                "finished_at": _now(),
            }

        default_port = self.default_port_id or str(
            (caps.get("port") or {}).get("port_id") or "")
        actual_ports = {p["port_id"]: p for p in topo.get("ports", [])}
        actual_subs = {s["nqn"]: s for s in topo.get("subsystems", [])}
        actual_ns = {}
        actual_grants = set()
        actual_hosts = {}
        for s in topo.get("subsystems", []):
            for ns in s.get("namespaces", []):
                actual_ns[(s["nqn"], int(ns["nsid"]))] = ns
            for h in s.get("hosts", []):
                hostnqn = h.get("hostnqn") if isinstance(h, dict) else str(h)
                actual_grants.add((s["nqn"], hostnqn))
                actual_hosts.setdefault(hostnqn, []).append((s["nqn"], h))
        for h in topo.get("hosts", []):
            if isinstance(h, dict):
                actual_hosts.setdefault(h["hostnqn"], [])
        actual_host_names = {
            h.get("hostnqn") if isinstance(h, dict) else str(h)
            for h in topo.get("hosts", [])
        }
        actual_host_names |= set(actual_hosts)
        actual_host_names = {h for h in actual_host_names if h}
        # actual_links from ports
        actual_links = set()
        for p in topo.get("ports", []):
            for nqn in p.get("subsystems", []):
                actual_links.add((p["port_id"], nqn))
        for s in topo.get("subsystems", []):
            for pid in s.get("ports", []):
                actual_links.add((pid, s["nqn"]))

        active_ports = [p for p in snap["ports"] if not p["deleted"]]
        active_volumes = [v for v in snap["volumes"] if not v["deleted"]]
        active_subs = [s for s in snap["subsystems"] if not s["deleted"]]
        active_ns = [n for n in snap["namespaces"] if not n["deleted"]]
        active_hosts = [h for h in snap["hosts"] if not h["deleted"]]
        active_grants = [g for g in snap["grants"] if not g["deleted"]]
        active_links = [l for l in snap["port_links"] if not l["deleted"]]

        prev_hosts = {h["hostnqn"]: h for h in (previous or {}).get("hosts", [])
                      if isinstance(h, dict)}
        remaining_grants = set(actual_grants)
        remaining_links = set(actual_links)
        remaining_ns = dict(actual_ns)
        active_port_ids = {p["port_id"] for p in active_ports} | ({default_port} if default_port else set())
        active_sub_nqns = {s["nqn"] for s in active_subs}
        active_host_nqns = {h["hostnqn"] for h in active_hosts}
        active_volume_names = {v["name"] for v in active_volumes}
        active_ns_refs: dict[str, list[str]] = {}
        for n in active_ns:
            active_ns_refs.setdefault(n["volume"], []).append(f"{n['nqn']}:{n['nsid']}")

        # 1. 卷（先创建，供 namespace 使用）
        for v in active_volumes:
            name = v["name"]
            try:
                path = self._volume_path(name)
            except HTTPException as exc:
                failed = True
                steps.append({"kind": "volume", "id": name, "action": "validate",
                              "status": "failed", "error": err_text(exc)})
                continue
            if os.path.exists(path):
                continue
            if v["master"]:
                mname = disks.safe_name(v["master"], "master")
                mpath = self._volume_path(mname)
                if not os.path.isfile(mpath):
                    failed = True
                    steps.append({"kind": "volume", "id": name, "action": "clone",
                                  "status": "failed",
                                  "error": f"master not found: {mname}"})
                    continue
                if disk_gpt_layout(mpath) == "512":
                    failed = True
                    steps.append({"kind": "volume", "id": name, "action": "clone",
                                  "status": "failed",
                                  "error": "master GPT is 512-byte-sector layout; rebuild with 4096-byte sectors"})
                    continue
                step("volume", name, "clone", lambda mp=mpath, p=path: disks.clone_master(mp, p))
            elif v["size"]:
                step("volume", name, "create", lambda p=path, s=v["size"]: disks.make_empty(p, s))
            else:
                failed = True
                steps.append({"kind": "volume", "id": name, "action": "create",
                              "status": "failed",
                              "error": "volume needs size or master"})

        # 2. 额外端口（默认端口为受保护基础资源）
        for p in active_ports:
            pid = p["port_id"]
            if pid == default_port:
                ap = actual_ports.get(pid)
                if ap and (ap.get("trsvcid") != p["trsvcid"]
                           or ap.get("traddr") != p["traddr"]
                           or ap.get("adrfam") != p["adrfam"]
                           or ap.get("tsas") != "tls1.3"):
                    failed = True
                    steps.append({"kind": "port", "id": pid, "action": "update",
                                  "status": "failed",
                                  "error": "default data-plane port is protected and cannot be changed"})
                continue
            ap = actual_ports.get(pid)
            same = bool(ap and ap.get("trsvcid") == p["trsvcid"]
                        and ap.get("traddr") == p["traddr"]
                        and ap.get("adrfam") == p["adrfam"]
                        and ap.get("tsas") == "tls1.3")
            if same:
                continue
            if ap:
                attached = sorted(ap.get("subsystems", []))
                if attached:
                    failed = True
                    steps.append({"kind": "port", "id": pid, "action": "replace",
                                  "status": "failed",
                                  "error": f"port is attached to subsystems: {', '.join(attached)}"})
                    continue

                def replace_port(pid=pid, p=p, ap=ap):
                    self.host.delete_port(pid)
                    try:
                        self.host.create_port(pid, p["trsvcid"], p["traddr"], p["adrfam"])
                    except Exception:
                        try:
                            self.host.create_port(
                                pid, ap["trsvcid"], ap["traddr"], ap["adrfam"])
                        except Exception as restore_exc:
                            log.warning("failed to restore port %s after replace failure: %s",
                                        pid, restore_exc)
                        raise
                step("port", pid, "replace", replace_port)
            else:
                step("port", pid, "create",
                     lambda p=p: self.host.create_port(
                         p["port_id"], p["trsvcid"], p["traddr"], p["adrfam"]))

        # 3. 子系统（创建不含 namespace 的空子系统；已有子系统强制严格 host ACL）
        for s in active_subs:
            nqn = s["nqn"]
            if nqn in actual_subs:
                if actual_subs[nqn].get("allow_any_host"):
                    step("subsystem", nqn, "strict",
                         lambda n=nqn: self.host.set_subsystem_strict(n))
                continue
            step("subsystem", nqn, "create", lambda n=nqn: self.host.create_subsystem(n))

        # 4. Namespace
        for n in active_ns:
            key = (n["nqn"], n["nsid"])
            rid = f"{n['nqn']}/{n['nsid']}"
            if n["nqn"] not in active_sub_nqns:
                failed = True
                steps.append({"kind": "namespace", "id": rid, "action": "create",
                              "status": "failed",
                              "error": f"subsystem is not active: {n['nqn']}"})
                continue
            if n["volume"] not in active_volume_names:
                failed = True
                steps.append({"kind": "namespace", "id": rid, "action": "create",
                              "status": "failed",
                              "error": f"volume is not active: {n['volume']}"})
                continue
            existing = actual_ns.get(key)
            if existing:
                actual_vol = os.path.basename(str(existing.get("device_path") or ""))
                if actual_vol != n["volume"]:
                    failed = True
                    steps.append({"kind": "namespace", "id": rid, "action": "bind",
                                  "status": "failed",
                                  "error": f"namespace bound to different volume: {actual_vol or '(unbound)'}"})
                    continue
                if existing.get("enable") is False:
                    step("namespace", rid, "enable",
                         lambda nqn=n["nqn"], nsid=n["nsid"]:
                         self.host.enable_namespace(nqn, nsid))
                continue
            backing = os.path.join(self.disk_dir, n["volume"])
            if n["nqn"] not in actual_subs and not any(
                    st.get("id") == n["nqn"] and st.get("status") == "ok"
                    for st in steps if st.get("kind") == "subsystem"):
                # subsystem create failed earlier
                failed = True
                steps.append({"kind": "namespace", "id": rid, "action": "create",
                              "status": "failed",
                              "error": f"subsystem unavailable: {n['nqn']}"})
                continue
            step("namespace", rid, "create",
                 lambda nqn=n["nqn"], nsid=n["nsid"], b=backing:
                 self.host.create_namespace(nqn, nsid, b))

        # 5. Host 全局凭据
        actual_host_configured = {}
        actual_host_tls = {}
        for h in topo.get("hosts", []):
            if isinstance(h, dict):
                actual_host_configured[h["hostnqn"]] = bool(h.get("dhchap_configured"))
        for s in topo.get("subsystems", []):
            for h in s.get("hosts", []):
                if isinstance(h, dict):
                    actual_host_configured[h["hostnqn"]] = bool(h.get("dhchap_configured"))
                    actual_host_tls[(s["nqn"], h["hostnqn"])] = bool(h.get("tls_psk_present"))

        rotated_hosts: set[str] = set()
        for h in active_hosts:
            hn = h["hostnqn"]
            prev_h = prev_hosts.get(hn) or {}
            credential_changed = (
                not prev_h
                or int(prev_h.get("generation") or 0) != int(h.get("generation") or 0)
                or str(prev_h.get("tls_psk") or "") != str(h.get("tls_psk") or "")
            )
            same_gen = bool(self._host_generations.get(hn) == h["generation"]
                            and actual_host_configured.get(hn)
                            and not credential_changed)
            if same_gen:
                continue
            if step("host", hn, "set-credential",
                    lambda hn=hn, secret=h["secret"]: self.host.set_host_key(hn, secret)):
                self._host_generations[hn] = h["generation"]
                rotated_hosts.add(hn)

        # 6. Grant + TLS PSK
        for g in active_grants:
            nqn, hn = g["nqn"], g["hostnqn"]
            rid = f"{nqn}/{hn}"
            if nqn not in active_sub_nqns:
                failed = True
                steps.append({"kind": "grant", "id": rid, "action": "grant",
                              "status": "failed",
                              "error": f"subsystem is not active: {nqn}"})
                continue
            if hn not in active_host_nqns:
                failed = True
                steps.append({"kind": "grant", "id": rid, "action": "grant",
                              "status": "failed",
                              "error": f"host is not active: {hn}"})
                continue
            host_spec = next((x for x in active_hosts if x["hostnqn"] == hn), None)
            if not host_spec:
                continue
            if (nqn, hn) not in actual_grants:
                if nqn not in actual_subs and not any(
                        st.get("id") == nqn and st.get("status") == "ok"
                        for st in steps if st.get("kind") == "subsystem"):
                    failed = True
                    steps.append({"kind": "grant", "id": rid, "action": "grant",
                                  "status": "failed",
                                  "error": f"subsystem unavailable: {nqn}"})
                    continue
                step("grant", rid, "grant",
                     lambda nqn=nqn, hn=hn: self.host.grant_host(nqn, hn))
            grant_key = _grant_tls_key(nqn, hn)
            applied_tls = self._grant_tls.get(grant_key) or {}
            psk_matches = (
                int(applied_tls.get("generation") or 0) == int(host_spec["generation"])
                and applied_tls.get("psk_sha256") == _psk_digest(host_spec["tls_psk"])
            )
            need_psk = (
                not actual_host_tls.get((nqn, hn), False)
                or hn in rotated_hosts
                or self._host_generations.get(hn) != host_spec["generation"]
                or prev_hosts.get(hn, {}).get("tls_psk") != host_spec["tls_psk"]
                or not prev_hosts.get(hn)
                or not psk_matches
            )
            if need_psk:
                if step("grant", rid, "set-tls-key",
                        lambda nqn=nqn, hn=hn, psk=host_spec["tls_psk"]:
                        self.host.set_tls_key(nqn, hn, psk)):
                    self._grant_tls[grant_key] = {
                        "generation": int(host_spec["generation"]),
                        "psk_sha256": _psk_digest(host_spec["tls_psk"]),
                    }

        # 7. 端口挂载
        for link in active_links:
            pid, nqn = link["port_id"], link["nqn"]
            rid = f"{pid}/{nqn}"
            if nqn not in active_sub_nqns:
                failed = True
                steps.append({"kind": "port_link", "id": rid, "action": "attach",
                              "status": "failed",
                              "error": f"subsystem is not active: {nqn}"})
                continue
            if pid not in active_port_ids:
                failed = True
                steps.append({"kind": "port_link", "id": rid, "action": "attach",
                              "status": "failed",
                              "error": f"port is not active: {pid}"})
                continue
            if (pid, nqn) in actual_links:
                continue
            if pid != default_port and pid not in actual_ports and not any(
                    st.get("id") == pid and st.get("status") == "ok"
                    for st in steps if st.get("kind") == "port"):
                failed = True
                steps.append({"kind": "port_link", "id": rid, "action": "attach",
                              "status": "failed",
                              "error": f"port unavailable: {pid}"})
                continue
            if nqn not in actual_subs and not any(
                    st.get("id") == nqn and st.get("status") == "ok"
                    for st in steps if st.get("kind") == "subsystem"):
                failed = True
                steps.append({"kind": "port_link", "id": rid, "action": "attach",
                              "status": "failed",
                              "error": f"subsystem unavailable: {nqn}"})
                continue
            step("port_link", rid, "attach",
                 lambda nqn=nqn, pid=pid: self.host.attach_port(nqn, pid))

        # 8. 删除（墓碑），按依赖顺序
        for g in (x for x in snap["grants"] if x["deleted"]):
            nqn, hn = g["nqn"], g["hostnqn"]
            rid = f"{nqn}/{hn}"
            if nqn not in actual_subs:
                remaining_grants.discard((nqn, hn))
                self._grant_tls.pop(_grant_tls_key(nqn, hn), None)
                continue
            if (nqn, hn) in actual_grants:
                ok = True
                if (nqn, hn) in actual_host_tls:
                    ok = step("grant", rid, "delete-tls-key",
                              lambda nqn=nqn, hn=hn: self.host.delete_tls_key(nqn, hn))
                if ok:
                    ok = step("grant", rid, "revoke",
                              lambda nqn=nqn, hn=hn: self.host.revoke_host(nqn, hn))
                if ok:
                    remaining_grants.discard((nqn, hn))
                    self._grant_tls.pop(_grant_tls_key(nqn, hn), None)

        for link in (x for x in snap["port_links"] if x["deleted"]):
            pid, nqn = link["port_id"], link["nqn"]
            rid = f"{pid}/{nqn}"
            if (pid, nqn) not in actual_links:
                remaining_links.discard((pid, nqn))
                continue
            if nqn not in actual_subs:
                remaining_links.discard((pid, nqn))
                continue
            if step("port_link", rid, "detach",
                    lambda nqn=nqn, pid=pid: self.host.detach_port(nqn, pid)):
                remaining_links.discard((pid, nqn))

        for n in (x for x in snap["namespaces"] if x["deleted"]):
            key = (n["nqn"], n["nsid"])
            rid = f"{n['nqn']}/{n['nsid']}"
            if key not in actual_ns:
                remaining_ns.pop(key, None)
                continue
            if n["nqn"] not in actual_subs:
                remaining_ns.pop(key, None)
                continue
            if step("namespace", rid, "delete",
                    lambda nqn=n["nqn"], nsid=n["nsid"]:
                    self.host.delete_namespace(nqn, nsid)):
                remaining_ns.pop(key, None)

        for s in (x for x in snap["subsystems"] if x["deleted"]):
            nqn = s["nqn"]
            if nqn not in actual_subs:
                continue
            if step("subsystem", nqn, "delete",
                    lambda nqn=nqn: self.host.delete_subsystem(nqn)):
                for key in [k for k in remaining_ns if k[0] == nqn]:
                    remaining_ns.pop(key, None)
                for key in [k for k in remaining_links if k[1] == nqn]:
                    remaining_links.discard(key)
                for key in [k for k in remaining_grants if k[0] == nqn]:
                    remaining_grants.discard(key)

        for p in (x for x in snap["ports"] if x["deleted"]):
            pid = p["port_id"]
            if pid == default_port:
                continue
            ap = actual_ports.get(pid)
            if not ap:
                continue
            attached = sorted({nqn for pp, nqn in remaining_links if pp == pid})
            if attached:
                failed = True
                steps.append({"kind": "port", "id": pid, "action": "delete",
                              "status": "failed",
                              "error": f"port is attached to subsystems: {', '.join(attached)}"})
            else:
                step("port", pid, "delete", lambda pid=pid: self.host.delete_port(pid))

        for h in (x for x in snap["hosts"] if x["deleted"]):
            hn = h["hostnqn"]
            if hn not in actual_host_names and not actual_host_configured.get(hn):
                self._host_generations.pop(hn, None)
                continue
            refs = sorted({nqn for nqn, hh in remaining_grants if hh == hn})
            if refs:
                failed = True
                steps.append({"kind": "host", "id": hn, "action": "delete",
                              "status": "failed",
                              "error": f"host is still granted to subsystems: {', '.join(refs)}"})
                continue
            if step("host", hn, "delete",
                    lambda hn=hn: self.host.delete_host_key(hn)):
                self._host_generations.pop(hn, None)

        for v in (x for x in snap["volumes"] if x["deleted"]):
            name = v["name"]
            if "_tpl_" in name.lower():
                failed = True
                steps.append({"kind": "volume", "id": name, "action": "delete",
                              "status": "failed",
                              "error": "master images cannot be deleted through volume resources"})
                continue
            actual_refs = [
                f"{nqn}:{nsid}" for (nqn, nsid), ns in remaining_ns.items()
                if os.path.basename(str(ns.get("device_path") or "")) == name
            ]
            refs = sorted(actual_refs + active_ns_refs.get(name, []))
            if refs:
                failed = True
                steps.append({"kind": "volume", "id": name, "action": "delete",
                              "status": "failed",
                              "error": f"volume is referenced by namespaces: {', '.join(refs)}"})
                continue
            try:
                path = self._volume_path(name)
            except HTTPException as exc:
                failed = True
                steps.append({"kind": "volume", "id": name, "action": "delete",
                              "status": "failed", "error": err_text(exc)})
                continue
            if os.path.exists(path):
                def remove_volume(p=path):
                    disks.remove_file(p)
                    if os.path.exists(p):
                        raise OSError(f"failed to remove volume file: {os.path.basename(p)}")
                step("volume", name, "delete", remove_volume)

        active_grant_keys = {_grant_tls_key(g["nqn"], g["hostnqn"])
                             for g in active_grants}
        for key in list(self._grant_tls):
            if key not in active_grant_keys:
                self._grant_tls.pop(key, None)

        error = ""
        if failed:
            bad = [s for s in steps if s.get("status") == "failed"]
            error = "; ".join(
                f"{s['kind']} {s['id']} {s['action']}: {s.get('error', '')}" for s in bad[:3])
        return {
            "revision": revision,
            "operation_id": operation_id,
            "status": "partial" if failed else "ok",
            "steps": steps,
            "error": error,
            "finished_at": _now(),
        }

    def action(self, action: str, payload: dict, operation_id: str = "") -> dict:
        if action != "kick":
            raise HTTPException(400, f"unsupported action: {action}")
        raw = payload.get("subsystem")
        if raw is None:
            raw = payload.get("nqn")
        if not isinstance(raw, str):
            raise HTTPException(400, "invalid subsystem")
        nqn = _nqn(raw, "subsystem")
        with self.lock, operation_context(operation_id):
            try:
                res = self.host.kick(nqn)
                status = "ok"
                err = ""
                err_status = 200
            except NvmetHostError as exc:
                if exc.status == 404:
                    res = {"nqn": nqn, "kicked_ports": []}
                    status = "ok"
                    err = ""
                    err_status = 200
                else:
                    res = {}
                    status = "failed"
                    err = exc.detail
                    err_status = 503 if exc.status == 0 else 502
            oplog.record("nvmeof_action", {
                "action": action, "subsystem": nqn, "operation_id": operation_id,
            }, status, "control-plane", error=err)
            if status != "ok":
                raise HTTPException(err_status, f"kick subsystem {nqn} failed: {err}")
            return {"status": "ok", "action": action, "subsystem": nqn,
                    "result": res, "operation_id": operation_id}


class NvmetBackend:
    """nvmet 后端适配：保持 Agent 启动/健康检查接口，业务资源走 NvmeofExecutor。"""

    def __init__(self, host, executor: NvmeofExecutor, disk_dir: str, nqn_base: str):
        self.host = host
        self.executor = executor
        self.disk_dir = disk_dir
        self.nqn_base = nqn_base.rstrip(":")
        self.interval = executor.interval

    def validate_disk_file(self, path: str) -> None:
        layout = disk_gpt_layout(path)
        if layout == "512":
            raise HTTPException(400, (
                "master GPT is 512-byte-sector layout: "
                f"{os.path.basename(path)}; nvmet file backend exports 4K logical blocks "
                "(backing FS block size) and EDK2 cannot find the ESP on such a master "
                "(sanboot EFI_NOT_FOUND). Rebuild master GPT with 4096-byte sectors."))
        if layout == "none":
            log.warning("master disk has no GPT signature (raw or MBR image?): %s", path)

    def capabilities(self) -> dict:
        try:
            caps = self.host.capabilities()
        except NvmetHostError as exc:
            raise HTTPException(503, f"nvmet host error: {exc.detail}") from exc
        caps["base_nqn"] = self.nqn_base
        caps["nvmeof"] = {
            "managed": True,
            "default_port": (caps.get("port") or {}).get("port_id") or "",
        }
        return caps

    def wait_ready(self, retries: int = 30, interval: int = 2) -> None:
        import time
        for i in range(retries):
            try:
                if self.host.healthz().get("configfs"):
                    return
            except NvmetHostError:
                pass
            log.info("waiting nvmet host ready... (%s/%s)", i + 1, retries)
            time.sleep(interval)
        raise RuntimeError("nvmet host not ready after retries")

    def startup(self) -> dict | None:
        # 不再按目录扫描自动导出；仅重放本地缓存中的已声明资源。
        res = self.executor.reconcile()
        log.info("nvmet resource restore: status=%s steps=%s",
                 res.get("status"), len(res.get("steps", [])))
        return None

    def reconcile(self) -> dict:
        return self.executor.reconcile()

    def state(self) -> dict:
        try:
            state = self.executor.state()
        except NvmetHostError as exc:
            raise HTTPException(503, f"nvmet host error: {exc.detail}") from exc
        return state

    def apply(self, req: dict) -> dict:
        try:
            return self.executor.apply(req, operation_id=req.get("operation_id", ""))
        except StaleRevision as exc:
            raise HTTPException(409, str(exc)) from exc
        except HTTPException:
            raise
        except NvmetHostError as exc:
            raise HTTPException(503, f"nvmet host error: {exc.detail}") from exc

    def action(self, action: str, payload: dict, operation_id: str = "") -> dict:
        return self.executor.action(action, payload, operation_id)
