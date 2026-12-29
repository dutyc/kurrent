"""Agent nvmet 后端单测：宿主客户端、全局期望快照执行器、缓存恢复与资源 HTTP 接口。"""

import hashlib
import json
import os
import stat

import pytest

BASE_NQN = "nqn.2026-12.com.test"
NQN = BASE_NQN + ":worker-01.ubuntu"
HOST_NQN = BASE_NQN + ":host.worker-01"
SECRET = "DHHC-1:01:" + "A" * 48
TLS_PSK = "ab" * 32


class _FakeResponse:
    def __init__(self, payload: bytes, status: int = 200):
        self._payload = payload
        self.status = status

    def read(self):
        return self._payload


class _FakeConnection:
    last = None
    default_payload = b'{"ok": true}'
    default_status = 200
    request_error = None

    def __init__(self, socket_path, context, timeout, expected_cn=None):
        self.socket_path = socket_path
        self.context = context
        self.timeout = timeout
        self.expected_cn = expected_cn
        self.request_args = None
        self.closed = False
        _FakeConnection.last = self

    def request(self, method, path, body=None, headers=None):
        if _FakeConnection.request_error is not None:
            raise _FakeConnection.request_error
        self.request_args = {"method": method, "path": path,
                             "body": body, "headers": headers or {}}

    def getresponse(self):
        return _FakeResponse(_FakeConnection.default_payload, _FakeConnection.default_status)

    def close(self):
        self.closed = True


def test_host_client_uds_uses_hexchora_nvmet_host_identity(monkeypatch):
    """UDS mTLS 以 hexchora-nvmet-host 作为服务端身份（SAN/SNI），不再使用 127.0.0.1。"""
    from app import nvmet

    calls = {}

    class FakeSock:
        def settimeout(self, timeout):
            calls["timeout"] = timeout

        def connect(self, path):
            calls["path"] = path

        def close(self):
            calls["closed"] = True

    class FakeContext:
        def wrap_socket(self, sock, server_hostname=None):
            calls["server_hostname"] = server_hostname

            class Peer:
                def getpeercert(self):
                    return {"subject": ((("commonName", "nvmet-0123456789ae"),),)}

            return Peer()

    monkeypatch.setattr(nvmet.socket, "socket", lambda *args, **kwargs: FakeSock())
    conn = nvmet._UnixHTTPSConnection(
        "/run/hexchora/nvmet/nvmet-host.sock", FakeContext(), 5.0, "nvmet-0123456789ae")
    assert conn.host == "hexchora-nvmet-host"
    conn.connect()
    assert calls["server_hostname"] == "hexchora-nvmet-host"
    assert calls["path"] == "/run/hexchora/nvmet/nvmet-host.sock"


def test_host_client_request(monkeypatch, pki_dir):
    from app import nvmet

    _FakeConnection.default_payload = b'{"nqn":"x"}'
    _FakeConnection.default_status = 200
    _FakeConnection.request_error = None
    monkeypatch.setattr(nvmet, "_UnixHTTPSConnection", _FakeConnection)
    client = nvmet.NvmetHostClient("/run/hexchora/nvmet/nvmet-host.sock", pki_dir)
    assert client.create_subsystem(NQN) == {"nqn": "x"}
    conn = _FakeConnection.last
    assert conn.request_args["method"] == "POST"
    assert conn.request_args["path"] == "/subsystems"
    assert json.loads(conn.request_args["body"]) == {"nqn": NQN}
    assert conn.expected_cn == "nvmet-0123456789ae"
    assert "X-Hexchora-Operation-Id" not in conn.request_args["headers"]
    with nvmet.operation_context("op-42"):
        client.create_subsystem(NQN)
    assert _FakeConnection.last.request_args["headers"]["X-Hexchora-Operation-Id"] == "op-42"
    assert conn.closed


