"""DHHC-1 定期轮换：到期判定、先推送后切台账、失败回滚与关闭开关。"""

import base64
import datetime as dt
import hashlib
import zlib

from control_plane.app.fleet.credentials import (
    _derive_tls_psk, reconcile_credentials_once, rotate_due_credentials,
)
from db_helpers import operations_text, credentials_doc, credentials_save

AGENT_BODY = {
    "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
    "role": {"disk": True, "cd": False}, "tags": ["storage", "nvmet"],
}
NVMET_CAPS = {
    "base_nqn": "nqn.2026-12.com.test", "cd": False, "backend": "nvmet",
    "port": {"port_id": "1", "trsvcid": "4421", "traddr": "0.0.0.0",
             "adrfam": "ipv4", "tsas": "tls1.3"},
}


def make_secret(key: bytes = b"0123456789abcdef0123456789abcdef") -> str:
    return "DHHC-1:01:" + base64.b64encode(key + zlib.crc32(key).to_bytes(4, "little")).decode()


def _create_worker(client, auth_headers) -> str:
    res = client.post("/workers", json={}, headers=auth_headers)
    assert res.status_code == 201, res.text
    return res.json()["worker_id"]


def _setup(client, auth_headers, mock_agent_client,
           secret: str | None = None, age_hours: float = 2400) -> tuple[str, str]:
    mock_agent_client.capabilities = lambda: dict(NVMET_CAPS)
    assert client.post("/agents", json=AGENT_BODY, headers=auth_headers).status_code == 201
    worker_id = _create_worker(client, auth_headers)
    assert client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers).status_code == 201
    secret = secret or make_secret()
    assert client.put(f"/workers/{worker_id}/credential", json={"secret": secret},
                      headers=auth_headers).status_code == 200
    _backdate(worker_id, age_hours)
    return worker_id, secret


def _backdate(worker_id: str, age_hours: float) -> None:
    data = credentials_doc()
    stamp = (dt.datetime.now().astimezone() - dt.timedelta(hours=age_hours)).isoformat()
    entry = data["credentials"][worker_id]
    entry["created_at"] = stamp
    entry["updated_at"] = stamp
    entry["rotated_at"] = stamp
    credentials_save(data)


def _entry(worker_id: str) -> dict:
    return credentials_doc()["credentials"][worker_id]


def _host(mock_agent_client, worker_id: str) -> dict:
    return next(h for h in mock_agent_client.nvme.snapshot["hosts"]
                if h["hostnqn"].endswith(f":host.{worker_id}"))


def test_rotation_replaces_due_secret(client, auth_headers, mock_agent_client):
    worker_id, old = _setup(client, auth_headers, mock_agent_client)
    summary = rotate_due_credentials()
    assert summary == {"rotated": 1, "failed": 0, "skipped": 0}
    entry = _entry(worker_id)
    assert entry["secret"] != old
    assert entry["secret_hash"] == "sha256:" + hashlib.sha256(entry["secret"].encode()).hexdigest()
    assert entry["rotated_at"] > entry["created_at"]
    host = _host(mock_agent_client, worker_id)
    assert host["secret"] == entry["secret"]
    assert host["tls_psk"] == _derive_tls_psk(entry["secret"])
    assert reconcile_credentials_once() == {"targets": 1, "pushed": 0, "skipped": 1, "failed": 0}


def test_rotation_skips_fresh_secret(client, auth_headers, mock_agent_client):
    _setup(client, auth_headers, mock_agent_client, age_hours=1)
    before = mock_agent_client.nvme.apply_count
    assert rotate_due_credentials() == {"rotated": 0, "failed": 0, "skipped": 0}
    assert mock_agent_client.nvme.apply_count == before


def test_rotation_push_failure_keeps_old_secret(client, auth_headers, mock_agent_client):
    worker_id, old = _setup(client, auth_headers, mock_agent_client)
    mock_agent_client.nvme.fail_error = (0, "agent down")
    summary = rotate_due_credentials()
    assert summary == {"rotated": 0, "failed": 1, "skipped": 0}
    assert _entry(worker_id)["secret"] == old
    assert '"credential.rotate"' in operations_text()


