"""控制面→Agent 凭据期望状态对账测试：资源快照、失败可见、对账补推与吊销、剪除与清理。"""

import base64
import hashlib
import json
import zlib

from control_plane.app.fleet.credentials import reconcile_credentials_once
from db_helpers import operations_text, pushes_doc, credentials_doc

AGENT_BODY = {
    "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
    "role": {"disk": True, "cd": False}, "tags": ["storage", "nvmet"],
}


def make_secret(key: bytes = b"0123456789abcdef0123456789abcdef") -> str:
    return "DHHC-1:01:" + base64.b64encode(key + zlib.crc32(key).to_bytes(4, "little")).decode()


NVMET_CAPS = {
    "base_nqn": "nqn.2026-07.com.test", "cd": False, "backend": "nvmet",
    "port": {"port_id": "1", "trsvcid": "4421", "traddr": "0.0.0.0",
             "adrfam": "ipv4", "tsas": "tls1.3"},
}


def _create_worker(client, auth_headers) -> str:
    res = client.post("/workers", json={}, headers=auth_headers)
    assert res.status_code == 201, res.text
    return res.json()["worker_id"]


def _setup_agent_and_disk(client, auth_headers, mock_agent_client,
                          nvmet: bool = True) -> tuple[str, str]:
    if nvmet:
        mock_agent_client.capabilities = lambda: dict(NVMET_CAPS)
    res = client.post("/agents", json=AGENT_BODY, headers=auth_headers)
    assert res.status_code == 201, res.text
    worker_id = _create_worker(client, auth_headers)
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    return worker_id, res.json()["disks"][0]["nqn"]


def _push_count() -> int:
    return operations_text().count('"credential.push"')


def test_push_state_recorded_and_projected(client, auth_headers, mock_agent_client):
    worker_id, nqn = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    secret = make_secret()
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
                     headers=auth_headers)
    assert res.status_code == 200
    push = res.json()["push"]
    assert push["result"] == "ok" and push["updated_at"]
    assert push["agents"] == [{"agent_id": "a1b2c3d4e5f6", "result": "ok",
                               "updated_at": push["agents"][0]["updated_at"]}]
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"].endswith(f":host.{worker_id}"))
    assert host["secret"] == secret
    assert any(l["nqn"] == nqn for l in mock_agent_client.nvme.snapshot["port_links"])
    body = client.get(f"/workers/{worker_id}/credential", headers=auth_headers)
    assert body.json()["push"] == push
    assert secret not in body.text
    raw = pushes_doc()
    assert "sha256:" in json.dumps(raw) and secret not in json.dumps(raw)


def test_push_degraded_when_host_tls_disabled(client, auth_headers, mock_agent_client):
    worker_id, nqn = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    mock_agent_client.nvme.apply_steps = [{
        "kind": "grant", "id": f"{nqn}/x", "action": "set-tls-key",
        "status": "failed", "error": "TLS port disabled (NVMET_TLS_PORT_ID is empty)",
    }]
    mock_agent_client.nvme.apply_error = (
        "grant x set-tls-key: TLS port disabled (NVMET_TLS_PORT_ID is empty)")
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
                     headers=auth_headers)
    push = res.json()["push"]
    assert push["result"] == "degraded"
    assert push["agents"][0]["result"] == "degraded"
    assert "TLS port disabled" in push["agents"][0]["error"]


def test_push_failed_on_non_tls_step_failure(client, auth_headers, mock_agent_client):
    worker_id, nqn = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    mock_agent_client.nvme.apply_steps = [{
        "kind": "grant", "id": f"{nqn}/x", "action": "grant",
        "status": "failed", "error": "subsystem not found",
    }]
    mock_agent_client.nvme.apply_error = "grant x grant: subsystem not found"
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
                     headers=auth_headers)
    assert res.json()["push"]["result"] == "failed"
    assert "subsystem not found" in res.json()["push"]["agents"][0]["error"]


def test_reconcile_repushes_when_key_missing(client, auth_headers, mock_agent_client):
    worker_id, nqn = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    secret = make_secret()
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
                     headers=auth_headers)
    assert res.json()["push"]["result"] == "ok"
    mock_agent_client.nvme.psk_present = False
    count_before = mock_agent_client.nvme.apply_count
    summary = reconcile_credentials_once()
    assert summary == {"targets": 1, "pushed": 1, "skipped": 0, "failed": 0}
    assert mock_agent_client.nvme.apply_count == count_before + 1
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"].endswith(f":host.{worker_id}"))
    assert host["secret"] == secret


