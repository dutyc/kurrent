"""Agent nvmet 后端单测：NvmetHostClient（mock HTTP）、NvmetBackend（fake host）、
NvmetCredentialCache（缓存落盘 + hosts 矩阵同步 + 幂等重放）、POST /credential 端点。

覆盖链路（控制面推送驱动，2026-08-22 裁定）：
控制面 → Agent /credential → 缓存更新（0600 落盘）→ 宿主服务 set_host/delete_host。
"""

import json

import pytest

# 盘标识权威 = NQN（NvmetBackend 内部经 to_nqn 还原写 configfs，IQN 不可作 NQN）；IQN 由 NQN 派生
NQN_UBUNTU = "nqn.2026-07.com.test:worker-01.ubuntu"
NQN_WINDOWS = "nqn.2026-07.com.test:worker-01.windows"
IQN_UBUNTU = "iqn." + NQN_UBUNTU[4:]
IQN_WINDOWS = "iqn." + NQN_WINDOWS[4:]
HOST_NQN = "nqn.2026-07.com.kurrent:host.worker-01"
SECRET = "DHHC-1:01:YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXo="
# 控制面从认证密钥派生的 TLS-PSK（64 位十六进制，见 control_plane _derive_tls_psk）
TLS_PSK = "ab" * 32


# ============================ NvmetHostClient（mock UDS 连接） ============================


class _FakeResponse:
    def __init__(self, payload: bytes, status: int = 200):
        self._payload = payload
        self.status = status

    def read(self):
        return self._payload


class _FakeConnection:
    """替代 _UnixHTTPSConnection：记录请求，返回预设响应。"""

    last = None
    default_payload = b'{"ok": true}'
    default_status = 200
    request_error: Exception | None = None

    def __init__(self, socket_path, context, timeout, expected_cn=None):
        self.socket_path = socket_path
        self.context = context
        self.timeout = timeout
        self.expected_cn = expected_cn
        self.request_args = None
        self.response = None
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


def test_host_client_request(monkeypatch, pki_dir):
    """请求构造：共享卷 UDS + mTLS 上下文 + JSON body + 路径 URL 编码；响应 JSON 解析。"""
    from app import nvmet

    _FakeConnection.default_payload = b'{"ok": true}'
    _FakeConnection.default_status = 200
    _FakeConnection.request_error = None
    monkeypatch.setattr(nvmet, "_UnixHTTPSConnection", _FakeConnection)
    client = nvmet.NvmetHostClient("/run/kurrent/nvmet/nvmet-host.sock", pki_dir)
    result = client.create_subsystem("iqn.2026-07.com.test:worker-01.ubuntu", "/srv/x.img")
    assert result == {"ok": True}
    conn = _FakeConnection.last
    assert conn.socket_path == "/run/kurrent/nvmet/nvmet-host.sock"
    assert conn.request_args["method"] == "POST"
    assert conn.request_args["path"] == "/subsystems"
    assert conn.request_args["headers"]["Content-Type"] == "application/json"
    assert json.loads(conn.request_args["body"]) == {
        "nqn": "iqn.2026-07.com.test:worker-01.ubuntu", "backing": "/srv/x.img"}
    assert conn.expected_cn == "nvmet-0123456789ae"  # 由本组件 client 证书 CN 派生
    assert conn.closed


def test_host_client_path_quoting(monkeypatch, pki_dir):
    """NQN 含冒号/点：路径段必须 URL 编码（宿主服务路由才能正确解析）。"""
    from app import nvmet

    _FakeConnection.default_payload = b"{}"
    _FakeConnection.default_status = 200
    _FakeConnection.request_error = None
    monkeypatch.setattr(nvmet, "_UnixHTTPSConnection", _FakeConnection)
    client = nvmet.NvmetHostClient("/run/kurrent/nvmet/nvmet-host.sock", pki_dir)
    client.set_host(IQN_UBUNTU, HOST_NQN, SECRET)
    assert _FakeConnection.last.request_args["path"] == (
        "/subsystems/iqn.2026-07.com.test%3Aworker-01.ubuntu/hosts"
    )