def test_host_client_path_and_body(monkeypatch, pki_dir):
    from app import nvmet

    _FakeConnection.default_payload = b"{}"
    _FakeConnection.default_status = 200
    _FakeConnection.request_error = None
    monkeypatch.setattr(nvmet, "_UnixHTTPSConnection", _FakeConnection)
    client = nvmet.NvmetHostClient("/run/hexchora/nvmet/nvmet-host.sock", pki_dir)
    client.grant_host(NQN, HOST_NQN)
    assert _FakeConnection.last.request_args["path"] == f"/subsystems/{NQN.replace(':', '%3A').replace('/', '%2F')}/hosts"
    assert json.loads(_FakeConnection.last.request_args["body"]) == {"hostnqn": HOST_NQN}
    client.attach_port(NQN, "2")
    assert _FakeConnection.last.request_args["method"] == "PUT"
    assert _FakeConnection.last.request_args["path"].endswith("/ports/2")
    client.set_tls_key(NQN, HOST_NQN, TLS_PSK)
    assert json.loads(_FakeConnection.last.request_args["body"]) == {
        "hostnqn": HOST_NQN, "psk": TLS_PSK}


def test_host_client_create_port_derives_traddr(monkeypatch, pki_dir):
    from app import nvmet

    _FakeConnection.default_payload = b"{}"
    _FakeConnection.default_status = 200
    _FakeConnection.request_error = None
    monkeypatch.setattr(nvmet, "_UnixHTTPSConnection", _FakeConnection)
    client = nvmet.NvmetHostClient("/run/hexchora/nvmet/nvmet-host.sock", pki_dir)
    client.create_port("3", "4422", adrfam="ipv6")
    assert json.loads(_FakeConnection.last.request_args["body"]) == {
        "port_id": "3", "trsvcid": "4422", "traddr": "::", "adrfam": "ipv6"}
    client.create_port("4", "4423", traddr="", adrfam="ipv4")
    assert json.loads(_FakeConnection.last.request_args["body"])["traddr"] == "0.0.0.0"
    client.create_port("5", "4424", "127.0.0.1", "ipv4")
    assert json.loads(_FakeConnection.last.request_args["body"]) == {
        "port_id": "5", "trsvcid": "4424", "traddr": "127.0.0.1", "adrfam": "ipv4"}


def test_host_client_http_error_and_unreachable(monkeypatch, pki_dir):
    from app import nvmet

    _FakeConnection.default_payload = b'{"detail":"subsystem exists"}'
    _FakeConnection.default_status = 409
    _FakeConnection.request_error = None
    monkeypatch.setattr(nvmet, "_UnixHTTPSConnection", _FakeConnection)
    with pytest.raises(nvmet.NvmetHostError) as exc:
        nvmet.NvmetHostClient("/run/x.sock", pki_dir).create_subsystem(NQN)
    assert exc.value.status == 409 and "subsystem exists" in exc.value.detail
    _FakeConnection.request_error = ConnectionRefusedError("socket missing")
    with pytest.raises(nvmet.NvmetHostError) as exc:
        nvmet.NvmetHostClient("/run/x.sock", pki_dir).healthz()
    assert exc.value.status == 0


def _snapshot(revision=1, **over):
    snap = {
        "revision": revision, "operation_id": "op-1",
        "ports": [],
        "volumes": [{"name": "worker-01.ubuntu.img", "size": "1M", "master": "", "deleted": False}],
        "subsystems": [{"nqn": NQN, "deleted": False}],
        "namespaces": [{"nqn": NQN, "nsid": 1, "volume": "worker-01.ubuntu.img", "deleted": False}],
        "hosts": [{"hostnqn": HOST_NQN, "secret": SECRET, "tls_psk": TLS_PSK,
                   "generation": 1, "deleted": False}],
        "grants": [{"nqn": NQN, "hostnqn": HOST_NQN, "deleted": False}],
        "port_links": [{"port_id": "1", "nqn": NQN, "deleted": False}],
    }
    snap.update(over)
    return snap