def test_generation_advances_and_stale_result_ignored(client, auth_headers, mock_agent_client):
    worker_id, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    seen = []
    original = mock_agent_client.nvme.nvmeof_apply

    def spy(snap):
        seen.append(next(h["generation"] for h in snap["hosts"]
                         if h["hostnqn"].endswith(f":host.{worker_id}")))
        return original(snap)
    mock_agent_client.nvme.nvmeof_apply = spy
    mock_agent_client.nvmeof_apply = spy
    client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
               headers=auth_headers)
    client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret(b"z" * 32)},
               headers=auth_headers)
    assert credentials_doc()["generations"][worker_id] >= 2
    assert seen and seen[0] < seen[-1]
    from control_plane.app.fleet import credentials as wmod
    from control_plane.app.storage import pushes as pushes_repo
    before = pushes_repo.get(worker_id, "a1b2c3d4e5f6")
    assert wmod._set_push_state(worker_id, "a1b2c3d4e5f6", "failed", None,
                                before["generation"] - 1, "stale") is False
    after = pushes_repo.get(worker_id, "a1b2c3d4e5f6")
    assert after["generation"] == before["generation"] and after["result"] == "ok"


def test_push_failure_visible_then_reconcile_recovers(client, auth_headers, mock_agent_client):
    worker_id, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    secret = make_secret()
    mock_agent_client.nvme.fail_error = (0, "agent down")
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
                     headers=auth_headers)
    push = res.json()["push"]
    assert push["result"] == "failed"
    assert "agent down" in push["agents"][0]["error"]
    count_after_failure = _push_count()

    mock_agent_client.nvme.fail_error = None
    summary = reconcile_credentials_once()
    assert summary == {"targets": 1, "pushed": 1, "skipped": 0, "failed": 0}
    assert _push_count() == count_after_failure + 1
    body = client.get(f"/workers/{worker_id}/credential", headers=auth_headers).json()
    assert body["push"]["result"] == "ok"
    summary = reconcile_credentials_once()
    assert summary == {"targets": 1, "pushed": 0, "skipped": 1, "failed": 0}
    assert _push_count() == count_after_failure + 1


def test_reconcile_delivers_revocation_after_outage(client, auth_headers, mock_agent_client):
    worker_id, nqn = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
               headers=auth_headers)
    mock_agent_client.nvme.fail_error = (0, "agent down")
    res = client.delete(f"/workers/{worker_id}/credential", headers=auth_headers)
    assert res.json()["push"]["result"] == "failed"
    body = client.get(f"/workers/{worker_id}/credential", headers=auth_headers).json()
    assert body["exists"] is False and body["push"]["result"] == "failed"

    mock_agent_client.nvme.fail_error = None
    summary = reconcile_credentials_once()
    assert summary == {"targets": 1, "pushed": 1, "skipped": 0, "failed": 0}
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"].endswith(f":host.{worker_id}"))
    assert host["deleted"] is True
    assert nqn in mock_agent_client.nvme.kicks
    body = client.get(f"/workers/{worker_id}/credential", headers=auth_headers).json()
    assert body["push"]["result"] == "ok"


def test_reconcile_covers_crash_gap(client, auth_headers, mock_agent_client):
    worker_id, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    # 删掉推送台账，模拟「凭据已签发但推送记录未写」的崩溃缝隙
    from control_plane.app.storage import pushes as pushes_repo
    from control_plane.app.storage.tx import tx
    with tx() as conn:
        pushes_repo.delete_pair(worker_id, "a1b2c3d4e5f6", conn)
    secret = credentials_doc()["credentials"][worker_id]["secret"]
    body = client.get(f"/workers/{worker_id}/credential", headers=auth_headers).json()
    assert body["exists"] is True and body["push"]["result"] == "pending"
    summary = reconcile_credentials_once()
    assert summary == {"targets": 1, "pushed": 1, "skipped": 0, "failed": 0}
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"].endswith(f":host.{worker_id}"))
    assert host["secret"] == secret
    assert client.get(f"/workers/{worker_id}/credential",
                      headers=auth_headers).json()["push"]["result"] == "ok"


def test_reconcile_prunes_stale_records_and_repushes_after_reregister(
        client, auth_headers, mock_agent_client):
    worker_id, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
               headers=auth_headers)
    assert f"{worker_id}/a1b2c3d4e5f6" in pushes_doc()["pushes"]
    res = client.delete("/agents/a1b2c3d4e5f6", headers=auth_headers)
    assert res.status_code in (200, 204), res.text
    summary = reconcile_credentials_once()
    assert summary["targets"] == 0
    assert f"{worker_id}/a1b2c3d4e5f6" not in pushes_doc()["pushes"]
    body = client.get(f"/workers/{worker_id}/credential", headers=auth_headers).json()
    assert body["exists"] is True
    assert body["push"] == {"result": "none", "updated_at": None, "agents": []}
    res = client.post("/agents", json=AGENT_BODY, headers=auth_headers)
    assert res.status_code == 201, res.text
    summary = reconcile_credentials_once()
    assert summary == {"targets": 1, "pushed": 1, "skipped": 0, "failed": 0}