def test_host_client_http_error(monkeypatch, pki_dir):
    """非 2xx → NvmetHostError(status, detail)；detail 取响应 JSON 的 detail 字段。"""
    from app import nvmet

    _FakeConnection.default_payload = b'{"detail":"subsystem exists"}'
    _FakeConnection.default_status = 409
    _FakeConnection.request_error = None
    monkeypatch.setattr(nvmet, "_UnixHTTPSConnection", _FakeConnection)
    with pytest.raises(nvmet.NvmetHostError) as exc_info:
        nvmet.NvmetHostClient("/run/kurrent/nvmet/nvmet-host.sock", pki_dir) \
            .create_subsystem("nqn:x", "/srv/x.img")
    assert exc_info.value.status == 409
    assert "subsystem exists" in exc_info.value.detail


def test_host_client_unreachable(monkeypatch, pki_dir):
    """UDS 连接失败（宿主服务停机）→ NvmetHostError(status=0)。"""
    from app import nvmet

    _FakeConnection.default_payload = b"{}"
    _FakeConnection.default_status = 200
    _FakeConnection.request_error = ConnectionRefusedError("socket missing")
    monkeypatch.setattr(nvmet, "_UnixHTTPSConnection", _FakeConnection)
    with pytest.raises(nvmet.NvmetHostError) as exc_info:
        nvmet.NvmetHostClient("/run/kurrent/nvmet/nvmet-host.sock", pki_dir).healthz()
    assert exc_info.value.status == 0
    assert "unreachable" in exc_info.value.detail


# ============================ NvmetBackend（fake host） ============================


def test_backend_create_target(backend):
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/iscsi/worker-01.ubuntu.img", cd=False)
    assert ("create_subsystem", NQN_UBUNTU, "/srv/iscsi/worker-01.ubuntu.img") in calls


def test_backend_cd_rejected(backend):
    b, _, _ = backend
    with pytest.raises(Exception) as exc_info:
        b.create_target(IQN_UBUNTU, "/srv/x.iso", cd=True)
    assert exc_info.value.status_code == 400  # HTTPException


def test_backend_duplicate_409(backend):
    from fastapi import HTTPException

    b, _, _ = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    with pytest.raises(HTTPException) as exc_info:
        b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    assert exc_info.value.status_code == 409


def test_backend_bad_backing_400(backend, monkeypatch):
    """宿主以 400 拒绝 backing（如 512 GPT）时透传 400，不误报为宿主不可用 503。"""
    from fastapi import HTTPException
    from app import nvmet

    b, _, _ = backend

    def reject(nqn, backing):
        raise nvmet.NvmetHostError(400, "backing GPT is 512-byte-sector layout")

    monkeypatch.setattr(b.host, "create_subsystem", reject)
    with pytest.raises(HTTPException) as exc_info:
        b.create_target(IQN_UBUNTU, "/srv/iscsi/worker-01.ubuntu.img", cd=False)
    assert exc_info.value.status_code == 400
    assert "512-byte-sector" in exc_info.value.detail


def test_backend_delete_404(backend):
    from fastapi import HTTPException

    b, _, _ = backend
    with pytest.raises(HTTPException) as exc_info:
        b.delete_target(IQN_UBUNTU)
    assert exc_info.value.status_code == 404


def test_backend_list_targets(backend):
    b, _, _ = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    targets = b.list_targets()
    assert targets == [{"iqn": NQN_UBUNTU, "nqn": NQN_UBUNTU,
                        "luns": [{"lun": 1, "backing": "/srv/x.img"}]}]


