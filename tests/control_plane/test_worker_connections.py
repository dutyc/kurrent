"""Worker 在线连接投影：状态裁决、总体统计与 ETag / 304 条件查询。"""

from control_plane.app.fleet.registry import registry as agents

AGENT_A = "a1b2c3d4e5f6"
AGENT_B = "b2c3d4e5f6a7"


def _register_agent(client, auth_headers, agent_id: str):
    res = client.post("/agents", json={
        "id": agent_id,
        "base_url": f"http://{agent_id}:8000",
        "role": {"disk": True, "cd": False},
        "tags": ["storage", "nvmet"],
    }, headers=auth_headers)
    assert res.status_code == 201, res.text


def _create_worker(client, auth_headers, **payload) -> str:
    res = client.post("/workers", json=payload, headers=auth_headers)
    assert res.status_code == 201, res.text
    return res.json()["worker_id"]


def _create_disk(client, auth_headers, worker_id: str, agent_id: str,
                 os_name: str = "ubuntu") -> dict:
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "empty", "os": os_name, "size": "40G", "disk_agent": agent_id,
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    return res.json()["disks"][0]


def _status(client, auth_headers, **headers):
    return client.get("/workers/connection-status", headers={**auth_headers, **headers})


def _by_worker(body: dict) -> dict:
    return {item["worker_id"]: item for item in body["workers"]}


def test_connection_status_states_and_summary(client, auth_headers, nvmet_agent_client):
    _register_agent(client, auth_headers, AGENT_A)

    idle_id = _create_worker(client, auth_headers)
    online_id = _create_worker(client, auth_headers)
    offline_id = _create_worker(client, auth_headers)
    _create_disk(client, auth_headers, online_id, AGENT_A, "ubuntu")
    offline_disk = _create_disk(client, auth_headers, offline_id, AGENT_A, "debian")

    for grant in nvmet_agent_client.snapshot.get("grants", []):
        if grant["nqn"] == offline_disk["nqn"]:
            grant["deleted"] = True

    res = _status(client, auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    views = _by_worker(body)

    assert views[idle_id]["state"] == "unconfigured"
    assert views[idle_id]["total_disks"] == 0
    assert views[idle_id]["online_disks"] == 0

    assert views[online_id]["state"] == "online"
    assert views[online_id]["total_disks"] == 1
    assert views[online_id]["online_disks"] == 1
    assert views[online_id]["active_connections"] == 1

    assert views[offline_id]["state"] == "offline"
    assert views[offline_id]["total_disks"] == 1
    assert views[offline_id]["online_disks"] == 0
    assert views[offline_id]["active_connections"] == 0

    assert body["summary"] == {
        "total": 3, "online": 1, "offline": 1, "unknown": 0, "unconfigured": 1,
    }
    assert body["revision"]
    assert body["observed_at"]


def test_connection_status_unknown_when_agent_unreachable(
        client, auth_headers, nvmet_agent_client):
    _register_agent(client, auth_headers, AGENT_A)
    worker_id = _create_worker(client, auth_headers)
    _create_disk(client, auth_headers, worker_id, AGENT_A)

    nvmet_agent_client.fail_error = (0, "agent down")
    res = _status(client, auth_headers)
    assert res.status_code == 200, res.text
    view = _by_worker(res.json())[worker_id]
    assert view["state"] == "unknown"
    assert view["total_disks"] == 1
    assert view["online_disks"] == 0
    assert view["errors"] and view["errors"][0]["agent"] == AGENT_A
    assert "agent down" in view["errors"][0]["error"]
    assert res.json()["summary"]["unknown"] == 1


def test_connection_status_online_wins_over_partial_unreachable(
        client, auth_headers, nvmet_agent_client, monkeypatch):
    fake_a = nvmet_agent_client
    fake_b = type(fake_a)(AGENT_B)
    monkeypatch.setattr(
        agents, "client",
        lambda agent: fake_a if agent.id == AGENT_A else fake_b,
    )
    _register_agent(client, auth_headers, AGENT_A)
    _register_agent(client, auth_headers, AGENT_B)
    worker_id = _create_worker(client, auth_headers)
    _create_disk(client, auth_headers, worker_id, AGENT_A, "ubuntu")
    _create_disk(client, auth_headers, worker_id, AGENT_B, "debian")

    fake_b.fail_error = (0, "agent down")
    res = _status(client, auth_headers)
    assert res.status_code == 200, res.text
    view = _by_worker(res.json())[worker_id]
    assert view["state"] == "online"
    assert view["total_disks"] == 2
    assert view["online_disks"] == 1
    assert view["active_connections"] == 1
    assert any(err["agent"] == AGENT_B for err in view["errors"])


def test_connection_status_unconfigured_for_stgt_disk(
        client, auth_headers, mock_agent_client):
    res = client.post("/agents", json={
        "id": AGENT_A, "base_url": f"http://{AGENT_A}:8000",
        "role": {"disk": True, "cd": False}, "tags": ["storage", "stgt"],
    }, headers=auth_headers)
    assert res.status_code == 201, res.text
    worker_id = _create_worker(client, auth_headers)
    res = client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "empty", "os": "ubuntu", "size": "40G",
    }, headers=auth_headers)
    assert res.status_code == 201, res.text

    body = _status(client, auth_headers).json()
    view = _by_worker(body)[worker_id]
    assert view["state"] == "unconfigured"
    assert view["total_disks"] == 0
    assert body["summary"]["unconfigured"] == 1


def test_connection_status_empty_ledger(client, auth_headers):
    res = _status(client, auth_headers)
    assert res.status_code == 200, res.text
    assert res.json()["summary"] == {
        "total": 0, "online": 0, "offline": 0, "unknown": 0, "unconfigured": 0,
    }
    assert res.json()["workers"] == []


def test_connection_status_etag_not_modified(client, auth_headers, nvmet_agent_client):
    _register_agent(client, auth_headers, AGENT_A)
    worker_id = _create_worker(client, auth_headers)
    _create_disk(client, auth_headers, worker_id, AGENT_A)

    first = _status(client, auth_headers)
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert etag.startswith('"') and etag.endswith('"')
    assert first.headers["cache-control"] == "private, no-cache"

    second = _status(client, auth_headers, **{"If-None-Match": etag})
    assert second.status_code == 304
    assert second.content == b""
    assert second.headers["etag"] == etag

    weak = _status(client, auth_headers, **{"If-None-Match": f"W/{etag}"})
    assert weak.status_code == 304

    wildcard = _status(client, auth_headers, **{"If-None-Match": "*"})
    assert wildcard.status_code == 304

    for grant in nvmet_agent_client.snapshot.get("grants", []):
        grant["deleted"] = True
    changed = _status(client, auth_headers, **{"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != etag
    assert _by_worker(changed.json())[worker_id]["state"] == "offline"
