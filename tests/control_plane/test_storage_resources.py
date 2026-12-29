"""存储节点 NVMe-oF 资源接口：期望状态、归属、对账、审计与系统盘组合。"""

import base64
import json
import zlib

from db_helpers import operations_text

AGENT_ID = "a1b2c3d4e5f6"
AGENT_BODY = {
    "id": AGENT_ID, "base_url": f"http://{AGENT_ID}:8000",
    "role": {"disk": True, "cd": False}, "tags": ["storage", "nvmet"],
}
BASE = "nqn.2026-12.com.test"
NQN = BASE + ":data-01"
HOST_NQN = BASE + ":host.ops-01"
SECRET = "DHHC-1:01:" + base64.b64encode(
    b"0123456789abcdef0123456789abcdef"
    + zlib.crc32(b"0123456789abcdef0123456789abcdef").to_bytes(4, "little")).decode()
SECRET2 = "DHHC-1:01:" + base64.b64encode(
    b"fedcba9876543210fedcba9876543210"
    + zlib.crc32(b"fedcba9876543210fedcba9876543210").to_bytes(4, "little")).decode()


def _agent(client, auth_headers):
    res = client.post("/agents", json=AGENT_BODY, headers=auth_headers)
    assert res.status_code == 201, res.text


def _create_worker(client, auth_headers) -> str:
    res = client.post("/workers", json={}, headers=auth_headers)
    assert res.status_code == 201, res.text
    return res.json()["worker_id"]


def _path(agent_id=AGENT_ID):
    return f"/agents/{agent_id}/nvmeof"


def _resources(client, auth_headers):
    res = client.get(_path(), headers=auth_headers)
    assert res.status_code == 200, res.text
    return res.json()


def _create_manual_stack(client, auth_headers,
                         nqn=NQN, volume="data.img", port="2", hostnqn=HOST_NQN):
    created = client.post(f"{_path()}/volumes", json={
        "name": volume, "size": "1G", "master": ""}, headers=auth_headers)
    assert created.status_code == 201
    assert created.json()["resource"]["state"] == "synced"
    assert client.post(f"{_path()}/subsystems", json={"nqn": nqn},
                       headers=auth_headers).status_code == 201
    assert client.post(f"{_path()}/subsystems/{nqn}/namespaces", json={
        "nsid": 1, "volume": volume}, headers=auth_headers).status_code == 201
    assert client.post(f"{_path()}/hosts", json={
        "hostnqn": hostnqn, "secret": SECRET, "credential_source": "local"},
        headers=auth_headers).status_code == 201
    assert client.put(f"{_path()}/subsystems/{nqn}/hosts/{hostnqn}",
                      headers=auth_headers).status_code == 200
    assert client.post(f"{_path()}/ports", json={
        "port_id": port, "trsvcid": "4431", "traddr": "", "adrfam": "ipv4"},
        headers=auth_headers).status_code == 201
    assert client.put(f"{_path()}/ports/{port}/subsystems/{nqn}",
                      headers=auth_headers).status_code == 200