def test_backend_target_statuses(backend):
    """逐盘运行时状态：导出(ports)/活跃会话(controllers)/逻辑+物理占用（stat 盘文件）。"""
    import os

    b, _, _ = backend
    with open(os.path.join(b.disk_dir, "worker-01.ubuntu.img"), "wb") as f:
        f.write(b"x" * 4096)
    b.host.list_subsystems = lambda: [{
        "nqn": NQN_UBUNTU,
        "namespaces": [{"nsid": 1, "device_path": "/srv/nvmet-disks/worker-01.ubuntu.img"}],
        "hosts": [HOST_NQN],
        "controllers": [HOST_NQN],
        "ports": ["1"],
    }]
    statuses = b.target_statuses()
    assert len(statuses) == 1
    s = statuses[0]
    assert s["nqn"] == NQN_UBUNTU and s["iqn"] == NQN_UBUNTU
    assert s["exported"] is True
    assert s["controllers"] == [HOST_NQN]
    assert s["hosts"] == [HOST_NQN]
    lun = s["luns"][0]
    assert lun["size"] == 4096
    assert lun["blocks"] is not None and lun["physical_bytes"] == lun["blocks"] * 512
    assert lun["physical_bytes"] > 0


def test_backend_target_statuses_missing_file(backend):
    """盘已删但 subsystem 残留：stat 失败不报错，占用字段置 None、exported False。"""
    b, _, _ = backend
    b.host.list_subsystems = lambda: [{
        "nqn": NQN_UBUNTU,
        "namespaces": [{"nsid": 1, "device_path": "/srv/nvmet-disks/gone.img"}],
        "hosts": [], "controllers": [], "ports": [],
    }]
    s = b.target_statuses()[0]
    assert s["exported"] is False
    assert s["luns"][0]["size"] is None
    assert s["luns"][0]["physical_bytes"] is None


def test_backend_unreachable_503(backend):
    from fastapi import HTTPException

    b, _, _ = backend
    b.host.unreachable = True
    with pytest.raises(HTTPException) as exc_info:
        b.list_targets()
    assert exc_info.value.status_code == 503
    with pytest.raises(HTTPException) as exc_info:
        b.capabilities()
    assert exc_info.value.status_code == 503


def test_backend_wait_ready(backend):
    b, _, _ = backend
    b.wait_ready(retries=1, interval=0)  # healthz configfs=true → 立即返回


def test_backend_scan(backend):
    """scan：.img 建子系统（iqn 去扩展名），.iso 跳过（nvmet 无 cd），已存在跳过。"""
    b, _, calls = backend
    import os

    disk_dir = b.disk_dir
    for name in ("worker-01.ubuntu.img", "worker-02.windows.img", "win-install.iso"):
        with open(os.path.join(disk_dir, name), "wb") as f:
            f.write(b"x" * 1024)
    result = b.scan()
    assert {c["iqn"] for c in result["created"]} == {
        "iqn.2026-07.com.test:worker-01.ubuntu",
        "iqn.2026-07.com.test:worker-02.windows",
    }
    assert result["skipped"] == ["iqn.2026-07.com.test:win-install.iso"]
    # 再次 scan：全部跳过
    result2 = b.scan()
    assert result2["created"] == []
    assert len(result2["skipped"]) == 3


def test_backend_startup_reconciles(backend, fake_host):
    """startup = scan + 凭据缓存重放（Agent 启动即对齐 hosts 矩阵）。"""
    b, cache, calls = backend
    host, _ = fake_host
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN])
    assert calls.count(("set_host", NQN_UBUNTU, HOST_NQN, SECRET)) == 1
    result = b.startup()
    assert result["created"] == []  # 空盘目录无可建盘
    assert calls.count(("set_host", NQN_UBUNTU, HOST_NQN, SECRET)) == 2  # 启动重放


# ============================ NvmetCredentialCache ============================


