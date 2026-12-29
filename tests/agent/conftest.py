"""Agent（nvmet 后端）单测夹具：临时 hexchora.yaml + 直接 import app.main。

storager/agent/app 注入 sys.path（顶层 app 包名与 control_plane.app / nvmet_host_main
均不冲突），节点声明式配置写为临时 hexchora.yaml 并经 HEXCHORA_CONFIG_FILE 指向
（main.py/config.py 顶层 import 即加载，不再读 HEXCHORA_* 业务 env）。
PKI 引导跳过：预生成占位 client.crt（长有效期）使 ensure_pki() 走 ready 分支，
单测不连控制面（引导/轮换/证书落盘由部署集成测试覆盖）。
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
AGENT_DIR = PROJECT_ROOT / "storager" / "agent"
sys.path.insert(0, str(AGENT_DIR))  # 注入 agent 目录：import app → agent/app 包
sys.path.insert(0, str(PROJECT_ROOT / "tests"))  # pki_testkit 共享工具

from pki_testkit import gen_pki_dir  # noqa: E402

# TestClient 没有 TLS peer cert；单测跳过 CN/CRL 闸门（闸门本身由 test_component_security 覆盖）
os.environ["HEXCHORA_COMPONENT_INSECURE"] = "1"
# 单测不连控制面：关闭启动吊销自检（自检本身由 tests/component/test_pki_selfcheck 覆盖）
os.environ["HEXCHORA_PKI_SELF_CHECK"] = "0"

_STATE = Path(tempfile.mkdtemp(prefix="storager-agent-test-"))
_PKI_DIR = gen_pki_dir(_STATE / "pki")
_NODE_ID_FILE = _STATE / "state" / "agent.id"
_NODE_ID_FILE.parent.mkdir(parents=True, exist_ok=True)
_NODE_ID_FILE.write_text("0123456789ae\n", encoding="utf-8")
os.environ["HEXCHORA_NODE_ID_FILE"] = str(_NODE_ID_FILE)
_CONF_FILE = _STATE / "hexchora.yaml"
_CONF_FILE.write_text(
    f"""apiVersion: hexchora.io/v1
kind: NodeConfiguration
spec:
  agent:
    backend: nvmet
    storagerIp: 192.168.1.10
    advertiseUrl: "https://127.0.0.1:4840"
    diskDir: {_STATE / "disks"}
    nqnBase: nqn.2026-12.com.test
  controlPlane:
    url: "https://127.0.0.1"