def test_non_nvmet_target_marked_na(client, auth_headers, mock_agent_client):
    worker_id, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client, nvmet=False)
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
                     headers=auth_headers)
    push = res.json()["push"]
    assert push["result"] == "n/a" and push["agents"][0]["result"] == "n/a"
    summary = reconcile_credentials_once()
    assert summary == {"targets": 1, "pushed": 0, "skipped": 1, "failed": 0}
    assert "no nvmet host resource" in operations_text()


def test_credential_less_worker_not_pushed(client, auth_headers, mock_agent_client):
    worker_id, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client, nvmet=False)
    assert not pushes_doc()["pushes"]
    summary = reconcile_credentials_once()
    assert summary == {"targets": 1, "pushed": 0, "skipped": 1, "failed": 0}
    body = client.get(f"/workers/{worker_id}/credential", headers=auth_headers).json()
    assert body["exists"] is False
    assert body["push"] == {"result": "none", "updated_at": None, "agents": []}


def test_revoke_still_retried_after_history_exists(client, auth_headers, mock_agent_client):
    worker_id, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
               headers=auth_headers)
    mock_agent_client.nvme.fail_error = (0, "agent down")
    client.delete(f"/workers/{worker_id}/credential", headers=auth_headers)
    mock_agent_client.nvme.fail_error = None
    assert reconcile_credentials_once()["pushed"] == 1
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"].endswith(f":host.{worker_id}"))
    assert host["deleted"] is True


def _credential_keys() -> list[str]:
    return list((credentials_doc().get("credentials") or {}).keys())


def _push_keys() -> list[str]:
    return list((pushes_doc().get("pushes") or {}).keys())


def test_worker_delete_forgets_credential(client, auth_headers, mock_agent_client):
    worker_id, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
               headers=auth_headers)
    assert _credential_keys() == [worker_id]
    assert _push_keys() == [f"{worker_id}/a1b2c3d4e5f6"]
    res = client.delete(f"/workers/{worker_id}", headers=auth_headers)
    assert res.status_code == 200, res.text
    assert _credential_keys() == [] and _push_keys() == []
    assert '"credential.forget"' in operations_text()
    replacement_id = _create_worker(client, auth_headers)
    body = client.get(f"/workers/{replacement_id}/credential", headers=auth_headers).json()
    assert body["exists"] is False
    assert body["push"] == {"result": "none", "updated_at": None, "agents": []}


def test_batch_worker_delete_forgets_credential(client, auth_headers, mock_agent_client):
    w1, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    w2 = _create_worker(client, auth_headers)
    res = client.post(f"/workers/{w2}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    for worker_id in (w1, w2):
        res = client.put(f"/workers/{worker_id}/credential",
                         json={"secret": make_secret()}, headers=auth_headers)
        assert res.status_code == 200, res.text
    assert sorted(_credential_keys()) == sorted([w1, w2])
    res = client.post("/workers/delete/batch",
                      json={"worker_ids": [w1, w2]}, headers=auth_headers)
    assert res.status_code == 200, res.text
    assert [item["worker_id"] for item in res.json()["succeeded"]] == [w1, w2]
    assert _credential_keys() == [] and _push_keys() == []


def test_stale_credential_push_rejected_before_apply(client, auth_headers, mock_agent_client):
    worker_id, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    from control_plane.app.fleet import credentials as cred_mod
    from control_plane.app.fleet import storage_resources as storage_svc

    entry = credentials_doc()["credentials"][worker_id]
    old_gen = int(entry["generation"])
    newer = cred_mod._next_generation(worker_id)
    assert newer > old_gen
    before = json.dumps(mock_agent_client.nvme.snapshot, sort_keys=True)
    applies = mock_agent_client.nvme.apply_count
    res = storage_svc.sync_worker_credential_agent(
        worker_id, "a1b2c3d4e5f6", make_secret(b"q" * 32), old_gen,
        operation_id="op-stale-credential")
    assert res["status"] == "stale"
    assert json.dumps(mock_agent_client.nvme.snapshot, sort_keys=True) == before
    assert mock_agent_client.nvme.apply_count == applies


def test_credential_push_advances_desired_revision(client, auth_headers, mock_agent_client):
    worker_id, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    path = "/agents/a1b2c3d4e5f6/nvmeof"
    before = client.get(path, headers=auth_headers).json()["node"]["desired_revision"]
    res = client.put(f"/workers/{worker_id}/credential",
                     json={"secret": make_secret(b"r" * 32)}, headers=auth_headers)
    assert res.status_code == 200 and res.json()["push"]["result"] == "ok"
    view = client.get(path, headers=auth_headers).json()
    assert view["node"]["desired_revision"] > before
    assert view["node"]["observed_revision"] == view["node"]["desired_revision"]
    assert view["node"]["synced"] is True


def test_revocation_kick_failure_is_retried(client, auth_headers, mock_agent_client):
    from control_plane.app.fleet.client import AgentAPIError

    worker_id, nqn = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    secret = make_secret(b"s" * 32)
    client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
               headers=auth_headers)
    original = mock_agent_client.nvme.nvmeof_action
    failing = {"on": True}

    def action(act, **kw):
        if act == "kick" and failing["on"]:
            raise AgentAPIError("a1b2c3d4e5f6", 503, "kick backend unavailable")
        return original(act, **kw)

    mock_agent_client.nvme.nvmeof_action = action
    mock_agent_client.nvmeof_action = action
    res = client.delete(f"/workers/{worker_id}/credential", headers=auth_headers)
    assert res.status_code == 200
    push = res.json()["push"]
    assert push["result"] == "failed"
    assert "kick backend unavailable" in push["agents"][0]["error"]
    assert nqn not in mock_agent_client.nvme.kicks

    failing["on"] = False
    summary = reconcile_credentials_once()
    assert summary == {"targets": 1, "pushed": 1, "skipped": 0, "failed": 0}
    assert nqn in mock_agent_client.nvme.kicks
    body = client.get(f"/workers/{worker_id}/credential", headers=auth_headers).json()
    assert body["push"]["result"] == "ok"