def test_cache_apply_set(backend, fake_host):
    """apply(secret)：缓存落盘（0600）+ 宿主服务 set_host（sub × host 全组合）。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/iscsi/worker-01.ubuntu.img", cd=False)
    b.create_target(IQN_WINDOWS, "/srv/iscsi/worker-01.windows.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU, NQN_WINDOWS], [HOST_NQN])
    assert ("set_host", NQN_UBUNTU, HOST_NQN, SECRET) in calls
    assert ("set_host", NQN_WINDOWS, HOST_NQN, SECRET) in calls
    with open(cache.path, encoding="utf-8") as f:
        data = json.load(f)
    assert data["worker-01"]["secret"] == SECRET
    assert data["worker-01"]["sub_nqns"] == [NQN_UBUNTU, NQN_WINDOWS]


def test_cache_apply_revoke(backend, fake_host):
    """apply(None)：宿主服务 delete_host + 缓存条目移除。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN])
    cache.apply("worker-01", None, [NQN_UBUNTU], [HOST_NQN])
    assert ("delete_host", NQN_UBUNTU, HOST_NQN) in calls
    with open(cache.path, encoding="utf-8") as f:
        entry = json.load(f)["worker-01"]
    assert entry["secret"] is None  # 保留 tombstone，周期 reconcile 继续确保 key 已删


def test_cache_apply_revoke_kicks_connections_once(backend):
    """吊销代次首次同步踢每个子系统一次；同代次重放与 reconcile 不重复踢。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    b.create_target(IQN_WINDOWS, "/srv/y.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU, NQN_WINDOWS], [HOST_NQN])
    calls.clear()
    result = cache.apply("worker-01", None, [NQN_UBUNTU, NQN_WINDOWS], [HOST_NQN],
                         generation=2)
    assert result["kicked"] is True
    assert result["kick_ports"] == ["1", "1"]
    assert calls.count(("kick", NQN_UBUNTU)) == 1
    assert calls.count(("kick", NQN_WINDOWS)) == 1
    # 同代次重放 + 周期对账：不得再次踢断
    cache.apply("worker-01", None, [NQN_UBUNTU, NQN_WINDOWS], [HOST_NQN], generation=2)
    assert cache.reconcile() == {"applied": 1, "failed": 0}
    assert calls.count(("kick", NQN_UBUNTU)) == 1
    assert calls.count(("kick", NQN_WINDOWS)) == 1


def test_cache_revoke_kick_failure_retried_by_reconcile(backend, fake_host):
    """踢连接失败：吊销仍生效（ACL/PSK 已删），kicked 保持 False，下一轮对账补踢。"""
    b, cache, calls = backend
    host, _ = fake_host
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN])
    calls.clear()
    host.kick_error = "kick failed"
    result = cache.apply("worker-01", None, [NQN_UBUNTU], [HOST_NQN], generation=2)
    assert result["kicked"] is False
    assert result["kick_error"] == "kick failed"
    with open(cache.path, encoding="utf-8") as f:
        assert json.load(f)["worker-01"]["kicked"] is False
    host.kick_error = ""
    assert cache.reconcile() == {"applied": 1, "failed": 0}
    assert calls.count(("kick", NQN_UBUNTU)) == 1
    with open(cache.path, encoding="utf-8") as f:
        assert json.load(f)["worker-01"]["kicked"] is True


def test_cache_reissue_then_new_revoke_kicks_again(backend):
    """重新签发复位围栏状态；下一次吊销（新代次）再次踢连接。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN], generation=1)
    cache.apply("worker-01", None, [NQN_UBUNTU], [HOST_NQN], generation=2)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN], generation=3)
    assert calls.count(("kick", NQN_UBUNTU)) == 1
    cache.apply("worker-01", None, [NQN_UBUNTU], [HOST_NQN], generation=4)
    assert calls.count(("kick", NQN_UBUNTU)) == 2


def test_cache_revoke_kicks_missing_subsystem_as_done(backend):
    """子系统已删（盘删除后收到吊销）：404 视为已无可踢连接，不阻塞对账。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN])
    b.delete_target(IQN_UBUNTU)
    result = cache.apply("worker-01", None, [NQN_UBUNTU], [HOST_NQN], generation=2)
    assert result["kicked"] is True
    assert ("kick", NQN_UBUNTU) not in calls


def test_cache_reconcile_retries(backend, fake_host):
    """reconcile：幂等重放缓存条目（覆盖宿主服务不可达窗口）。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN])
    host, _ = fake_host
    host.unreachable = True
    with pytest.raises(Exception):
        cache.apply("worker-02", SECRET, [NQN_UBUNTU], [HOST_NQN])  # 宿主停机：同步失败但缓存已更新
    host.unreachable = False
    assert "worker-02" in cache._entries  # 缓存先行
    result = cache.reconcile()
    assert result == {"applied": 2, "failed": 0}
    assert ("set_host", NQN_UBUNTU, HOST_NQN, SECRET) in calls  # worker-02 已补上


