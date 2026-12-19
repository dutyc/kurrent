"""控制面单测夹具：TestClient + 每用例状态隔离 + TPM 身份与高层场景。"""

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient

from control_plane.app.auth import users as auth_users
from control_plane.app.core import ratelimit
from control_plane.app.trust import trust as trust_mod
from control_plane.app.core.config import settings
from control_plane.app.storage import audit as audit_store
from control_plane.app.storage import db as storage_db
from control_plane.app.main import app

TEST_TOKEN = "test-control-token"

# 共享 fake Agent 上宣告存在的母盘：放置策略要求候选节点本地确有该母盘（克隆在节点本地完成），
# 所以用例里用来克隆的母盘名必须在这里列出。
FAKE_MASTERS = ["ubuntu-24.04-master", "m", "unlabeled-master"]

# 常用测试 MAC（规范冒号格式）
MAC_A = "00:11:22:33:44:55"
MAC_B = "00:11:22:33:44:66"
MAC_C = "00:11:22:33:44:77"
MAC_D = "00:11:22:33:44:88"


@pytest.fixture()
def client():
    """TestClient：每个用例前重建状态库 + 清空 dnsmasq 投影与挑战 nonce，保证用例互不污染。"""
    db = settings.db_file
    audit_db = settings.audit_db_file
    audit_store.reset()
    for f in (db, Path(f"{db}-wal"), Path(f"{db}-shm"),
              audit_db, Path(f"{audit_db}-wal"), Path(f"{audit_db}-shm")):
        f.unlink(missing_ok=True)
    storage_db.initialize()
    audit_store.initialize()
    auth_users.ensure_admin(settings.admin_cn)
    settings.dnsmasq_hosts_file.unlink(missing_ok=True)
    trust_mod._nonce_consumed.clear()
    ratelimit.reset()
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def auth_headers():
    """控制面 API 鉴权头：测试环境为开发模式（KURRENT_CP_INSECURE=1，见 tests/conftest.py），
    该头不被校验；保留以贴近真实请求形态。认证器链本身的断言见 test_auth.py。"""
    return {"Authorization": f"Bearer {TEST_TOKEN}"}


def _tpm2b(payload: bytes) -> bytes:
    return len(payload).to_bytes(2, "big") + payload


def build_quote(extra_data: bytes, digest: bytes) -> bytes:
    """按 TPMS_ATTEST 构造 quote（PCR 0/2/4/7，SHA-256）。"""
    bitmap = bytes([0x95, 0x00, 0x00])
    body = (0xFF544347).to_bytes(4, "big") + (0x8018).to_bytes(2, "big")
    body += _tpm2b(b"\x00\x0b" + b"\xaa" * 32)
    body += _tpm2b(extra_data)
    body += bytes(17)
    body += (0).to_bytes(8, "big")
    body += (1).to_bytes(4, "big")
    body += (0x000B).to_bytes(2, "big") + bytes([len(bitmap)]) + bitmap
    body += _tpm2b(digest)
    return body


@pytest.fixture()
def tpm_identity():
    """TPM AK 测试身份：SPKI 公钥 + TPM2B_NAME + 按 TPM 2.0 结构构造的 quote 签名。

    quote 用真实 ECDSA 密钥签名，结构按 TPMS_ATTEST 逐字节构造；真实 TPM 的端到端
    验证在 swtpm 环境单独进行。
    """
    priv = ec.generate_private_key(ec.SECP256R1())
    ak_public = priv.public_key().public_bytes(
        Encoding.DER, PublicFormat.SubjectPublicKeyInfo).hex()
    ak_name = (b"\x00\x0b" + hashlib.sha256(bytes.fromhex(ak_public)).digest()).hex()
    ek_public_fingerprint = hashlib.sha256(b"test-ek-public").hexdigest()
    ek_cert_fingerprint = hashlib.sha256(b"test-ek-cert").hexdigest()
    default_digest = "ab" * 32

    def quote(nonce: str, digest: str = default_digest) -> dict:
        blob = build_quote(nonce.encode(), bytes.fromhex(digest))
        signature = priv.sign(blob, ec.ECDSA(hashes.SHA256()))
        return {"quote": blob.hex(), "quote_sig": signature.hex(), "pcr_digest": digest}

    return {
        "ak_public": ak_public,
        "ak_name": ak_name,
        "ak_type": "ecc_p256",
        "ek_public_fingerprint": ek_public_fingerprint,
        "ek_cert_fingerprint": ek_cert_fingerprint,
        "digest": default_digest,
        "quote": quote,
        "report_params": {
            "ak_public": ak_public,
            "ak_name": ak_name,
            "ak_type": "ecc_p256",
            "ek_public_fingerprint": ek_public_fingerprint,
            "ek_cert_fingerprint": ek_cert_fingerprint,
            "sb": "1",
        },
    }