def test_manual_resource_lifecycle_and_observed_projection(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    _create_manual_stack(client, auth_headers)
    view = _resources(client, auth_headers)
    res = view["resources"]
    assert len(res["volumes"]) == 1 and res["volumes"][0]["state"] == "synced"
    assert len(res["subsystems"]) == 1
    ns = res["namespaces"][0]
    assert ns["spec"] == {"nqn": NQN, "nsid": 1, "volume": "data.img"}
    host = res["hosts"][0]
    assert host["owner"] == "operator" and host["credential_generation"] == 1
    assert "secret" not in json.dumps(view)
    assert any(g["id"] == f"{NQN}/{HOST_NQN}" for g in res["grants"])
    assert any(l["spec"] == {"port_id": "2", "nqn": NQN} for l in res["port_links"])
    assert view["node"]["synced"] is True
    snap = nvmet_agent_client.snapshot
    assert next(h for h in snap["hosts"] if h["hostnqn"] == HOST_NQN)["secret"] == SECRET
    assert SECRET not in operations_text()


def test_resource_refs_block_delete(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    _create_manual_stack(client, auth_headers)
    for path in (
        f"/volumes/data.img",
        f"/subsystems/{NQN}",
        f"/ports/2",
        f"/hosts/{HOST_NQN}",
    ):
        res = client.delete(f"{_path()}{path}", headers=auth_headers)
        assert res.status_code == 409, (path, res.text)
    assert client.delete(f"{_path()}/subsystems/{NQN}/hosts/{HOST_NQN}",
                         headers=auth_headers).status_code == 200
    assert client.delete(f"{_path()}/ports/2/subsystems/{NQN}",
                         headers=auth_headers).status_code == 200
    assert client.delete(f"{_path()}/subsystems/{NQN}/namespaces/1",
                         headers=auth_headers).status_code == 200
    for path in (f"/subsystems/{NQN}", "/ports/2", f"/hosts/{HOST_NQN}", "/volumes/data.img"):
        assert client.delete(f"{_path()}{path}", headers=auth_headers).status_code == 200, path
    snap = nvmet_agent_client.snapshot
    assert all(v["deleted"] for v in snap["volumes"])
    assert all(s["deleted"] for s in snap["subsystems"])


def test_port_and_host_validation(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    assert client.post(f"{_path()}/ports", json={
        "port_id": "1", "trsvcid": "4431"}, headers=auth_headers).status_code == 409
    assert client.post(f"{_path()}/ports", json={
        "port_id": "2", "trsvcid": "99999"}, headers=auth_headers).status_code == 400
    assert client.post(f"{_path()}/hosts", json={
        "hostnqn": "nqn.2026-12.com.test:../../bad", "secret": SECRET},
        headers=auth_headers).status_code == 400
    assert client.post(f"{_path()}/hosts", json={
        "hostnqn": HOST_NQN, "secret": "not-a-dhhc1"}, headers=auth_headers).status_code == 400
    assert client.post(f"{_path()}/volumes", json={
        "name": "../x", "size": "1G"}, headers=auth_headers).status_code == 400
    assert client.post(f"{_path()}/subsystems", json={"nqn": "iqn.bad:x"},
                       headers=auth_headers).status_code == 400


def test_host_credential_rotation_updates_snapshot_without_echo(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    assert client.post(f"{_path()}/hosts", json={
        "hostnqn": HOST_NQN, "secret": SECRET}, headers=auth_headers).status_code == 201
    res = client.put(f"{_path()}/hosts/{HOST_NQN}/credential", json={"secret": SECRET2},
                     headers=auth_headers)
    assert res.status_code == 200
    assert SECRET2 not in res.text
    host = next(h for h in nvmet_agent_client.snapshot["hosts"] if h["hostnqn"] == HOST_NQN)
    assert host["secret"] == SECRET2
    view = _resources(client, auth_headers)
    assert SECRET2 not in json.dumps(view)
    assert view["resources"]["hosts"][0]["credential_generation"] == 2
    ops = client.get(f"{_path()}/operations", headers=auth_headers).json()
    assert any("credential.host" in e["op"] for e in ops["entries"])


def test_system_owned_resources_read_only_with_recovery_actions(
        client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    disk = res.json()["disks"][0]
    assert disk["backend"] == "nvmet"
    assert disk["hostnqn"] == f"{BASE}:host.{worker_id}"
    view = _resources(client, auth_headers)
    assert all(x["owner"] == f"system:{worker_id}"
               for k in ("volumes", "subsystems", "namespaces", "grants", "port_links")
               for x in view["resources"][k])
    nqn = disk["nqn"]
    volume = disk["filename"]
    assert client.delete(f"{_path()}/subsystems/{nqn}", headers=auth_headers).status_code == 409
    assert client.delete(f"{_path()}/volumes/{volume}", headers=auth_headers).status_code == 409
    assert client.post(f"{_path()}/subsystems/{nqn}/namespaces", json={
        "nsid": 2, "volume": volume}, headers=auth_headers).status_code == 409
    assert client.put(f"{_path()}/hosts/{disk['hostnqn']}/credential",
                      json={"secret": SECRET}, headers=auth_headers).status_code == 409
    kick = client.post(f"{_path()}/subsystems/{nqn}/kick", headers=auth_headers)
    assert kick.status_code == 200 and nqn in nvmet_agent_client.kicks
    retry = client.post(f"{_path()}/retry", headers=auth_headers)
    assert retry.status_code == 200 and retry.json()["status"] == "ok"
    assert view["node"]["synced"] is True


def test_operator_cannot_grant_system_managed_host(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    created = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert created.status_code == 201, created.text
    disk = created.json()["disks"][0]
    assert client.post(f"{_path()}/subsystems", json={"nqn": NQN},
                       headers=auth_headers).status_code == 201
    res = client.put(f"{_path()}/subsystems/{NQN}/hosts/{disk['hostnqn']}",
                     headers=auth_headers)
    assert res.status_code == 409, res.text
    assert "system-managed" in res.text


def test_foreign_resources_visible_and_adoptable(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    nqn = BASE + ":foreign-01"
    nvmet_agent_client.snapshot = {
        "revision": 1,
        "ports": [{"port_id": "5", "trsvcid": "4455", "traddr": "0.0.0.0",
                   "adrfam": "ipv4", "deleted": False}],
        "volumes": [{"name": "foreign.img", "size": "1024", "master": "", "deleted": False}],
        "subsystems": [{"nqn": nqn, "deleted": False}],
        "namespaces": [{"nqn": nqn, "nsid": 1, "volume": "foreign.img", "deleted": False}],
        "hosts": [{"hostnqn": HOST_NQN, "secret": SECRET, "tls_psk": "ab" * 32,
                   "generation": 1, "deleted": False}],
        "grants": [{"nqn": nqn, "hostnqn": HOST_NQN, "deleted": False}],
        "port_links": [{"port_id": "5", "nqn": nqn, "deleted": False}],
    }
    nvmet_agent_client.accepted_revision = 1
    nvmet_agent_client.applied_revision = 1
    view = _resources(client, auth_headers)
    assert any(v["foreign"] for v in view["resources"]["volumes"])
    assert any(s["foreign"] for s in view["resources"]["subsystems"])
    assert any(p["protected"] for p in view["resources"]["ports"])
    # 默认端口受保护，不可收编
    assert client.post(f"{_path()}/adopt", json={"kind": "port", "id": "1"},
                       headers=auth_headers).status_code == 409
    for kind, rid, extra in (
        ("volume", "foreign.img", {}),
        ("subsystem", nqn, {}),
        ("namespace", f"{nqn}/1", {}),
        ("port", "5", {}),
        ("host", HOST_NQN, {"secret": SECRET}),
        ("grant", f"{nqn}/{HOST_NQN}", {}),
        ("port_link", f"5/{nqn}", {}),
    ):
        res = client.post(f"{_path()}/adopt", json={"kind": kind, "id": rid, **extra},
                          headers=auth_headers)
        assert res.status_code == 201, (kind, res.text)
    view2 = _resources(client, auth_headers)
    assert not any(x["foreign"] for k in view2["resources"] for x in view2["resources"][k])
    assert all(x["owner"] == "operator" for k in view2["resources"]
               for x in view2["resources"][k]
               if not (k == "ports" and x["id"] == "1"))


def test_unreachable_node_stale_retry_and_audit(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    _resources(client, auth_headers)
    nvmet_agent_client.fail_error = (0, "agent down")
    res = client.post(f"{_path()}/volumes", json={
        "name": "late.img", "size": "1G", "master": ""}, headers=auth_headers)
    assert res.status_code == 201
    assert res.json()["status"] == "failed"
    view = _resources(client, auth_headers)
    assert view["node"]["reachable"] is False and view["node"]["stale"] is True
    assert view["resources"]["volumes"][0]["state"] == "stale"
    assert next(x for x in view["resources"]["ports"] if x.get("protected"))["state"] == "stale"
    nvmet_agent_client.fail_error = None
    retry = client.post(f"{_path()}/retry", headers=auth_headers)
    assert retry.status_code == 200 and retry.json()["status"] == "ok"
    view = _resources(client, auth_headers)
    assert view["node"]["synced"] is True
    assert view["resources"]["volumes"][0]["state"] == "synced"
    ops = client.get(f"{_path()}/operations", headers=auth_headers).json()
    ops_text = json.dumps(ops)
    assert "storage.reconcile" in ops_text or "storage.resource.create.volume" in ops_text
    filtered = client.get(f"{_path()}/operations", params={
        "resource_kind": "volume", "resource_id": "late.img"}, headers=auth_headers).json()
    assert filtered["entries"] and all(e.get("resource_kind") == "volume"
                                       for e in filtered["entries"])
    paged = client.get(f"{_path()}/operations", params={
        "order": "desc", "limit": 1}, headers=auth_headers).json()
    assert len(paged["entries"]) == 1
    older = client.get(f"{_path()}/operations", params={
        "order": "desc", "limit": 1, "before": paged["entries"][0]["id"]},
        headers=auth_headers).json()
    assert older["entries"] and older["entries"][0]["id"] < paged["entries"][0]["id"]


def test_agent_operations_text_search_is_scoped_to_agent(client, auth_headers):
    from control_plane.app.storage import operations

    operations.record("agent.op.one", "ok", agent_id=AGENT_ID,
                      resource_kind="volume", resource_id="needle-alpha")
    operations.record("agent.op.two", "ok", agent_id="b2c3d4e5f601",
                      resource_kind="volume", resource_id="needle-beta")
    res = client.get(f"{_path()}/operations", params={"q": "NEEDLE"},
                     headers=auth_headers)
    assert res.status_code == 200, res.text
    entries = res.json()["entries"]
    assert entries and all(e.get("agent_id") == AGENT_ID for e in entries)
    assert all("needle-alpha" in json.dumps(e) for e in entries)
    miss = client.get(f"{_path()}/operations", params={"q": "no-such-needle"},
                      headers=auth_headers)
    assert miss.status_code == 200 and miss.json()["entries"] == []


def test_disk_delete_removes_system_resources(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    disk = res.json()["disks"][0]
    nqn = disk["nqn"]
    assert any(s["nqn"] == nqn for s in nvmet_agent_client.snapshot["subsystems"])
    dele = client.delete(f"/workers/{worker_id}/luns/disk/{disk['os_tag']}",
                         params={"delete_file": "true"}, headers=auth_headers)
    assert dele.status_code == 200, dele.text
    snap = nvmet_agent_client.snapshot
    assert all(s["deleted"] for s in snap["subsystems"])
    view = _resources(client, auth_headers)
    active = [x for k in view["resources"] for x in view["resources"][k]
              if not x["deleted"] and not x.get("protected")]
    assert active == []


def test_foreign_host_adopt_requires_secret(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    nvmet_agent_client.snapshot = {
        "revision": 1, "ports": [], "volumes": [], "subsystems": [],
        "namespaces": [], "grants": [], "port_links": [],
        "hosts": [{"hostnqn": HOST_NQN, "secret": SECRET, "tls_psk": "ab" * 32,
                   "generation": 1, "deleted": False}],
    }
    nvmet_agent_client.accepted_revision = 1
    nvmet_agent_client.applied_revision = 1
    assert client.post(f"{_path()}/adopt", json={"kind": "host", "id": HOST_NQN},
                       headers=auth_headers).status_code == 400


def test_discard_foreign_resource_and_reject_managed(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    nvmet_agent_client.snapshot = {
        "revision": 1,
        "ports": [], "volumes": [{"name": "stray.img", "size": "1024", "master": "",
                                  "deleted": False}],
        "subsystems": [], "namespaces": [], "hosts": [], "grants": [], "port_links": [],
    }
    nvmet_agent_client.accepted_revision = 1
    nvmet_agent_client.applied_revision = 1
    view = _resources(client, auth_headers)
    assert any(v["id"] == "stray.img" and v["foreign"]
               for v in view["resources"]["volumes"])
    res = client.post(f"{_path()}/discard", json={"kind": "volume", "id": "stray.img"},
                      headers=auth_headers)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "ok"
    assert res.json()["resource_id"] == "stray.img"
    view2 = _resources(client, auth_headers)
    assert not any(v["foreign"] for v in view2["resources"]["volumes"])
    assert all(v["deleted"] for v in nvmet_agent_client.snapshot["volumes"])
    managed = client.post(f"{_path()}/volumes", json={
        "name": "managed.img", "size": "1G"}, headers=auth_headers)
    assert managed.status_code == 201
    again = client.post(f"{_path()}/discard", json={"kind": "volume", "id": "managed.img"},
                        headers=auth_headers)
    assert again.status_code == 409


def test_stale_revision_self_heals(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    nvmet_agent_client.accepted_revision = 7
    nvmet_agent_client.applied_revision = 7
    res = client.post(f"{_path()}/volumes", json={
        "name": "late.img", "size": "1G", "master": ""}, headers=auth_headers)
    assert res.status_code == 201, res.text
    assert res.json()["status"] == "ok"
    assert res.json()["resource"]["state"] == "synced"
    assert nvmet_agent_client.snapshot["revision"] == 8
    assert nvmet_agent_client.applied_revision == 8


def test_host_delete_cleans_local_credential(client, auth_headers, nvmet_agent_client):
    from control_plane.app.storage import storage_resources as resources_repo

    _agent(client, auth_headers)
    res = client.post(f"{_path()}/hosts", json={
        "hostnqn": HOST_NQN, "secret": SECRET, "credential_source": "local"},
        headers=auth_headers)
    assert res.status_code == 201, res.text
    assert resources_repo.get_host_credential(AGENT_ID, HOST_NQN) is not None
    dele = client.delete(f"{_path()}/hosts/{HOST_NQN}", headers=auth_headers)
    assert dele.status_code == 200, dele.text
    assert resources_repo.get_resource(AGENT_ID, "host", HOST_NQN) is None
    assert resources_repo.get_host_credential(AGENT_ID, HOST_NQN) is None


def test_nvmet_disk_delete_failure_keeps_worker_disk(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    created = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert created.status_code == 201, created.text
    disk = created.json()["disks"][0]
    nvmet_agent_client.fail_error = (0, "agent down")
    dele = client.delete(f"/workers/{worker_id}/luns/disk/{disk['os_tag']}",
                         params={"delete_file": "true"}, headers=auth_headers)
    assert dele.status_code == 502, dele.text
    worker = client.get(f"/workers/{worker_id}", headers=auth_headers).json()
    assert any(d["os_tag"] == disk["os_tag"] for d in worker["disks"])


def test_system_host_tombstone_revived_for_next_disk(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    first = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert first.status_code == 201, first.text
    disk = first.json()["disks"][0]
    nvmet_agent_client.apply_steps = [{"step": "namespace.delete", "status": "failed"}]
    nvmet_agent_client.apply_error = "simulated partial failure"
    failed = client.delete(f"/workers/{worker_id}/luns/disk/{disk['os_tag']}",
                           params={"delete_file": "true"}, headers=auth_headers)
    assert failed.status_code == 502, failed.text
    nvmet_agent_client.apply_steps = []
    nvmet_agent_client.apply_error = ""
    second = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "debian", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert second.status_code == 201, second.text
    hostnqn = f"{BASE}:host.{worker_id}"
    snap = nvmet_agent_client.snapshot
    assert any(h["hostnqn"] == hostnqn and not h.get("deleted") for h in snap["hosts"])


def test_tombstone_cleanup_does_not_delete_revived_resource(
        client, auth_headers, nvmet_agent_client, monkeypatch):
    from control_plane.app.fleet import storage_resources as storage_svc
    from control_plane.app.storage import storage_resources as repo

    _agent(client, auth_headers)
    spec = {"name": "revived.img", "size": "1G", "master": ""}
    repo.upsert_resource(AGENT_ID, "volume", "revived.img", spec,
                         owner_kind="operator", deleted=True)
    original_list = repo.list_resources

    def racing_list(*args, **kwargs):
        rows = original_list(*args, **kwargs)
        # 快照取得后，另一个流程复活了该墓碑行
        repo.upsert_resource(AGENT_ID, "volume", "revived.img", spec,
                             owner_kind="operator", deleted=False)
        return rows

    monkeypatch.setattr(storage_svc.repo, "list_resources", racing_list)
    storage_svc._cleanup_tombstones(AGENT_ID, {
        "volumes": [], "ports": [], "subsystems": [], "namespaces": [],
        "hosts": [], "grants": [], "port_links": [],
    })
    row = repo.get_resource(AGENT_ID, "volume", "revived.img")
    assert row is not None and row["deleted"] is False


def test_refresh_node_state_success_clears_old_error_and_retry(
        client, auth_headers, nvmet_agent_client):
    from control_plane.app.storage import storage_resources as repo

    _agent(client, auth_headers)
    repo.upsert_node_state(AGENT_ID, reachable=False, last_error="old failure",
                           retry_count=3,
                           next_retry_at="2026-12-16T00:00:00+00:00")
    view = _resources(client, auth_headers)
    node = view["node"]
    assert node["reachable"] is True
    assert node["last_error"] == ""
    assert node["retry_count"] == 0
    assert node["next_retry_at"] == ""


def test_refresh_node_state_preserves_error_while_not_converged(
        client, auth_headers, nvmet_agent_client):
    from control_plane.app.storage import storage_resources as repo

    _agent(client, auth_headers)
    nvmet_agent_client.accepted_revision = 5
    nvmet_agent_client.applied_revision = 4
    repo.upsert_node_state(AGENT_ID, desired_revision=5, observed_revision=4,
                           reachable=False, last_error="reconcile pending",
                           retry_count=2,
                           next_retry_at="2099-01-01T00:00:00+00:00")
    view = _resources(client, auth_headers)
    node = view["node"]
    assert node["reachable"] is True
    assert node["observed_revision"] == 4
    assert node["desired_revision"] == 5
    assert node["last_error"] == "reconcile pending"
    assert node["retry_count"] == 2
    assert node["next_retry_at"] == "2099-01-01T00:00:00+00:00"


def test_refresh_node_state_preserves_error_when_agent_last_result_partial(
        client, auth_headers, nvmet_agent_client):
    from control_plane.app.storage import storage_resources as repo

    _agent(client, auth_headers)
    nvmet_agent_client.accepted_revision = 3
    nvmet_agent_client.applied_revision = 3
    nvmet_agent_client.last_result_status = "partial"
    repo.upsert_node_state(AGENT_ID, desired_revision=3, observed_revision=3,
                           reachable=False, last_error="apply partially failed",
                           retry_count=2,
                           next_retry_at="2099-01-01T00:00:00+00:00")
    view = _resources(client, auth_headers)
    node = view["node"]
    assert node["last_error"] == "apply partially failed"
    assert node["retry_count"] == 2
    assert node["next_retry_at"] == "2099-01-01T00:00:00+00:00"


def test_refresh_node_state_preserves_reachable_side_error(
        client, auth_headers, nvmet_agent_client):
    """已接受快照但控制面步骤失败（如 kick）时，refresh 不得吞掉错误。"""
    from control_plane.app.storage import storage_resources as repo

    _agent(client, auth_headers)
    nvmet_agent_client.accepted_revision = 2
    nvmet_agent_client.applied_revision = 2
    repo.upsert_node_state(AGENT_ID, desired_revision=2, observed_revision=2,
                           reachable=True, last_error=f"kick subsystem {NQN} failed: timeout",
                           retry_count=1,
                           next_retry_at="2099-01-01T00:00:00+00:00")
    view = _resources(client, auth_headers)
    node = view["node"]
    assert node["last_error"] == f"kick subsystem {NQN} failed: timeout"
    assert node["retry_count"] == 1
    assert node["next_retry_at"] == "2099-01-01T00:00:00+00:00"


def test_protected_default_port_projection_for_desired_row(
        client, auth_headers, nvmet_agent_client):
    from control_plane.app.storage import storage_resources as repo

    _agent(client, auth_headers)
    nvmet_agent_client.default_port["port_id"] = "2"
    repo.upsert_resource(AGENT_ID, "port", "2", {
        "port_id": "2", "trsvcid": "4421", "traddr": "0.0.0.0",
        "adrfam": "ipv4", "trtype": "tcp", "tsas": "tls1.3",
    }, owner_kind="operator")
    view = _resources(client, auth_headers)
    port = next(p for p in view["resources"]["ports"] if p["id"] == "2")
    assert port["protected"] is True


def test_tombstone_conditional_delete_checks_generation_and_credential(
        client, auth_headers):
    from control_plane.app.storage import storage_resources as repo

    _agent(client, auth_headers)
    spec = {"name": "gen.img", "size": "1G", "master": ""}
    row = repo.upsert_resource(AGENT_ID, "volume", "gen.img", spec, deleted=True)
    assert repo.delete_resource_if_tombstone(
        AGENT_ID, "volume", "gen.img", row["generation"] + 1) is False
    assert repo.get_resource(AGENT_ID, "volume", "gen.img") is not None
    assert repo.delete_resource_if_tombstone(
        AGENT_ID, "volume", "gen.img", row["generation"]) is True
    assert repo.get_resource(AGENT_ID, "volume", "gen.img") is None

    repo.upsert_host_credential(AGENT_ID, HOST_NQN, SECRET)
    host = repo.upsert_resource(
        AGENT_ID, "host", HOST_NQN,
        {"hostnqn": HOST_NQN, "credential_source": "local"}, deleted=True)
    assert repo.delete_resource_if_tombstone(
        AGENT_ID, "host", HOST_NQN, host["generation"],
        delete_host_credential=True) is True
    assert repo.get_host_credential(AGENT_ID, HOST_NQN) is None

    worker_source_host = BASE + ":host.worker-02"
    repo.upsert_host_credential(AGENT_ID, worker_source_host, SECRET)
    try:
        host = repo.upsert_resource(
            AGENT_ID, "host", worker_source_host,
            {"hostnqn": worker_source_host, "credential_source": "worker:worker-01"},
            deleted=True)
        assert repo.delete_resource_if_tombstone(
            AGENT_ID, "host", worker_source_host, host["generation"],
            delete_host_credential=True) is True
        assert repo.get_host_credential(AGENT_ID, worker_source_host) is not None
    finally:
        repo.delete_host_credential(AGENT_ID, worker_source_host)


def test_port_management_rejected_when_default_port_unobservable(
        client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)

    def offline():
        raise RuntimeError("agent offline")

    nvmet_agent_client.capabilities = offline
    for pid in ("2", "3"):
        res = client.post(f"{_path()}/ports", json={
            "port_id": pid, "trsvcid": "4421"}, headers=auth_headers)
        assert res.status_code == 409, pid
        assert "not observable" in res.json()["detail"]
    res = client.delete(f"{_path()}/ports/2", headers=auth_headers)
    assert res.status_code == 409
    assert "not observable" in res.json()["detail"]

    nvmet_agent_client.capabilities = lambda: {}
    res = client.post(f"{_path()}/ports", json={
        "port_id": "2", "trsvcid": "4421"}, headers=auth_headers)
    assert res.status_code == 409


def test_custom_default_port_uses_observed_port_id(
        client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    nvmet_agent_client.default_port["port_id"] = "4"
    res = client.post(f"{_path()}/ports", json={
        "port_id": "4", "trsvcid": "4421"}, headers=auth_headers)
    assert res.status_code == 409
    assert "protected" in res.json()["detail"]
    res = client.post(f"{_path()}/ports", json={
        "port_id": "2", "trsvcid": "4422"}, headers=auth_headers)
    assert res.status_code == 201, res.text


def test_background_reconcile_audits_only_on_change(client, auth_headers, nvmet_agent_client):
    import datetime as dt

    from control_plane.app.fleet import storage_resources as storage_svc
    from control_plane.app.storage import storage_resources as resources_repo

    _agent(client, auth_headers)
    nvmet_agent_client.fail_error = (0, "agent down")
    res = client.post(f"{_path()}/volumes", json={
        "name": "late.img", "size": "1G", "master": ""}, headers=auth_headers)
    assert res.status_code == 201 and res.json()["status"] == "failed"
    # 模拟状态错误字段清空后的首次后台变化：本次失败应记一条审计
    resources_repo.upsert_node_state(AGENT_ID, last_error="")
    before = operations_text().count('"storage.reconcile"')
    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
    first = storage_svc.reconcile_due_once(future)
    assert first["processed"] >= 1 and first["failed"] >= 1
    after_first = operations_text().count('"storage.reconcile"')
    assert after_first == before + 1
    storage_svc.reconcile_due_once(future + dt.timedelta(days=1))
    assert operations_text().count('"storage.reconcile"') == after_first


def test_nvmet_disk_compensation_uses_nqn_when_ledger_conflicts(
        client, auth_headers, nvmet_agent_client, monkeypatch):
    from control_plane.app.fleet import routes_worker_disks as rwd

    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    first = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
        "disk_agent": AGENT_ID,
    }, headers=auth_headers)
    assert first.status_code == 201, first.text
    first_disk = first.json()["disks"][0]

    real_find = rwd.find_disk_by_os_version
    calls = {"n": 0}

    def conflict_on_commit(record, os_name, os_version):
        calls["n"] += 1
        if calls["n"] == 1:
            return real_find(record, os_name, os_version)
        return {"os": os_name}

    monkeypatch.setattr(rwd, "find_disk_by_os_version", conflict_on_commit)
    second = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "debian", "name": "ubuntu-24.04-master",
        "disk_agent": AGENT_ID,
    }, headers=auth_headers)
    assert second.status_code == 409, second.text
    assert calls["n"] >= 2
    snap = nvmet_agent_client.snapshot
    active_subs = [s for s in snap["subsystems"] if not s.get("deleted")]
    active_vols = [v for v in snap["volumes"] if not v.get("deleted")]
    assert [s["nqn"] for s in active_subs] == [first_disk["nqn"]]
    assert [v["name"] for v in active_vols] == [first_disk["filename"]]
    assert "agent.discard_disk" in operations_text()


def test_nvmet_disk_delete_is_idempotent_after_resource_reconcile(
        client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    created = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert created.status_code == 201, created.text
    disk = created.json()["disks"][0]
    nvmet_agent_client.fail_error = (0, "agent down")
    failed = client.delete(f"/workers/{worker_id}/luns/disk/{disk['os_tag']}",
                           params={"delete_file": "true"}, headers=auth_headers)
    assert failed.status_code == 502, failed.text
    nvmet_agent_client.fail_error = None
    assert client.post(f"{_path()}/retry", headers=auth_headers).status_code == 200
    retried = client.delete(f"/workers/{worker_id}/luns/disk/{disk['os_tag']}",
                            params={"delete_file": "true"}, headers=auth_headers)
    assert retried.status_code == 200, retried.text
    worker = client.get(f"/workers/{worker_id}", headers=auth_headers).json()
    assert worker["disks"] == []


def test_host_worker_credential_source_requires_issued_credential(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    res = client.post(f"{_path()}/hosts", json={
        "hostnqn": HOST_NQN, "secret": SECRET,
        "credential_source": "worker:missing-worker"}, headers=auth_headers)
    assert res.status_code == 409, res.text
    assert "credential" in res.text
    assert all(h["id"] != HOST_NQN for h in _resources(client, auth_headers)["resources"]["hosts"])


def test_adopt_host_with_missing_worker_credential_does_not_delete_foreign(
        client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    nvmet_agent_client.snapshot = {
        "revision": 1, "ports": [], "volumes": [], "subsystems": [],
        "namespaces": [], "grants": [], "port_links": [],
        "hosts": [{"hostnqn": HOST_NQN, "secret": SECRET, "tls_psk": "ab" * 32,
                   "generation": 1, "deleted": False}],
    }
    nvmet_agent_client.accepted_revision = 1
    nvmet_agent_client.applied_revision = 1
    _resources(client, auth_headers)
    res = client.post(f"{_path()}/adopt", json={
        "kind": "host", "id": HOST_NQN,
        "credential_source": "worker:missing-worker"}, headers=auth_headers)
    assert res.status_code == 409, res.text
    snap = nvmet_agent_client.snapshot
    host = next(h for h in snap["hosts"] if h["hostnqn"] == HOST_NQN)
    assert host.get("deleted") is False


def test_nvmet_disk_create_conflict_returns_409_without_issuing_credential(
        client, auth_headers, nvmet_agent_client):
    from db_helpers import credentials_doc

    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    conflict_hostnqn = f"{BASE}:host.{worker_id}"
    assert client.post(f"{_path()}/hosts", json={
        "hostnqn": conflict_hostnqn, "secret": SECRET,
        "credential_source": "local"}, headers=auth_headers).status_code == 201
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "empty", "os": "ubuntu", "size": "16M", "disk_agent": AGENT_ID,
    }, headers=auth_headers)
    assert res.status_code == 409, res.text
    assert worker_id not in credentials_doc().get("credentials", {})
    worker = client.get(f"/workers/{worker_id}", headers=auth_headers).json()
    assert worker["disks"] == []


def test_delete_and_revoke_normalize_nqn_case(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    _create_manual_stack(client, auth_headers)
    assert client.delete(f"{_path()}/subsystems/{NQN.upper()}/hosts/{HOST_NQN.upper()}",
                         headers=auth_headers).status_code == 200
    assert client.delete(f"{_path()}/subsystems/{NQN.upper()}", headers=auth_headers).status_code == 409


def test_volume_master_protection_and_input_validation(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    for body in (
        {"name": "_tpl_ubuntu.img", "size": "1G"},
        {"name": "spot.img", "size": "1G", "master": "ubuntu-24.04-master"},
    ):
        res = client.post(f"{_path()}/volumes", json=body, headers=auth_headers)
        assert res.status_code == 400, res.text
    for body in (
        {"port_id": "2", "trsvcid": "4431", "traddr": "localhost", "adrfam": "ipv4"},
        {"port_id": "2", "trsvcid": "4431", "traddr": "::1", "adrfam": "ipv4"},
        {"port_id": "2", "trsvcid": "4431", "traddr": "fe80::1%eth0", "adrfam": "ipv6"},
        {"port_id": "2", "trsvcid": "4431", "traddr": "::ffff:192.168.1.10",
         "adrfam": "ipv6"},
    ):
        res = client.post(f"{_path()}/ports", json=body, headers=auth_headers)
        assert res.status_code == 400, res.text
    assert client.delete(f"{_path()}/ports/1", headers=auth_headers).status_code == 409
    assert client.post(f"{_path()}/subsystems", json={"nqn": NQN},
                       headers=auth_headers).status_code == 201
    res = client.post(f"{_path()}/subsystems/{NQN}/namespaces", json={
        "nsid": 0x100000000, "volume": "x.img"}, headers=auth_headers)
    assert res.status_code == 400, res.text
    assert _resources(client, auth_headers)["resources"]["volumes"] == []


def test_revoked_credential_not_resurrected_by_disk_create(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    first = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert first.status_code == 201, first.text
    assert client.get(f"/workers/{worker_id}/credential",
                      headers=auth_headers).json()["exists"] is True
    revoked = client.delete(f"/workers/{worker_id}/credential", headers=auth_headers)
    assert revoked.status_code == 200, revoked.text
    second = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "debian", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert second.status_code == 409, second.text
    assert "revoked" in second.text
    assert client.get(f"/workers/{worker_id}/credential",
                      headers=auth_headers).json()["exists"] is False
    worker = client.get(f"/workers/{worker_id}", headers=auth_headers).json()
    assert len(worker["disks"]) == 1


def test_delete_file_retry_after_failed_keep_deletes_volume(client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    created = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert created.status_code == 201, created.text
    disk = created.json()["disks"][0]
    nvmet_agent_client.fail_error = (0, "agent down")
    failed = client.delete(f"/workers/{worker_id}/luns/disk/{disk['os_tag']}",
                           params={"delete_file": "false"}, headers=auth_headers)
    assert failed.status_code == 502, failed.text
    nvmet_agent_client.fail_error = None
    retried = client.delete(f"/workers/{worker_id}/luns/disk/{disk['os_tag']}",
                            params={"delete_file": "true"}, headers=auth_headers)
    assert retried.status_code == 200, retried.text
    snap = nvmet_agent_client.snapshot
    assert any(v["name"] == disk["filename"] and v.get("deleted")
               for v in snap["volumes"]), snap["volumes"]
    worker = client.get(f"/workers/{worker_id}", headers=auth_headers).json()
    assert worker["disks"] == []


def test_worker_disk_status_reports_unreachable_and_failed_tombstone(
        client, auth_headers, nvmet_agent_client):
    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    created = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    disk = created.json()["disks"][0]
    nvmet_agent_client.fail_error = (0, "agent down")
    status = client.get(f"/workers/{worker_id}/disks/status", headers=auth_headers)
    assert status.status_code == 200
    item = status.json()["disks"][0]
    assert item["error"]
    assert item["exported"] is None and item["hosts"] == []

    nvmet_agent_client.fail_error = None
    old_observed = nvmet_agent_client._observed()
    nvmet_agent_client.apply_steps = [{"kind": "subsystem", "id": disk["nqn"],
                                       "action": "delete", "status": "failed",
                                       "error": "busy"}]
    nvmet_agent_client.apply_error = "simulated partial"
    failed = client.delete(f"/workers/{worker_id}/luns/disk/{disk['os_tag']}",
                           params={"delete_file": "true"}, headers=auth_headers)
    assert failed.status_code == 502, failed.text
    nvmet_agent_client.nvmeof_state = lambda: old_observed
    status = client.get(f"/workers/{worker_id}/disks/status", headers=auth_headers)
    assert status.status_code == 200
    item = status.json()["disks"][0]
    assert item["exported"] is True
    assert item["error"] is None


def test_delete_nvmet_disk_without_resource_rows_cleans_node(
        client, auth_headers, nvmet_agent_client):
    from control_plane.app.storage import storage_resources as resources_repo

    _agent(client, auth_headers)
    worker_id = _create_worker(client, auth_headers)
    created = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert created.status_code == 201, created.text
    disk = created.json()["disks"][0]
    for row in resources_repo.list_resources(AGENT_ID):
        resources_repo.delete_resource(AGENT_ID, row["kind"], row["resource_id"])
    # 旧记录没有 backend 字段：删除时按能力探测识别为 nvmet
    from control_plane.app.storage import workers as workers_repo
    workers = workers_repo.load()
    workers[worker_id]["disks"][0].pop("backend", None)
    workers_repo.save(workers)
    deleted = client.delete(f"/workers/{worker_id}/luns/disk/{disk['os_tag']}",
                            params={"delete_file": "true"}, headers=auth_headers)
    assert deleted.status_code == 200, deleted.text
    snap = nvmet_agent_client.snapshot
    assert any(s["nqn"] == disk["nqn"] and s.get("deleted") for s in snap["subsystems"])
    assert any(v["name"] == disk["filename"] and v.get("deleted") for v in snap["volumes"])
    assert client.get(f"/workers/{worker_id}", headers=auth_headers).json()["disks"] == []


def test_action_projection_policy_matrix():
    from control_plane.app.fleet import storage_policy, storage_resources as svc

    def decide(resource, resources=None, **kw):
        opts = {"can_write": True, "reachable": True}
        opts.update(kw)
        return storage_policy.project_actions(resource, resources or {}, **opts)

    # viewer: no write actions
    sub = {"kind": "subsystem", "id": "n1", "owner_kind": "operator", "owner": "operator", "deleted": False}
    viewer = decide(sub, can_write=False)
    assert viewer["allowed_actions"] == []
    assert viewer["blocked_actions"]["remove"] == "not_admin"
    assert viewer["blocked_actions"]["kick"] == "not_admin"

    # operator on unreachable node: expected-state writes stay allowed, kick blocked
    unreachable = decide(sub, reachable=False)
    assert "remove" in unreachable["allowed_actions"]
    assert unreachable["blocked_actions"]["kick"] == "node_unreachable"

    # system managed and protected/referenced
    system = {**sub, "owner_kind": "system", "owner": "system:0123456789ab", "owner_ref": "0123456789ab"}
    assert decide(system)["blocked_actions"]["remove"] == "system_managed"
    assert "kick" in decide(system)["allowed_actions"]
    protected = {"kind": "port", "id": "1", "owner_kind": "system", "owner": "system", "protected": True}
    assert decide(protected)["blocked_actions"]["remove"] == "protected"
    foreign_protected = {**protected, "owner_kind": "foreign", "owner": "foreign", "foreign": True}
    assert decide(foreign_protected)["blocked_actions"]["adopt"] == "protected"
    assert decide(foreign_protected)["blocked_actions"]["discard"] == "protected"
    referenced = decide(sub, refs=["namespace n1/1"])
    assert "remove" not in referenced["allowed_actions"]
    assert referenced["blocked_actions"]["remove"] == "referenced"

    # foreign adopt/discard and parent preconditions
    foreign_vol = {"kind": "volume", "id": "v1", "owner_kind": "foreign", "owner": "foreign", "deleted": False}
    foreign_sub = {"kind": "subsystem", "id": "n1", "owner_kind": "foreign", "owner": "foreign", "deleted": False}
    foreign_ns = {"kind": "namespace", "id": "n1/1", "owner_kind": "foreign", "owner": "foreign", "deleted": False,
                  "spec": {"nqn": "n1", "volume": "v1"}}
    actions = decide(foreign_vol)
    assert {"adopt", "discard"} <= set(actions["allowed_actions"])
    assert actions["blocked_actions"]["remove"] == "not_managed"
    assert "discard" in decide(foreign_vol, reachable=False)["allowed_actions"]
    assert "adopt" in decide(foreign_vol, reachable=False)["allowed_actions"]
    resources = {"volumes": [foreign_vol], "subsystems": [foreign_sub], "namespaces": [foreign_ns],
                 "ports": [], "hosts": [], "grants": [], "port_links": []}
    assert decide(foreign_ns, resources)["blocked_actions"]["adopt"] == "parent_not_operator"
    resources["subsystems"] = [{**foreign_sub, "owner_kind": "operator", "owner": "operator", "foreign": False}]
    resources["volumes"] = [{**foreign_vol, "owner_kind": "operator", "owner": "operator", "foreign": False}]
    assert "adopt" in decide(foreign_ns, resources)["allowed_actions"]
    resources["volumes"] = []
    assert decide(foreign_ns, resources)["blocked_actions"]["adopt"] == "parent_missing"

    # host credentials: worker-managed and non-local hosts cannot be edited
    local_host = {"kind": "host", "id": "h1", "owner_kind": "operator", "owner": "operator",
                  "deleted": False, "spec": {"credential_source": "local"}}
    worker_host = {"kind": "host", "id": "h2", "owner_kind": "system", "owner": "system:0123456789ab",
                   "deleted": False, "spec": {"credential_source": "worker:0123456789ab"}}
    other_host = {"kind": "host", "id": "h3", "owner_kind": "operator", "owner": "operator",
                  "deleted": False, "spec": {"credential_source": "worker:0123456789ab"}}
    assert "set_credential" in decide(local_host, reachable=False)["allowed_actions"]
    assert decide(worker_host)["blocked_actions"]["set_credential"] == "credential_managed_by_worker"
    assert decide(other_host)["blocked_actions"]["set_credential"] == "not_local_credential"


def test_topology_projects_permissions_and_resource_actions(client, auth_headers, nvmet_agent_client):
    from control_plane.app.fleet import storage_resources as svc

    _agent(client, auth_headers)
    _create_manual_stack(client, auth_headers)
    view = _resources(client, auth_headers)
    assert view["permissions"] == {"can_write": True}
    for kind in ("volumes", "ports", "subsystems", "namespaces", "hosts", "grants", "port_links"):
        for resource in view["resources"][kind]:
            assert isinstance(resource["allowed_actions"], list)
            assert isinstance(resource["blocked_actions"], dict)
    volume = next(x for x in view["resources"]["volumes"] if x["id"] == "data.img")
    assert "remove" not in volume["allowed_actions"]
    assert volume["blocked_actions"]["remove"] == "referenced"
    namespace = next(x for x in view["resources"]["namespaces"] if x["id"] == f"{NQN}/1")
    assert "remove" in namespace["allowed_actions"]
    port1 = next(x for x in view["resources"]["ports"] if x["id"] == "1")
    assert port1["protected"] is True
    assert port1["blocked_actions"]["remove"] == "protected"

    readonly = svc.topology_view(AGENT_ID, can_write=False)
    assert readonly["permissions"] == {"can_write": False}
    for kind in ("volumes", "ports", "subsystems", "namespaces", "hosts", "grants", "port_links"):
        for resource in readonly["resources"][kind]:
            assert resource["allowed_actions"] == []
            assert resource["blocked_actions"]["remove"] == "not_admin"

    nvmet_agent_client.fail_error = (0, "agent down")
    stale = _resources(client, auth_headers)
    assert stale["node"]["reachable"] is False
    volume = next(x for x in stale["resources"]["volumes"] if x["id"] == "data.img")
    assert volume["blocked_actions"]["remove"] == "referenced"
    assert stale["resources"]["subsystems"][0]["blocked_actions"]["kick"] == "node_unreachable"


def test_host_create_with_generate_secret_and_generate_endpoint(
        client, auth_headers, nvmet_agent_client):
    from control_plane.app.fleet.credentials import _validate_dhhc1
    from control_plane.app.storage import storage_resources as resources_repo

    _agent(client, auth_headers)
    hostnqn = BASE + ":host.generated"
    assert client.post(f"{_path()}/hosts", json={
        "hostnqn": hostnqn, "generate_secret": True, "credential_source": "local"},
        headers=auth_headers).status_code == 201
    stored = resources_repo.get_host_credential(AGENT_ID, hostnqn)["secret"]
    _validate_dhhc1(stored)

    # 互斥与缺失校验
    assert client.post(f"{_path()}/hosts", json={
        "hostnqn": BASE + ":host.bad", "secret": SECRET, "generate_secret": True},
        headers=auth_headers).status_code == 400
    assert client.post(f"{_path()}/hosts", json={
        "hostnqn": BASE + ":host.bad"}, headers=auth_headers).status_code == 400
    assert client.post(f"{_path()}/hosts", json={
        "hostnqn": BASE + ":host.bad", "generate_secret": True,
        "credential_source": "worker:worker-01"}, headers=auth_headers).status_code == 400

    gen = client.post(f"{_path()}/hosts/{hostnqn}/credential/generate", headers=auth_headers)
    assert gen.status_code == 200
    assert gen.json()["operation_id"]
    assert "DHHC-1:" not in gen.text
    rotated = resources_repo.get_host_credential(AGENT_ID, hostnqn)["secret"]
    _validate_dhhc1(rotated)
    assert rotated != stored
    ops = client.get(f"{_path()}/operations", headers=auth_headers).json()
    assert any(e["op"] == "storage.resource.credential.host" for e in ops["entries"])
    assert rotated not in json.dumps(ops)

    # worker-managed host 不能由控制面重新生成
    worker_id = _create_worker(client, auth_headers)
    disk_res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert disk_res.status_code == 201, disk_res.text
    host_nqn = disk_res.json()["disks"][0]["hostnqn"]
    res = client.post(f"{_path()}/hosts/{host_nqn}/credential/generate", headers=auth_headers)
    assert res.status_code == 409
    assert "Worker workflow" in res.text