def test_cache_reconcile_drops_stale(backend, fake_host):
    """reconcile 遇子系统 404（盘已删）：移除过期条目，避免死重试。"""
    b, cache, _ = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN])
    b.delete_target(IQN_UBUNTU)  # 盘已删：子系统消失，缓存条目过期
    result = cache.reconcile()
    assert result == {"applied": 1, "failed": 0}
    assert "worker-01" not in cache._entries


# ============================ POST /credential 端点 ============================


def test_push_credential_endpoint(agent_client):
    """控制面推送 → 200：缓存更新 + 宿主服务 set_host；审计不记密钥本体。"""
    client, backend, calls = agent_client
    backend.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    res = client.post("/credential", json={
        "worker_id": "worker-01", "secret": SECRET,
        "sub_nqns": [NQN_UBUNTU], "host_nqns": [HOST_NQN],
    })
    assert res.status_code == 200
    assert res.json()["secret"] is True
    assert ("set_host", NQN_UBUNTU, HOST_NQN, SECRET) in calls
    assert "worker-01" in backend.cache._entries
    # 审计：op=credential，req 只含布尔标记不含明文
    from app.oplog import oplog as oplog_mod
    entries = oplog_mod.read()["entries"]
    cred = [e for e in entries if e["op"] == "credential"]
    assert cred and cred[-1]["result"] == "ok"
    assert SECRET not in json.dumps(cred, ensure_ascii=False)


def test_push_credential_revoke(agent_client):
    """secret=null：delete_host + 缓存条目移除。"""
    client, backend, calls = agent_client
    backend.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    client.post("/credential", json={
        "worker_id": "worker-01", "secret": SECRET,
        "sub_nqns": [NQN_UBUNTU], "host_nqns": [HOST_NQN],
    })
    res = client.post("/credential", json={
        "worker_id": "worker-01", "secret": None,
        "sub_nqns": [NQN_UBUNTU], "host_nqns": [HOST_NQN],
    })
    assert res.status_code == 200
    assert res.json()["secret"] is False
    assert ("delete_host", NQN_UBUNTU, HOST_NQN) in calls
    assert backend.cache._entries["worker-01"]["secret"] is None


def test_push_credential_rejects_nqn_traversal(agent_client):
    """sub_nqns/host_nqns 会拼进宿主 URL 与 configfs 路径：非 NQN 形态或含 `..` 一律 400。"""
    client, backend, calls = agent_client
    for field in ("sub_nqns", "host_nqns"):
        res = client.post("/credential", json={
            "worker_id": "worker-01", "secret": SECRET,
            "sub_nqns": [NQN_UBUNTU], "host_nqns": [HOST_NQN],
            **{field: ["nqn.2026-07.com.test:../../probe"]},
        })
        assert res.status_code == 400, field
    assert not calls
    assert "worker-01" not in backend.cache._entries


def test_healthz_backend_ready(agent_client):
    """/healthz：nvmet 后端带数据面就绪度（宿主服务可达 + configfs 就绪 → backend_ready=true）。"""
    client, backend, calls = agent_client
    body = client.get("/healthz").json()
    assert body["status"] == "ok"
    assert body["backend"] == "nvmet"
    assert body["backend_ready"] is True
    assert body["crl"] == {}


def test_healthz_backend_unreachable_degraded(agent_client):
    """宿主服务不可达：进程活着（status=ok）但 backend_ready=false + detail——控制面据此标 degraded。"""
    client, backend, calls = agent_client
    backend.host.unreachable = True
    body = client.get("/healthz").json()
    assert body["status"] == "ok"
    assert body["backend"] == "nvmet"
    assert body["backend_ready"] is False
    assert "unreachable" in body["backend_detail"]