@pytest.fixture()
def signed_boot_vars(client, tpm_identity):
    """按真实引导链取 nonce → TPM quote 签名 → 请求 /boot-vars（凭据注入必须验签）。"""
    def _get(mac: str, hostname: str | None = None, format_: str = "ipxe",
             digest: str | None = None):
        res = client.get("/devices/challenge", params={"mac": mac})
        assert res.status_code == 200, res.text
        nonce = next(l[len("set nonce "):] for l in res.text.splitlines()
                     if l.startswith("set nonce "))
        signed = tpm_identity["quote"](nonce, digest or tpm_identity["digest"])
        params = {"mac": mac, "nonce": nonce, "quote": signed["quote"],
                  "quote_sig": signed["quote_sig"], "format": format_}
        if hostname:
            params["hostname"] = hostname
        return client.get("/boot-vars", params=params)
    return _get


@pytest.fixture()
def register_claimed_device(client, auth_headers, tpm_identity):
    """高层场景：开注册窗口 → report 上报（带 TPM AK）→ 设备认领入池。"""
    def _register(mac: str) -> dict:
        res = client.post("/settings/enrollment-window", json={"ttl_minutes": 30}, headers=auth_headers)
        assert res.status_code == 201
        res = client.get("/devices/report",
                         params={"mac": mac, **tpm_identity["report_params"]})
        assert res.status_code == 200
        dev = client.get(f"/devices/{mac}", headers=auth_headers)
        assert dev.status_code == 200
        assert dev.json()["state"] == "pooled"
        assert dev.json()["identity"]["ak_public"] == tpm_identity["ak_public"]
        return dev.json()
    return _register


@pytest.fixture()
def claimed_manual_device(client, auth_headers, tpm_identity):
    """手工登记设备并在窗口期内认领 TPM AK（identity 就绪，可绑定）。"""
    def _make(mac: str, **fields) -> dict:
        res = client.post("/devices", json={"mac": mac, **fields}, headers=auth_headers)
        assert res.status_code == 201, res.text
        res = client.post("/settings/enrollment-window",
                          json={"ttl_minutes": 30}, headers=auth_headers)
        assert res.status_code in (201, 409), res.text  # 已开则复用
        res = client.get("/devices/report",
                         params={"mac": mac, **tpm_identity["report_params"]})
        assert res.status_code == 200, res.text
        return client.get(f"/devices/{mac}", headers=auth_headers).json()
    return _make


def fake_push_result(worker_id, secret, sub_nqns, host_nqns, tls_psk=None,
                     generation=0) -> dict:
    """测试用 Agent 推送回执：按 sub × host 回报 TLS 应用数量。"""
    expected = len(sub_nqns) * len(host_nqns) if (tls_psk or secret is None) else 0
    return {
        "worker_id": worker_id,
        "secret": bool(secret),
        "tls_applied": expected if secret else 0,
        "tls_expected": expected,
        "tls_revoked": expected if secret is None else 0,
    }