def test_rotation_partial_failure_rolls_back_delivered(client, auth_headers, mock_agent_client, monkeypatch):
    worker_id, old = _setup(client, auth_headers, mock_agent_client)
    agent_b = dict(AGENT_BODY, id="b2c3d4e5f601")
    assert client.post("/agents", json=agent_b, headers=auth_headers).status_code == 201
    targets = {"a1b2c3d4e5f6": ["nqn.2026-12.com.test:w1"],
               "b2c3d4e5f601": ["nqn.2026-12.com.test:w1-b"]}
    calls = []

    def fake_sync(worker_id, agent_id, secret, generation, **kw):
        calls.append((agent_id, secret))
        if agent_id == "b2c3d4e5f601":
            return {"status": "failed", "error": "agent down", "steps": []}
        return {"status": "ok", "error": "", "steps": []}

    import control_plane.app.fleet.credentials as mod
    from control_plane.app.fleet import storage_resources as storage_svc
    monkeypatch.setattr(mod, "_sync_targets",
                        lambda record_, registered=None, worker_id=None: targets)
    monkeypatch.setattr(storage_svc, "sync_worker_credential_agent", fake_sync)
    summary = rotate_due_credentials()
    assert summary == {"rotated": 0, "failed": 1, "skipped": 0}
    assert len(calls) == 3
    assert calls[0][1] != old and calls[1][1] == calls[0][1]
    assert calls[2][1] == old
    assert _entry(worker_id)["secret"] == old


def test_rotation_skips_without_nvmet_targets(client, auth_headers, mock_agent_client):
    assert client.post("/agents", json=AGENT_BODY, headers=auth_headers).status_code == 201
    worker_id = _create_worker(client, auth_headers)
    client.put(f"/workers/{worker_id}/credential", json={"secret": make_secret()},
               headers=auth_headers)
    _backdate(worker_id, 4800)
    assert rotate_due_credentials() == {"rotated": 0, "failed": 0, "skipped": 1}
    entry = _entry(worker_id)
    assert entry["rotated_at"] == entry["created_at"]


def test_rotation_disabled_when_period_zero(client, auth_headers, mock_agent_client, monkeypatch):
    _setup(client, auth_headers, mock_agent_client)
    monkeypatch.setenv("HEXCHORA_CP_CREDENTIAL_ROTATION_HOURS", "0")
    assert rotate_due_credentials() == {"rotated": 0, "failed": 0, "skipped": 0}


def test_rotation_period_in_hours(client, auth_headers, mock_agent_client, monkeypatch):
    monkeypatch.setenv("HEXCHORA_CP_CREDENTIAL_ROTATION_HOURS", "2")
    worker_id, _ = _setup(client, auth_headers, mock_agent_client, age_hours=1)
    assert rotate_due_credentials() == {"rotated": 0, "failed": 0, "skipped": 0}
    _backdate(worker_id, 3)
    assert rotate_due_credentials() == {"rotated": 1, "failed": 0, "skipped": 0}


def test_rotation_boundary_at_default_period(client, auth_headers, mock_agent_client):
    worker_id, _ = _setup(client, auth_headers, mock_agent_client, age_hours=23.5)
    assert rotate_due_credentials() == {"rotated": 0, "failed": 0, "skipped": 0}
    _backdate(worker_id, 24.5)
    assert rotate_due_credentials() == {"rotated": 1, "failed": 0, "skipped": 0}


def test_rotation_skips_non_nvmet_push_na(client, auth_headers, mock_agent_client):
    """目标 Agent 返回 PUSH_NA（无匹配 nvmet host）不能算已送达：跳过轮换、密钥不变。"""
    mock_agent_client.capabilities = lambda: {
        "base_nqn": "nqn.2026-12.com.test", "cd": False, "backend": "stgt",
    }
    assert client.post("/agents", json=AGENT_BODY, headers=auth_headers).status_code == 201
    worker_id = _create_worker(client, auth_headers)
    assert client.post(f"/workers/{worker_id}/luns/disk", json={
        "type": "master", "os": "ubuntu", "name": "ubuntu-24.04-master",
    }, headers=auth_headers).status_code == 201
    old = make_secret()
    assert client.put(f"/workers/{worker_id}/credential", json={"secret": old},
                      headers=auth_headers).status_code == 200
    _backdate(worker_id, 2400)
    assert rotate_due_credentials() == {"rotated": 0, "failed": 0, "skipped": 1}
    assert _entry(worker_id)["secret"] == old