def test_executor_apply_converges_full_topology(backend, fake_host):
    b, ex, calls = backend
    host, _ = fake_host
    res = b.apply(_snapshot())
    assert res["status"] == "ok", res
    assert os.path.isfile(os.path.join(b.disk_dir, "worker-01.ubuntu.img"))
    assert ("create_subsystem", NQN) in calls
    assert ("create_namespace", NQN, 1, os.path.join(b.disk_dir, "worker-01.ubuntu.img")) in calls
    assert ("set_host_key", HOST_NQN) in calls
    assert ("grant_host", NQN, HOST_NQN) in calls
    assert ("set_tls_key", NQN, HOST_NQN) in calls
    assert ("attach_port", NQN, "1") in calls
    state = b.state()
    sub = state["subsystems"][0]
    assert sub["nqn"] == NQN and sub["namespaces"][0]["volume"] == "worker-01.ubuntu.img"
    assert state["hosts"][0]["hostnqn"] == HOST_NQN
    assert state["executor"]["applied_revision"] == 1
    assert stat.S_IMODE(os.stat(ex.cache_file).st_mode) == 0o600
    cached = json.loads(open(ex.cache_file).read())
    assert cached["revision"] == 1
    assert cached["desired"]["hosts"][0]["secret"] == SECRET
    # 审计不含明文密钥
    from app.oplog import oplog as oplog_mod
    assert SECRET not in json.dumps(oplog_mod.read(), ensure_ascii=False)
    assert TLS_PSK not in json.dumps(oplog_mod.read(), ensure_ascii=False)


def test_executor_is_idempotent(backend):
    b, ex, calls = backend
    assert b.apply(_snapshot())["status"] == "ok"
    before = len(calls)
    assert b.apply(_snapshot(revision=1))["status"] == "ok"
    assert len(calls) == before
    assert ex.metadata()["desired_revision"] == 1


def test_executor_rejects_stale_revision(backend):
    from fastapi import HTTPException

    b, _, calls = backend
    assert b.apply(_snapshot(revision=2))["status"] == "ok"
    with pytest.raises(HTTPException) as exc:
        b.apply(_snapshot(revision=1))
    assert exc.value.status_code == 409


def test_executor_validation_rejects_duplicates_bad_psk_and_plain_no_secret(backend):
    from fastapi import HTTPException

    b, _, calls = backend
    bad = _snapshot()
    bad["subsystems"].append({"nqn": NQN, "deleted": False})
    with pytest.raises(HTTPException) as exc:
        b.apply(bad)
    assert exc.value.status_code == 400
    bad = _snapshot()
    bad["hosts"][0]["tls_psk"] = "xyz"
    with pytest.raises(HTTPException):
        b.apply(bad)
    bad = _snapshot()
    bad["hosts"][0]["secret"] = ""
    with pytest.raises(HTTPException):
        b.apply(bad)
    assert not calls


def test_executor_delete_order_and_tombstones(backend, fake_host):
    b, ex, calls = backend
    host, _ = fake_host
    assert b.apply(_snapshot())["status"] == "ok"
    tomb = _snapshot(revision=2)
    for key in ("volumes", "subsystems", "namespaces", "hosts", "grants", "port_links"):
        tomb[key][0]["deleted"] = True
    res = b.apply(tomb)
    assert res["status"] == "ok", res
    assert not os.path.exists(os.path.join(b.disk_dir, "worker-01.ubuntu.img"))
    assert host.subsystems == {} and host.hosts == {} and host.tls_keys == set()
    state = b.state()
    assert state["subsystems"] == [] and state["hosts"] == []
    assert state["executor"]["applied_revision"] == 2


def test_executor_refuses_delete_referenced_volume(backend):
    b, ex, calls = backend
    assert b.apply(_snapshot())["status"] == "ok"
    snap = _snapshot(revision=2)
    snap["volumes"][0]["deleted"] = True
    res = b.apply(snap)
    assert res["status"] == "partial"
    assert any(s["kind"] == "volume" and s["action"] == "delete" and s["status"] == "failed"
               for s in res["steps"])
    assert ex.metadata()["applied_revision"] == 1