def test_healthz_configfs_not_ready_degraded(agent_client):
    """宿主服务可达但 configfs 未就绪（宿主前置缺失）→ 同样 degraded：
    这是 /capabilities 探测不到的洞（服务活着，能力接口照常 200）。"""
    client, backend, calls = agent_client
    backend.host.configfs = False
    body = client.get("/healthz").json()
    assert body["status"] == "ok"
    assert body["backend_ready"] is False
    assert "configfs" in body["backend_detail"]


def test_verify_client_cert_requires_tls():
    """明文（scheme=http）一律 401；TLS 路径在单测放行（CN/CRL 由 component 测试覆盖）。"""
    from fastapi import HTTPException

    from app import routes as routes_mod

    class _Plain:
        scope = {"scheme": "http"}

    class _TLS:
        scope = {"scheme": "https"}

    with pytest.raises(HTTPException) as exc_info:
        routes_mod.verify_client_cert(_Plain())
    assert exc_info.value.status_code == 401
    routes_mod.verify_client_cert(_TLS())  # insecure 测试模式放行


def test_push_credential_requires_nvmet_backend(monkeypatch):
    """非 nvmet 后端（如 stgt）拒绝凭据推送。"""
    from fastapi.testclient import TestClient

    from app import main as agent_main
    from app import routes as routes_mod

    monkeypatch.setattr(routes_mod, "backend", object())
    client = TestClient(agent_main.app, base_url="https://testserver")
    res = client.post("/credential", json={"worker_id": "w"})
    assert res.status_code == 400
    assert "nvmet" in res.json()["detail"]


def test_push_credential_host_unreachable(agent_client, fake_host):
    """宿主服务不可达：端点 503（同步失败但缓存已更新，等待周期 reconcile 重放）。"""
    client, backend, _ = agent_client
    host, _ = fake_host
    host.unreachable = True
    res = client.post("/credential", json={
        "worker_id": "worker-01", "secret": SECRET,
        "sub_nqns": [NQN_UBUNTU], "host_nqns": [HOST_NQN],
    })
    assert res.status_code == 503
    assert "worker-01" in backend.cache._entries  # 缓存先行
    host.unreachable = False
    assert backend.cache.reconcile()["applied"] == 1


# ============================ 目标端 TLS-PSK（控制面派生，随认证密钥同步） ============================


def test_cache_apply_pushes_tls_psk(backend, fake_host):
    """apply(..., tls_psk)：认证登记之外同时把 PSK 注入宿主服务（sub × host 全组合）+ 缓存落盘。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN], TLS_PSK)
    assert ("set_host", NQN_UBUNTU, HOST_NQN, SECRET) in calls
    assert ("set_tls_key", NQN_UBUNTU, HOST_NQN, TLS_PSK) in calls
    with open(cache.path, encoding="utf-8") as f:
        assert json.load(f)["worker-01"]["tls_psk"] == TLS_PSK


def test_cache_reconcile_replays_tls_psk(backend, fake_host):
    """reconcile 重放含 TLS-PSK 的条目：宿主不可达窗口后认证与 PSK 一并补上。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    host, _ = fake_host
    host.unreachable = True
    with pytest.raises(Exception):
        cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN], TLS_PSK)
    host.unreachable = False
    assert cache.reconcile() == {"applied": 1, "failed": 0}
    assert ("set_host", NQN_UBUNTU, HOST_NQN, SECRET) in calls
    assert ("set_tls_key", NQN_UBUNTU, HOST_NQN, TLS_PSK) in calls


def test_cache_revoke_deletes_tls_psk(backend, fake_host):
    """apply(None)：认证吊销的同时吊销目标端 PSK（解密资格与认证资格同生命周期）。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN], TLS_PSK)
    cache.apply("worker-01", None, [NQN_UBUNTU], [HOST_NQN])
    assert ("delete_host", NQN_UBUNTU, HOST_NQN) in calls
    assert ("delete_tls_key", NQN_UBUNTU, HOST_NQN) in calls


def test_cache_secret_without_psk_keeps_existing(backend, fake_host):
    """密钥在但未带 PSK（旧控制面）：不动已有 PSK，避免误清（删除须由吊销显式触发）。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN], TLS_PSK)
    before = len(calls)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN])  # tls_psk 缺省 = None
    assert [c for c in calls[before:] if c[0] in ("set_tls_key", "delete_tls_key")] == []