""",
    encoding="utf-8",
)
os.environ["HEXCHORA_CONFIG_FILE"] = str(_CONF_FILE)

import app.config as _cfg  # noqa: E402
# 容器内路径/凭据常量重定向到测试状态目录：pki/cp-ca/盘目录挂载点/日志/引导凭据属部署清单 compose 职责，
# 测试环境不依赖宿主挂载（ensure_pki 走 ready 分支，不实际使用 cp-ca/token）
_cfg.DEFAULT_PKI_DIR = str(_PKI_DIR)
_cfg.DEFAULT_CP_CA = str(_STATE / "cp-ca.crt")
_cfg.DEFAULT_DISK_DIR = str(_STATE / "disks")
_cfg.DEFAULT_LOG_FILE = str(_STATE / "ops.jsonl")
_cfg.DEFAULT_NVMET_CACHE_FILE = str(_STATE / "nvmet-credentials.json")
_cfg.DEFAULT_BOOTSTRAP_TOKEN_FILE = str(_STATE / "bootstrap-token")
# nvmet-host 派生凭据占位文件：backend=nvmet 且文件缺失时 ensure_pki 会强制 renew
# （真实网络请求）——预建占位使 force_renew 不触发（单测走 ready 分支）
_cfg.DEFAULT_NVMET_BOOTSTRAP_TOKEN_FILE = str(_STATE / "bootstrap-nvmet.token")
Path(_cfg.DEFAULT_NVMET_BOOTSTRAP_TOKEN_FILE).write_text("placeholder.token\n", encoding="utf-8")

import app.main as agent_main  # noqa: E402
from app import routes as routes_mod  # noqa: E402


@pytest.fixture()
def fake_host():
    """内存 fake nvmet-host 客户端：记录调用序列，可注入 404/不可达。"""
    from app.nvmet import NvmetHostError

    DEFAULT_PORT = "1"

    class FakeHost:
        def __init__(self):
            self.calls: list = []
            self.ports: dict = {
                DEFAULT_PORT: {"port_id": DEFAULT_PORT, "trtype": "tcp",
                               "trsvcid": "4421", "traddr": "0.0.0.0",
                               "adrfam": "ipv4", "tsas": "tls1.3",
                               "ready": True, "subsystems": set()},
            }
            self.subsystems: dict = {}
            self.hosts: dict = {}
            self.tls_keys: set = set()
            self.unreachable = False
            self.configfs = True
            self.tls_ready = True

        def _check(self):
            if self.unreachable:
                raise NvmetHostError(0, "nvmet host unreachable: test")

        def _require_port(self, port_id):
            if port_id not in self.ports:
                raise NvmetHostError(404, f"port not found: {port_id}")

        def _require_sub(self, nqn):
            if nqn not in self.subsystems:
                raise NvmetHostError(404, f"subsystem not found: {nqn}")

        def healthz(self, timeout=None):
            self._check()
            return {"status": "ok", "configfs": self.configfs}

        def capabilities(self):
            self._check()
            port = self.ports.get(DEFAULT_PORT)
            return {"backend": "nvmet", "cd": False, "port": ({
                "port_id": port["port_id"], "trtype": port.get("trtype", "tcp"),
                "adrfam": port["adrfam"], "traddr": port["traddr"],
                "trsvcid": port["trsvcid"], "tsas": port["tsas"],
                "ready": self.tls_ready,
            } if port else None)}

        def topology(self):
            self._check()
            return {
                "ports": [{
                    "port_id": p["port_id"], "trtype": p.get("trtype", "tcp"),
                    "trsvcid": p["trsvcid"], "traddr": p["traddr"],
                    "adrfam": p["adrfam"], "tsas": p["tsas"],
                    "ready": p.get("ready", True),
                    "subsystems": sorted(p["subsystems"]),
                    "protected": p["port_id"] == DEFAULT_PORT,
                } for p in self.ports.values()],
                "subsystems": [{
                    "nqn": nqn,
                    "allow_any_host": bool(s.get("allow_any_host", False)),
                    "namespaces": [dict(ns) for _, ns in sorted(s["namespaces"].items())],
                    "ports": sorted(s["ports"]),
                    "hosts": [{"hostnqn": hn,
                               "dhchap_configured": hn in self.hosts and self.hosts[hn],
                               "tls_psk_present": (nqn, hn) in self.tls_keys}
                              for hn in sorted(s["hosts"])],
                    "controllers": list(s["controllers"]),
                } for nqn, s in self.subsystems.items()],
                "hosts": [{"hostnqn": hn, "dhchap_configured": cfg,
                           "allowed_subsystems": sorted(
                               nqn for nqn, s in self.subsystems.items() if hn in s["hosts"])}
                          for hn, cfg in self.hosts.items()],
            }

        def create_port(self, port_id, trsvcid, traddr="0.0.0.0", adrfam="ipv4"):
            self._check()
            if port_id == DEFAULT_PORT:
                raise NvmetHostError(409, "protected data-plane port")
            if port_id in self.ports:
                raise NvmetHostError(409, "port exists")
            self.calls.append(("create_port", port_id))
            self.ports[port_id] = {"port_id": port_id, "trtype": "tcp",
                                   "trsvcid": str(trsvcid),
                                   "traddr": traddr, "adrfam": adrfam,
                                   "tsas": "tls1.3", "ready": True,
                                   "subsystems": set()}
            return {"port_id": port_id}

        def delete_port(self, port_id):
            self._check()
            self._require_port(port_id)
            if port_id == DEFAULT_PORT:
                raise NvmetHostError(409, "protected data-plane port")
            if self.ports[port_id]["subsystems"]:
                raise NvmetHostError(409, "port attached")
            self.calls.append(("delete_port", port_id))
            del self.ports[port_id]
            return {"deleted": port_id}

        def create_subsystem(self, nqn):
            self._check()
            if nqn in self.subsystems:
                raise NvmetHostError(409, f"subsystem exists: {nqn}")
            self.calls.append(("create_subsystem", nqn))
            self.subsystems[nqn] = {"namespaces": {}, "hosts": set(),
                                    "ports": set(), "controllers": [],
                                    "allow_any_host": False}
            return {"nqn": nqn}

        def delete_subsystem(self, nqn):
            self._check()
            self._require_sub(nqn)
            self.calls.append(("delete_subsystem", nqn))
            for pid in list(self.subsystems[nqn]["ports"]):
                self.ports[pid]["subsystems"].discard(nqn)
            del self.subsystems[nqn]
            for key in [k for k in self.tls_keys if k[0] == nqn]:
                self.tls_keys.discard(key)
            return {"deleted": nqn}

        def create_namespace(self, nqn, nsid, backing):
            self._check()
            self._require_sub(nqn)
            if int(nsid) in self.subsystems[nqn]["namespaces"]:
                raise NvmetHostError(409, f"namespace exists: {nsid}")
            self.calls.append(("create_namespace", nqn, nsid, backing))
            self.subsystems[nqn]["namespaces"][int(nsid)] = {
                "nsid": int(nsid), "device_path": backing, "enable": True}
            return {"nsid": int(nsid), "device_path": backing}

        def enable_namespace(self, nqn, nsid):
            self._check()
            self._require_sub(nqn)
            if int(nsid) not in self.subsystems[nqn]["namespaces"]:
                raise NvmetHostError(404, f"namespace not found: {nsid}")
            self.calls.append(("enable_namespace", nqn, int(nsid)))
            self.subsystems[nqn]["namespaces"][int(nsid)]["enable"] = True
            return {"nsid": int(nsid), "enable": True}

        def set_subsystem_strict(self, nqn):
            self._check()
            self._require_sub(nqn)
            self.calls.append(("set_subsystem_strict", nqn))
            self.subsystems[nqn]["allow_any_host"] = False
            return {"nqn": nqn, "allow_any_host": False}

        def delete_namespace(self, nqn, nsid):
            self._check()
            self._require_sub(nqn)
            if int(nsid) not in self.subsystems[nqn]["namespaces"]:
                raise NvmetHostError(404, f"namespace not found: {nsid}")
            self.calls.append(("delete_namespace", nqn, nsid))
            del self.subsystems[nqn]["namespaces"][int(nsid)]
            return {"deleted": True}

        def set_host_key(self, hostnqn, secret):
            self._check()
            self.calls.append(("set_host_key", hostnqn))
            self.hosts[hostnqn] = True
            return {"hostnqn": hostnqn}

        def delete_host_key(self, hostnqn):
            self._check()
            if any(hostnqn in s["hosts"] for s in self.subsystems.values()):
                raise NvmetHostError(409, "host still granted")
            self.calls.append(("delete_host_key", hostnqn))
            self.hosts.pop(hostnqn, None)
            return {"deleted": hostnqn}

        def grant_host(self, nqn, hostnqn):
            self._check()
            self._require_sub(nqn)
            if hostnqn not in self.hosts:
                raise NvmetHostError(404, f"host not found: {hostnqn}")
            self.calls.append(("grant_host", nqn, hostnqn))
            self.subsystems[nqn]["hosts"].add(hostnqn)
            return {"granted": True}

        def revoke_host(self, nqn, hostnqn):
            self._check()
            self._require_sub(nqn)
            self.calls.append(("revoke_host", nqn, hostnqn))
            self.subsystems[nqn]["hosts"].discard(hostnqn)
            return {"revoked": True}

        def attach_port(self, nqn, port_id):
            self._check()
            self._require_sub(nqn)
            self._require_port(port_id)
            self.calls.append(("attach_port", nqn, port_id))
            self.subsystems[nqn]["ports"].add(port_id)
            self.ports[port_id]["subsystems"].add(nqn)
            return {"attached": True}

        def detach_port(self, nqn, port_id):
            self._check()
            self._require_port(port_id)
            self.calls.append(("detach_port", nqn, port_id))
            if nqn in self.subsystems:
                self.subsystems[nqn]["ports"].discard(port_id)
            self.ports[port_id]["subsystems"].discard(nqn)
            return {"detached": True}

        def set_tls_key(self, nqn, hostnqn, psk):
            self._check()
            self._require_sub(nqn)
            if not self.tls_ready:
                raise NvmetHostError(409, "TLS port disabled (NVMET_TLS_PORT_ID is empty)")
            self.calls.append(("set_tls_key", nqn, hostnqn))
            self.tls_keys.add((nqn, hostnqn))
            return {"key_serial": 1}

        def delete_tls_key(self, nqn, hostnqn):
            self._check()
            self.calls.append(("delete_tls_key", nqn, hostnqn))
            self.tls_keys.discard((nqn, hostnqn))
            return {"deleted": True}

        def get_tls_key(self, nqn, hostnqn):
            self._check()
            present = (nqn, hostnqn) in self.tls_keys
            return {"nqn": nqn, "hostnqn": hostnqn, "present": present,
                    "serials": [1] if present else []}

        def kick(self, nqn):
            self._check()
            self._require_sub(nqn)
            self.calls.append(("kick", nqn))
            return {"nqn": nqn, "kicked_ports": ["1"]}

    host = FakeHost()
    return host, host.calls


@pytest.fixture()
def backend(fake_host, tmp_path):
    """NvmetBackend + NvmeofExecutor（fake host + 独立缓存文件）。"""
    from app.nvmeof import NvmeofExecutor, NvmetBackend

    host, calls = fake_host
    disk_dir = tmp_path / "disks"
    disk_dir.mkdir()
    executor = NvmeofExecutor(host, str(disk_dir), str(tmp_path / "desired.json"),
                              default_port_id="1")
    b = NvmetBackend(host, executor, str(disk_dir), "nqn.2026-12.com.test")
    return b, executor, calls


@pytest.fixture()
def agent_client(monkeypatch, fake_host, tmp_path):
    """Agent FastAPI 端点夹具：monkeypatch 全局 backend 为 nvmet 实例（不触发 lifespan）。"""
    from app.nvmeof import NvmeofExecutor, NvmetBackend
    from fastapi.testclient import TestClient

    host, calls = fake_host
    disk_dir = tmp_path / "disks"
    disk_dir.mkdir()
    executor = NvmeofExecutor(host, str(disk_dir), str(tmp_path / "agent-desired.json"),
                              default_port_id="1")
    fake = NvmetBackend(host, executor, str(disk_dir), "nqn.2026-12.com.test")
    monkeypatch.setattr(routes_mod, "backend", fake)
    routes_mod._backend_probe_cache.update(ts=0.0, value=None)
    client = TestClient(agent_main.app, base_url="https://testserver")
    return client, fake, calls


@pytest.fixture(scope="session")
def pki_dir():
    """测试 PKI 目录（conftest 顶层生成）：NvmetHostClient 构造 SSLContext 用（请求被 mock）。"""
    return _PKI_DIR