def test_executor_restart_replays_cached_snapshot(backend, fake_host, tmp_path):
    from app.nvmeof import NvmeofExecutor, NvmetBackend

    b, ex, calls = backend
    assert b.apply(_snapshot())["status"] == "ok"
    host2, calls2 = fake_host
    host2.subsystems.clear(); host2.hosts.clear(); host2.tls_keys.clear()
    host2.ports["1"]["subsystems"].clear()
    ex2 = NvmeofExecutor(host2, b.disk_dir, ex.cache_file, default_port_id="1")
    b2 = NvmetBackend(host2, ex2, b.disk_dir, BASE_NQN)
    assert ex2.metadata()["cache_loaded"] is True
    res = b2.reconcile()
    assert res["status"] == "ok", res
    assert NQN in host2.subsystems and HOST_NQN in host2.hosts
    assert (NQN, HOST_NQN) in host2.tls_keys


def test_executor_host_unreachable_keeps_desired_and_returns_partial(backend, fake_host):
    b, ex, _ = backend
    host, _ = fake_host
    host.unreachable = True
    res = b.apply(_snapshot(revision=3))
    assert res["status"] == "failed"
    assert "unreachable" in res["error"]
    assert ex.metadata()["desired_revision"] == 3
    assert ex.metadata()["applied_revision"] == 0
    host.unreachable = False
    assert b.reconcile()["status"] == "ok"
    assert ex.metadata()["applied_revision"] == 3


def test_executor_tls_unavailable_is_partial(backend, fake_host):
    b, ex, _ = backend
    host, _ = fake_host
    host.tls_ready = False
    res = b.apply(_snapshot())
    assert res["status"] == "partial"
    assert ("grant", f"{NQN}/{HOST_NQN}", "set-tls-key") in [
        (s["kind"], s["id"], s["action"]) for s in res["steps"] if s["status"] == "failed"
    ] or "TLS" in res["error"]


def test_executor_kick_action(backend):
    from fastapi import HTTPException

    b, ex, calls = backend
    assert b.apply(_snapshot())["status"] == "ok"
    res = b.action("kick", {"subsystem": NQN}, "op-kick")
    assert res["status"] == "ok"
    assert ("kick", NQN) in calls
    with pytest.raises(HTTPException) as exc:
        b.action("boom", {}, "op")
    assert exc.value.status_code == 400


def test_executor_kick_error_status_mapping(backend, fake_host):
    from fastapi import HTTPException

    b, ex, calls = backend
    host, _ = fake_host
    res = b.action("kick", {"subsystem": NQN}, "op-missing")
    assert res["status"] == "ok"
    assert res["subsystem"] == NQN
    assert res["result"].get("kicked_ports") == []
    with pytest.raises(HTTPException) as exc:
        b.action("boom", {}, "op")
    assert exc.value.status_code == 400
    host.unreachable = True
    with pytest.raises(HTTPException) as exc:
        b.action("kick", {"subsystem": NQN}, "op-down")
    assert exc.value.status_code == 503


def test_agent_resource_routes(agent_client):
    client, b, calls = agent_client
    res = client.put("/nvmeof/desired", json=_snapshot())
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "ok"
    state = client.get("/nvmeof/state").json()
    assert state["subsystems"][0]["nqn"] == NQN
    assert state["volumes"][0]["name"] == "worker-01.ubuntu.img"
    kick = client.post("/nvmeof/actions", json={"action": "kick", "operation_id": "op-2",
                                                "subsystem": NQN})
    assert kick.status_code == 200
    assert ("kick", NQN) in calls


def test_agent_legacy_nvmet_routes_rejected(agent_client):
    client, b, calls = agent_client
    assert client.post("/credential", json={"worker_id": "w"}).status_code == 409
    assert client.post("/credential/status", json={"worker_id": "w"}).status_code == 409
    assert client.get("/lun").status_code == 409
    assert client.post("/lun/disk", json={"iqn": "iqn.x:y", "size": "1M"}).status_code == 409
    assert client.post("/lun/cd", json={"iso": "x.iso"}).status_code == 409
    assert client.post("/lun/scan").status_code == 409
    assert client.delete("/lun", params={"iqn": "iqn.x:y"}).status_code == 409
    assert client.get("/lun/status").status_code == 409