def test_cache_tls_409_is_non_fatal(backend, fake_host):
    """宿主无 TLS 端口（PUT /tls → 409）：认证照常同步、PSK 记警告跳过（降级而非故障）。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    host, _ = fake_host
    host.tls_ready = False
    result = cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN], TLS_PSK)
    assert ("set_host", NQN_UBUNTU, HOST_NQN, SECRET) in calls
    assert [c for c in calls if c[0] == "set_tls_key"] == []
    assert result["tls_applied"] == 0 and result["tls_expected"] == 1
    assert result["tls_unavailable"] == 1


def test_sync_reports_tls_applied_counts(backend):
    """成功推送回报 expected/applied，控制面据此判定 ok。"""
    b, cache, _ = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    result = cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN], TLS_PSK)
    assert result["tls_applied"] == 1 and result["tls_expected"] == 1
    assert result["tls_unavailable"] == result["tls_missing"] == 0


def test_credential_status_endpoint(agent_client):
    """POST /credential/status：不依赖缓存，直接查目标端 key 是否在位。"""
    client, backend, _ = agent_client
    backend.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    client.post("/credential", json={
        "worker_id": "worker-01", "secret": SECRET,
        "sub_nqns": [NQN_UBUNTU], "host_nqns": [HOST_NQN],
        "tls_psk": TLS_PSK, "generation": 1,
    })
    res = client.post("/credential/status", json={
        "worker_id": "worker-01", "sub_nqns": [NQN_UBUNTU], "host_nqns": [HOST_NQN],
    })
    assert res.status_code == 200
    assert res.json()["present_all"] is True
    backend.host.delete_tls_key(NQN_UBUNTU, HOST_NQN)
    res = client.post("/credential/status", json={
        "worker_id": "worker-01", "sub_nqns": [NQN_UBUNTU], "host_nqns": [HOST_NQN],
    })
    assert res.json()["present_all"] is False


def test_generation_rejects_stale_push(backend, fake_host):
    """旧 generation 的迟到 push 不得覆盖新值；缓存与宿主都不再改变。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN], TLS_PSK, generation=2)
    before = len(calls)
    result = cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN],
                         TLS_PSK, generation=1)
    assert result["stale"] is True and result["tls_applied"] == 0
    assert len(calls) == before
    with open(cache.path, encoding="utf-8") as f:
        assert json.load(f)["worker-01"]["generation"] == 2


def test_revoke_tombstone_is_replayed(backend, fake_host):
    """吊销保留 tombstone：周期 reconcile 继续确保目标端 key 已删除。"""
    b, cache, calls = backend
    b.create_target(IQN_UBUNTU, "/srv/x.img", cd=False)
    cache.apply("worker-01", SECRET, [NQN_UBUNTU], [HOST_NQN], TLS_PSK, generation=1)
    cache.apply("worker-01", None, [NQN_UBUNTU], [HOST_NQN], generation=2)
    before = len(calls)
    assert cache.reconcile() == {"applied": 1, "failed": 0}
    assert ("delete_tls_key", NQN_UBUNTU, HOST_NQN) in calls[before:]


# ==================== nvmet-host UDS 服务端身份（真实 TLS 握手） ====================