def test_operator_host_owned_by_worker_receives_credential(
        client, auth_headers, mock_agent_client):
    """无系统盘时，引用 worker:<id> 的 operator host 所在 Agent 也是凭据目标。"""
    mock_agent_client.capabilities = lambda: dict(NVMET_CAPS)
    assert client.post("/agents", json=AGENT_BODY, headers=auth_headers).status_code == 201
    worker_id = _create_worker(client, auth_headers)
    initial = make_secret()
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": initial},
                     headers=auth_headers)
    assert res.status_code == 200, res.text
    host_nqn = f"{NVMET_CAPS['base_nqn']}:host.operator-01"
    res = client.post("/agents/a1b2c3d4e5f6/nvmeof/hosts", json={
        "hostnqn": host_nqn, "secret": initial,
        "credential_source": f"worker:{worker_id}",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    new_secret = make_secret(b"z" * 32)
    res = client.put(f"/workers/{worker_id}/credential", json={"secret": new_secret},
                     headers=auth_headers)
    assert res.status_code == 200, res.text
    assert res.json()["push"]["result"] == "ok"
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"] == host_nqn)
    assert host["secret"] == new_secret


def test_reconcile_delivers_revocation_without_push_history(
        client, auth_headers, mock_agent_client):
    """推送记录被剪除但存在 generation 墓碑：吊销仍须重放，不能被 no-op 判定跳过。"""
    worker_id, _ = _setup_agent_and_disk(client, auth_headers, mock_agent_client)
    client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
               headers=auth_headers)
    mock_agent_client.nvme.fail_error = (0, "agent down")
    assert client.delete(f"/workers/{worker_id}/credential",
                         headers=auth_headers).status_code == 200
    from control_plane.app.storage import pushes as pushes_repo
    from control_plane.app.storage.tx import tx
    with tx() as conn:
        pushes_repo.delete_pair(worker_id, "a1b2c3d4e5f6", conn)
    mock_agent_client.nvme.fail_error = None
    summary = reconcile_credentials_once()
    assert summary == {"targets": 1, "pushed": 1, "skipped": 0, "failed": 0}
    host = next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"].endswith(f":host.{worker_id}"))
    assert host["deleted"] is True


def test_deleted_operator_host_tombstone_is_not_credential_target(client):
    """已删除 host 墓碑不再让旧 Agent 永远成为 worker 凭据目标。"""
    from control_plane.app.fleet import storage_resources as svc
    from control_plane.app.storage import storage_resources as repo

    worker_id = "0123456789ab"
    host_nqn = f"{NVMET_CAPS['base_nqn']}:host.deleted"
    repo.upsert_resource("a1b2c3d4e5f6", "host", host_nqn, {
        "hostnqn": host_nqn, "credential_source": f"worker:{worker_id}",
    }, deleted=True)
    assert svc.worker_credential_agents(worker_id) == []