def test_agent_healthz_executor_metadata(agent_client):
    client, b, _ = agent_client
    body = client.get("/healthz").json()
    assert body["backend"] == "nvmet" and body["backend_ready"] is True
    assert "executor" in body
    b.host.unreachable = True
    b.host  # probe TTL cache may hold prior result; clear it through routes cache
    from app import routes as routes_mod
    routes_mod._backend_probe_cache.update(ts=0.0, value=None)
    body = client.get("/healthz").json()
    assert body["backend_ready"] is False and "unreachable" in body["backend_detail"]


def test_verify_client_cert_requires_tls():
    from fastapi import HTTPException
    from app import routes as routes_mod

    class _Plain:
        scope = {"scheme": "http"}

    class _TLS:
        scope = {"scheme": "https"}

    with pytest.raises(HTTPException) as exc:
        routes_mod.verify_client_cert(_Plain())
    assert exc.value.status_code == 401
    routes_mod.verify_client_cert(_TLS())


def test_executor_retries_tls_psk_after_partial_credential_rotation(backend, fake_host, monkeypatch):
    """host key 已更新但 TLS-PSK 失败时，下一次对账必须重试失败的目标 PSK。"""
    from app.nvmet import NvmetHostError

    b, ex, calls = backend
    host, _ = fake_host
    assert b.apply(_snapshot())["status"] == "ok"
    secret2 = "DHHC-1:01:" + "B" * 48
    psk2 = "cd" * 32
    snap = _snapshot(revision=2, hosts=[{
        "hostnqn": HOST_NQN, "secret": secret2, "tls_psk": psk2,
        "generation": 2, "deleted": False,
    }])
    original = host.set_tls_key
    attempts: list[str] = []

    def flaky(nqn, hostnqn, psk):
        attempts.append(psk)
        if len(attempts) == 1:
            raise NvmetHostError(500, "keyring temporary failure")
        return original(nqn, hostnqn, psk)

    monkeypatch.setattr(host, "set_tls_key", flaky)
    res = b.apply(snap)
    assert res["status"] == "partial"
    assert attempts == [psk2]
    res = b.reconcile()
    assert res["status"] == "ok", res
    assert attempts == [psk2, psk2]


def test_executor_persists_grant_tls_digest_across_restart(backend, fake_host):
    from app.nvmeof import NvmeofExecutor, NvmetBackend

    b, ex, calls = backend
    host, _ = fake_host
    assert b.apply(_snapshot())["status"] == "ok"
    cache_text = open(ex.cache_file, encoding="utf-8").read()
    cached = json.loads(cache_text)
    assert TLS_PSK not in json.dumps(cached["grant_tls"])
    entry = cached["grant_tls"][f"{NQN}\x00{HOST_NQN}"]
    assert entry["generation"] == 1
    assert entry["psk_sha256"] == hashlib.sha256(TLS_PSK.encode()).hexdigest()
    assert sum(1 for c in calls if c[0] == "set_tls_key") == 1

    ex2 = NvmeofExecutor(host, b.disk_dir, ex.cache_file, default_port_id="1")
    b2 = NvmetBackend(host, ex2, b.disk_dir, BASE_NQN)
    res = b2.reconcile()
    assert res["status"] == "ok", res
    assert sum(1 for c in calls if c[0] == "set_tls_key") == 1


def test_executor_reconcile_persists_grant_tls_digest_on_partial(
        backend, fake_host, monkeypatch):
    from app.nvmeof import NvmeofExecutor, NvmetBackend
    from app.nvmet import NvmetHostError

    b, ex, calls = backend
    host, _ = fake_host
    assert b.apply(_snapshot())["status"] == "ok"
    cached = json.loads(open(ex.cache_file, encoding="utf-8").read())
    cached["grant_tls"] = {}
    open(ex.cache_file, "w", encoding="utf-8").write(json.dumps(cached))

    host.tls_keys.clear()
    host.subsystems[NQN]["ports"].clear()
    host.ports["1"]["subsystems"].clear()

    def fail_attach(nqn, port_id):
        raise NvmetHostError(500, "temporary attach failure")

    monkeypatch.setattr(host, "attach_port", fail_attach)
    ex2 = NvmeofExecutor(host, b.disk_dir, ex.cache_file, default_port_id="1")
    b2 = NvmetBackend(host, ex2, b.disk_dir, BASE_NQN)
    res = b2.reconcile()
    assert res["status"] == "partial", res
    saved = json.loads(open(ex.cache_file, encoding="utf-8").read())
    entry = saved["grant_tls"][f"{NQN}\x00{HOST_NQN}"]
    assert entry["generation"] == 1
    assert entry["psk_sha256"] == hashlib.sha256(TLS_PSK.encode()).hexdigest()