def _uds_pki(tmp_path, server_cn: str):
    """生成 nodes CA、服务端/客户端证书、CRL；返回 (pki_dir, server_crt, server_key)。"""
    import datetime as dt
    import ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = dt.datetime.now(dt.timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "kurrent-ca-nodes")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - dt.timedelta(days=1))
          .not_valid_after(now + dt.timedelta(days=30))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False),
                         critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
                         critical=False)
          .sign(ca_key, hashes.SHA256()))

    def _leaf(cn, usage, *, ips=()):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        builder = (x509.CertificateBuilder()
                   .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
                   .issuer_name(ca.subject).public_key(key.public_key())
                   .serial_number(x509.random_serial_number())
                   .not_valid_before(now - dt.timedelta(days=1))
                   .not_valid_after(now + dt.timedelta(days=7))
                   .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                                  critical=False)
                   .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                       ca_key.public_key()), critical=False)
                   .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
                   .add_extension(x509.KeyUsage(True, False, usage == ExtendedKeyUsageOID.SERVER_AUTH,
                                                False, False, False, False, False, False),
                                  critical=True))
        if ips:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(i)) for i in ips]),
                critical=False)
        cert = builder.sign(ca_key, hashes.SHA256())
        return key.private_bytes(serialization.Encoding.PEM,
                                 serialization.PrivateFormat.TraditionalOpenSSL,
                                 serialization.NoEncryption()), \
            cert.public_bytes(serialization.Encoding.PEM)

    server_key, server_crt = _leaf(server_cn, ExtendedKeyUsageOID.SERVER_AUTH, ips=("127.0.0.1",))
    client_key, client_crt = _leaf("agent-0123456789ae", ExtendedKeyUsageOID.CLIENT_AUTH)
    crl = (x509.CertificateRevocationListBuilder().issuer_name(ca.subject)
           .last_update(now - dt.timedelta(minutes=5))
           .next_update(now + dt.timedelta(days=30))
           .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                          critical=False)
           .sign(ca_key, hashes.SHA256()))

    pki_dir = tmp_path / "pki"
    pki_dir.mkdir()
    (pki_dir / "ca-nodes.crt").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (pki_dir / "nodes.crl").write_bytes(crl.public_bytes(serialization.Encoding.PEM))
    (pki_dir / "client.crt").write_bytes(client_crt)
    (pki_dir / "client.key").write_bytes(client_key)
    serving_crt = tmp_path / "serving.crt"
    serving_key = tmp_path / "serving.key"
    serving_crt.write_bytes(server_crt)
    serving_key.write_bytes(server_key)
    return pki_dir, serving_crt, serving_key


def _serve_uds(tmp_path, serving_crt, serving_key, ca_crt, ready):
    """在 UDS 上起 mTLS 服务；返回 (socket_path, 停止函数)。"""
    import ssl
    import threading
    import time
    import uvicorn
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/healthz")
    def healthz():
        return {"configfs": True}

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(serving_crt), str(serving_key))
    ctx.load_verify_locations(str(ca_crt))
    ctx.verify_mode = ssl.CERT_REQUIRED
    sock_path = tmp_path / "nvmet-host.sock"
    config = uvicorn.Config(app, uds=str(sock_path), log_level="error", access_log=False,
                            ssl_context_factory=lambda _cfg, _default: ctx)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started

    def stop():
        server.should_exit = True
        thread.join(timeout=5)

    ready.append(stop)
    return str(sock_path)


def test_uds_peer_cn_bound_to_agent_identity(tmp_path):
    """nvmet-host 证书 SAN 匹配但 CN 冒用他人身份 → 客户端拒绝连接。"""
    from app import nvmet

    pki_dir, serving_crt, serving_key = _uds_pki(tmp_path, "nvmet-deadbeef0000")
    stoppers = []
    sock_path = _serve_uds(tmp_path, serving_crt, serving_key,
                           pki_dir / "ca-nodes.crt", stoppers)
    try:
        with pytest.raises(nvmet.NvmetHostError, match="cn mismatch"):
            nvmet.NvmetHostClient(sock_path, pki_dir).healthz()
    finally:
        for stop in stoppers:
            stop()

    good_dir = tmp_path / "good"
    good_dir.mkdir()
    pki_dir, serving_crt, serving_key = _uds_pki(good_dir, "nvmet-0123456789ae")
    sock_path = _serve_uds(good_dir, serving_crt, serving_key,
                           pki_dir / "ca-nodes.crt", stoppers)
    try:
        assert nvmet.NvmetHostClient(sock_path, pki_dir).healthz() == {"configfs": True}
    finally:
        for stop in stoppers:
            stop()