@pytest.fixture()
def mock_agent_client(monkeypatch):
    """外置 Agent 客户端：patch AgentRegistry.client → 内存 fake client。

    用例内先 POST /agents 注册（role.disk=true）即可走完整建盘/删盘/放置链路
    （放置策略内部 healthz/capabilities/list_masters/list_luns 同样命中 fake）。
    """
    from control_plane.app.fleet.registry import registry as agents

    nvme_fake = FakeNvmetAgentClient()
    fake = SimpleNamespace(
        nvme=nvme_fake,
        nvmeof_state=nvme_fake.nvmeof_state,
        nvmeof_apply=nvme_fake.nvmeof_apply,
        nvmeof_action=nvme_fake.nvmeof_action,
        healthz=lambda: {"status": "ok"},
        capabilities=lambda: {"base_nqn": "nqn.2026-07.com.test", "cd": False, "backend": "stgt"},
        create_disk=lambda iqn, filename, **kw: {"iqn": iqn, "backing": f"/srv/iscsi/{filename}"},
        create_cd=lambda iso, iqn: {"iqn": iqn, "backing": iso},
        delete_lun=lambda iqn, delete_file=False: {"deleted": iqn},
        list_luns=lambda: [],
        disk_status=lambda: [],
        list_masters=lambda: {"masters": [{"name": name} for name in FAKE_MASTERS]},
        scan=lambda: {"created": [], "skipped": []},
        set_credential=fake_push_result,
        credential_status=lambda worker_id, sub_nqns, host_nqns: {
            "worker_id": worker_id,
            "keys": [{"sub_nqn": s, "host_nqn": h, "present": True}
                     for s in sub_nqns for h in host_nqns],
            "present_all": bool(sub_nqns and host_nqns),
        },
    )
    monkeypatch.setattr(agents, "client", lambda agent: fake)
    return fake