def test_executor_prunes_grant_tls_for_removed_grants(backend, fake_host):
    b, ex, calls = backend
    host, _ = fake_host
    assert b.apply(_snapshot())["status"] == "ok"
    assert f"{NQN}\x00{HOST_NQN}" in json.loads(
        open(ex.cache_file, encoding="utf-8").read())["grant_tls"]

    host.subsystems[NQN]["hosts"].discard(HOST_NQN)
    snap = _snapshot(revision=2)
    snap["grants"][0]["deleted"] = True
    res = b.apply(snap)
    assert res["status"] == "ok", res
    assert f"{NQN}\x00{HOST_NQN}" not in json.loads(
        open(ex.cache_file, encoding="utf-8").read())["grant_tls"]


def test_executor_reapplies_tls_key_on_credential_rotation(backend):
    b, ex, calls = backend
    assert b.apply(_snapshot())["status"] == "ok"
    host_before = sum(1 for c in calls if c[0] == "set_host_key")
    tls_before = sum(1 for c in calls if c[0] == "set_tls_key")
    secret2 = "DHHC-1:01:" + "B" * 48
    psk2 = "cd" * 32
    snap = _snapshot(revision=2, hosts=[{
        "hostnqn": HOST_NQN, "secret": secret2, "tls_psk": psk2,
        "generation": 2, "deleted": False,
    }])
    res = b.apply(snap)
    assert res["status"] == "ok", res
    assert sum(1 for c in calls if c[0] == "set_host_key") == host_before + 1
    assert sum(1 for c in calls if c[0] == "set_tls_key") == tls_before + 1


def test_executor_repairs_strict_acl_and_disabled_namespace(backend, fake_host):
    b, ex, calls = backend
    host, _ = fake_host
    assert b.apply(_snapshot())["status"] == "ok"
    host.subsystems[NQN]["allow_any_host"] = True
    host.subsystems[NQN]["namespaces"][1]["enable"] = False
    res = b.apply(_snapshot(revision=2))
    assert res["status"] == "ok", res
    assert ("set_subsystem_strict", NQN) in calls
    assert ("enable_namespace", NQN, 1) in calls
    assert host.subsystems[NQN]["allow_any_host"] is False
    assert host.subsystems[NQN]["namespaces"][1]["enable"] is True


def test_host_client_context_errors_are_nvmet_host_errors(tmp_path, pki_dir):
    import shutil

    from app import nvmet

    dst = tmp_path / "pki"
    shutil.copytree(pki_dir, dst)
    (dst / "client.crt").unlink()
    with pytest.raises(nvmet.NvmetHostError) as exc:
        nvmet.NvmetHostClient("/run/x.sock", dst).healthz()
    assert exc.value.status == 0
    assert "TLS credentials unavailable" in exc.value.detail


def test_executor_validation_rejects_bad_volume_and_port_before_accept(backend):
    from fastapi import HTTPException

    b, ex, calls = backend
    cases = []
    snap = _snapshot()
    snap["volumes"][0]["name"] = "_tpl_ubuntu_2404.img"
    cases.append(snap)
    snap = _snapshot()
    snap["volumes"][0]["master"] = "../escape"
    cases.append(snap)
    snap = _snapshot()
    snap["volumes"][0]["size"] = "not-a-size"
    cases.append(snap)
    snap = _snapshot()
    snap["ports"] = [{"port_id": "2", "trsvcid": "4431", "traddr": "localhost",
                      "adrfam": "ipv4", "deleted": False}]
    cases.append(snap)
    snap = _snapshot()
    snap["ports"] = [{"port_id": "2", "trsvcid": "4431", "traddr": "::1",
                      "adrfam": "ipv4", "deleted": False}]
    cases.append(snap)
    snap = _snapshot()
    snap["ports"] = [{"port_id": "2", "trsvcid": "4431", "traddr": "::",
                      "adrfam": "ipx", "deleted": False}]
    cases.append(snap)
    snap = _snapshot()
    snap["ports"] = [{"port_id": "2", "trsvcid": "4431", "traddr": "0.0.0.0",
                      "adrfam": "ipv6", "deleted": False}]
    cases.append(snap)
    snap = _snapshot()
    snap["ports"] = [{"port_id": "2", "trsvcid": "4431", "traddr": "fe80::1%eth0",
                      "adrfam": "ipv6", "deleted": False}]
    cases.append(snap)
    snap = _snapshot()
    snap["ports"] = [{"port_id": "2", "trsvcid": "4431", "traddr": "::ffff:192.168.1.10",
                      "adrfam": "ipv6", "deleted": False}]
    cases.append(snap)
    snap = _snapshot()
    snap["namespaces"][0]["nsid"] = 0x100000000
    cases.append(snap)
    for bad in cases:
        with pytest.raises(HTTPException) as exc:
            b.apply(bad)
        assert exc.value.status_code == 400
    assert ex.metadata()["desired_revision"] == 0
    assert calls == []