class FakeNvmetAgentClient:
    """运维资源协议的内存 nvmet Agent：按期望快照收敛并返回 observed 状态。"""

    def __init__(self, agent_id: str = "a1b2c3d4e5f6"):
        self.agent_id = agent_id
        self.snapshot: dict = {}
        self.accepted_revision = 0
        self.applied_revision = 0
        self.kicks: list[str] = []
        self.fail_error: tuple[int, str] | None = None
        self.apply_steps: list[dict] = []
        self.apply_error: str = ""
        self.psk_present: bool = True
        self.steps: list[dict] = []
        self.last_result_status: str = "ok"
        self.apply_count = 0
        self.default_port = {"port_id": "1", "trsvcid": "4421", "traddr": "0.0.0.0",
                             "adrfam": "ipv4", "tsas": "tls1.3"}

    def healthz(self, **kw):
        return {"status": "ok", "backend": "nvmet", "backend_ready": True}

    def capabilities(self):
        return {"backend": "nvmet", "cd": False, "base_nqn": "nqn.2026-07.com.test",
                "port": dict(self.default_port)}

    def list_masters(self):
        return {"masters": [{"name": name} for name in FAKE_MASTERS]}

    def _observed(self):
        snap = self.snapshot or {}
        def active(key):
            return [x for x in snap.get(key, []) if not x.get("deleted")]
        links = active("port_links")
        grants = active("grants")
        namespaces = active("namespaces")
        ports = {self.default_port["port_id"]: {
            **self.default_port, "protected": True,
            "ready": True,
            "subsystems": sorted({l["nqn"] for l in links
                                  if l["port_id"] == self.default_port["port_id"]}),
        }}
        for p in active("ports"):
            ports[p["port_id"]] = {
                "port_id": p["port_id"], "trsvcid": p.get("trsvcid", ""),
                "traddr": p.get("traddr", ""), "adrfam": p.get("adrfam", "ipv4"),
                "tsas": "tls1.3", "ready": True, "protected": False,
                "subsystems": sorted({l["nqn"] for l in links if l["port_id"] == p["port_id"]}),
            }
        subs = []
        for s in active("subsystems"):
            nqn = s["nqn"]
            subs.append({
                "nqn": nqn,
                "allow_any_host": False,
                "namespaces": [{
                    "nsid": n["nsid"], "enable": True,
                    "device_path": f"/srv/nvmet-disks/{n['volume']}",
                    "volume": n["volume"],
                } for n in namespaces if n["nqn"] == nqn],
                "ports": sorted({l["port_id"] for l in links if l["nqn"] == nqn}),
                "hosts": [{
                    "hostnqn": g["hostnqn"], "dhchap_configured": True,
                    "tls_psk_present": self.psk_present,
                } for g in grants if g["nqn"] == nqn],
                "controllers": [{"id": "ctrl-1"}] if any(
                    g["nqn"] == nqn for g in grants) else [],
            })
        return {
            "observed_at": "2026-12-16T00:00:00+00:00",
            "boot_id": "test-boot",
            "capabilities": self.capabilities(),
            "ports": list(ports.values()),
            "subsystems": subs,
            "hosts": [{"hostnqn": h["hostnqn"], "dhchap_configured": True,
                       "allowed_subsystems": sorted(
                           g["nqn"] for g in grants if g["hostnqn"] == h["hostnqn"])}
                      for h in active("hosts")],
            "volumes": [{"name": v["name"], "size": 1024, "allocated_bytes": 4096,
                           "master": False} for v in active("volumes")],
            "executor": {
                "desired_revision": self.accepted_revision,
                "applied_revision": self.applied_revision,
                "cache_loaded": bool(self.snapshot),
                "last_sync_at": "2026-12-16T00:00:00+00:00",
                "last_error": "",
                "last_result": {"status": self.last_result_status, "steps": self.steps},
            },
        }

    def nvmeof_state(self):
        from control_plane.app.fleet.client import AgentAPIError
        if self.fail_error is not None and self.fail_error[0] in (0, 503):
            code, detail = self.fail_error
            raise AgentAPIError(self.agent_id, code, detail)
        return self._observed()

    def _merge_foreign(self, old: dict, new: dict) -> dict:
        """与真实 Agent 一致：未在期望快照中出现、也无墓碑的对象保留为 foreign。"""
        keys = {
            "ports": lambda x: x.get("port_id"),
            "volumes": lambda x: x.get("name"),
            "subsystems": lambda x: x.get("nqn"),
            "namespaces": lambda x: (x.get("nqn"), x.get("nsid")),
            "hosts": lambda x: x.get("hostnqn"),
            "grants": lambda x: (x.get("nqn"), x.get("hostnqn")),
            "port_links": lambda x: (x.get("port_id"), x.get("nqn")),
        }
        merged = dict(new)
        for key, fn in keys.items():
            cur = list(new.get(key, []))
            seen = {fn(x) for x in cur}
            for item in old.get(key, []):
                if fn(item) not in seen:
                    cur.append(dict(item))
            merged[key] = cur
        return merged

    def nvmeof_apply(self, snap):
        from control_plane.app.fleet.client import AgentAPIError
        if self.fail_error is not None:
            code, detail = self.fail_error
            raise AgentAPIError(self.agent_id, code, detail)
        rev = int(snap.get("revision") or 0)
        if rev < self.accepted_revision:
            raise AgentAPIError(self.agent_id, 409,
                                f"stale revision {rev}; accepted {self.accepted_revision}")
        snap = self._merge_foreign(self.snapshot or {}, snap)
        self.snapshot = snap
        self.accepted_revision = rev
        self.apply_count += 1
        if self.apply_steps or self.apply_error:
            self.steps = list(self.apply_steps)
            return {"status": "partial", "error": self.apply_error,
                    "steps": list(self.apply_steps), "revision": rev,
                    "operation_id": snap.get("operation_id", ""),
                    "state": self._observed()}
        self.applied_revision = rev
        self.steps = []
        return {"status": "ok", "error": "", "steps": [], "revision": rev,
                "operation_id": snap.get("operation_id", ""), "state": self._observed()}

    def nvmeof_action(self, action, **kw):
        from control_plane.app.fleet.client import AgentAPIError
        if self.fail_error is not None:
            code, detail = self.fail_error
            raise AgentAPIError(self.agent_id, code, detail)
        if action != "kick":
            raise AgentAPIError(self.agent_id, 400, f"unsupported action: {action}")
        nqn = kw.get("subsystem") or ""
        self.kicks.append(nqn)
        return {"status": "ok", "action": "kick", "subsystem": nqn}


@pytest.fixture()
def nvmet_agent_client(monkeypatch):
    """nvmet 资源协议 fake Agent；可在用例里改 fail_error 模拟不可达/失败。"""
    from control_plane.app.fleet.registry import registry as agents
    fake = FakeNvmetAgentClient()
    monkeypatch.setattr(agents, "client", lambda agent: fake)
    return fake