def test_executor_volume_helpers_leave_no_partial_file(tmp_path, monkeypatch):
    from app import disks

    empty = tmp_path / "empty.img"
    with pytest.raises(ValueError):
        disks.make_empty(str(empty), "bad")
    assert not empty.exists()
    master = tmp_path / "master.img"
    master.write_bytes(b"master-data")
    cloned = tmp_path / "cloned.img"
    monkeypatch.setattr(disks, "_reflink", lambda *a: False)
    monkeypatch.setattr(disks.shutil, "copy", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        disks.clone_master(str(master), str(cloned))
    assert not cloned.exists()
    assert not list(tmp_path.glob(".*.tmp"))


def test_executor_grant_delete_tls_failure_does_not_revoke(backend, fake_host, monkeypatch):
    from app.nvmet import NvmetHostError

    b, ex, calls = backend
    host, _ = fake_host
    assert b.apply(_snapshot())["status"] == "ok"
    original = host.delete_tls_key

    def fail(nqn, hostnqn):
        raise NvmetHostError(500, "keyring unavailable")

    monkeypatch.setattr(host, "delete_tls_key", fail)
    snap = _snapshot(revision=2)
    snap["grants"][0]["deleted"] = True
    res = b.apply(snap)
    assert res["status"] == "partial"
    assert (NQN, HOST_NQN) in host.tls_keys
    assert HOST_NQN in host.subsystems[NQN]["hosts"]
    assert not any(c[0] == "revoke_host" for c in calls)
    monkeypatch.setattr(host, "delete_tls_key", original)
    assert b.reconcile()["status"] == "ok"
    assert (NQN, HOST_NQN) not in host.tls_keys
    assert HOST_NQN not in host.subsystems[NQN]["hosts"]


def test_executor_default_port_wrong_tsas_is_not_reported_synced(backend, fake_host):
    b, ex, calls = backend
    host, _ = fake_host
    host.ports["1"]["tsas"] = "none"
    snap = _snapshot(ports=[{"port_id": "1", "trsvcid": "4421", "traddr": "0.0.0.0",
                             "adrfam": "ipv4", "deleted": False}])
    res = b.apply(snap)
    assert res["status"] == "partial"
    assert any(s["kind"] == "port" and s["status"] == "failed" for s in res["steps"])
    assert ex.metadata()["applied_revision"] == 0


def test_executor_ipv6_ports_capabilities_and_explicit_port(backend, fake_host):
    """IPv6 节点：受保护端口与附加端口均为 ipv6/::，能力与状态原样透传。"""
    b, ex, calls = backend
    host, _ = fake_host
    host.ports["1"].update(adrfam="ipv6", traddr="::")
    caps = b.capabilities()
    assert caps["port"] == {
        "port_id": "1", "trtype": "tcp", "adrfam": "ipv6", "traddr": "::",
        "trsvcid": "4421", "tsas": "tls1.3", "ready": True,
    }
    assert caps["nvmeof"]["default_port"] == "1"
    snap = _snapshot(ports=[
        {"port_id": "1", "trsvcid": "4421", "traddr": "::", "adrfam": "ipv6",
         "deleted": False},
        {"port_id": "3", "trsvcid": "4422", "traddr": "::", "adrfam": "ipv6",
         "deleted": False},
    ], port_links=[
        {"port_id": "1", "nqn": NQN, "deleted": False},
        {"port_id": "3", "nqn": NQN, "deleted": False},
    ])
    res = b.apply(snap)
    assert res["status"] == "ok", res
    assert ("create_port", "3") in calls
    assert host.ports["3"]["adrfam"] == "ipv6"
    assert host.ports["3"]["traddr"] == "::"
    state = b.state()
    ports = {p["port_id"]: p for p in state["ports"]}
    assert ports["1"]["adrfam"] == "ipv6" and ports["1"]["traddr"] == "::"
    assert ports["1"]["protected"] is True
    assert ports["3"]["adrfam"] == "ipv6" and ports["3"]["traddr"] == "::"
    assert state["capabilities"]["port"]["adrfam"] == "ipv6"
    assert state["capabilities"]["port"]["traddr"] == "::"


def test_agent_desired_ipv6_port_omits_traddr(agent_client):
    """desired API 省略 traddr + adrfam=ipv6 时，端口按 adrfam 派生 ::。"""
    client, b, calls = agent_client
    snap = _snapshot(ports=[{"port_id": "3", "trsvcid": "4422",
                             "adrfam": "ipv6", "deleted": False}])
    res = client.put("/nvmeof/desired", json=snap)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "ok", res.json()
    assert ("create_port", "3") in calls
    assert b.host.ports["3"]["adrfam"] == "ipv6"
    assert b.host.ports["3"]["traddr"] == "::"


def test_executor_default_port_mismatched_family_rejected(backend, fake_host):
    """受保护端口地址族与期望不一致：拒绝并报 partial，不重建普通端口。"""
    b, ex, calls = backend
    host, _ = fake_host
    host.ports["1"].update(adrfam="ipv6", traddr="::")
    snap = _snapshot(ports=[{"port_id": "1", "trsvcid": "4421",
                             "traddr": "0.0.0.0", "adrfam": "ipv4",
                             "deleted": False}])
    res = b.apply(snap)
    assert res["status"] == "partial"
    failed = [s for s in res["steps"] if s["kind"] == "port" and s["status"] == "failed"]
    assert failed and "protected" in failed[0]["error"]
    assert ex.metadata()["applied_revision"] == 0
    assert host.ports["1"]["adrfam"] == "ipv6"
    assert not any(c[0] == "create_port" for c in calls)


def test_agent_capabilities_and_state_preserve_ipv6_port(agent_client):
    client, b, calls = agent_client
    b.host.ports["1"].update(adrfam="ipv6", traddr="::")
    caps = client.get("/capabilities").json()
    assert caps["port"]["adrfam"] == "ipv6"
    assert caps["port"]["traddr"] == "::"
    assert caps["port"]["trtype"] == "tcp"
    state = client.get("/nvmeof/state").json()
    port = state["ports"][0]
    assert port["adrfam"] == "ipv6" and port["traddr"] == "::"
    assert state["capabilities"]["port"]["adrfam"] == "ipv6"


def test_agent_resource_actions_reject_non_string_payload(agent_client):
    client, b, calls = agent_client
    res = client.post("/nvmeof/actions", json={
        "action": "kick", "operation_id": "op-bad", "payload": {"subsystem": 123},
    })
    assert res.status_code == 400
    assert not any(c[0] == "kick" for c in calls)


def test_agent_state_excludes_master_images(backend, fake_host):
    b, ex, calls = backend
    with open(os.path.join(b.disk_dir, "_tpl_ubuntu.img"), "wb") as f:
        f.write(b"EFI PART")
    state = b.state()
    assert all("_tpl_" not in v["name"].lower() for v in state["volumes"])
