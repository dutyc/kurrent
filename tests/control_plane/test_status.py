"""控制面状态快照端点：聚合字段复用、ETag/304 条件请求、分量错误映射与只读性。"""

import pytest

from control_plane.app.admin import routes_status as status_routes
from control_plane.app.core import config
from control_plane.app.storage import operations
from control_plane.app.storage import users as users_store

MAC_A = "00:11:22:33:44:55"


@pytest.fixture()
def boot_tree(tmp_path, monkeypatch):
    conf = tmp_path / "dnsmasq.conf"
    conf.write_text("dhcp-boot=tag:efi64,snponly.efi\n", encoding="utf-8")
    tftp = tmp_path / "tftp"
    tftp.mkdir()
    monkeypatch.setattr(config, "DEFAULT_DNSMASQ_CONF", str(conf))
    monkeypatch.setattr(config, "DEFAULT_TFTP_DIR", str(tftp))
    return conf, tftp


def _register_agent(client, auth_headers):
    res = client.post("/agents", json={
        "id": "a1b2c3d4e5f6", "base_url": "http://a1b2c3d4e5f6:8000",
        "role": {"disk": True, "cd": False}, "tags": ["storage"],
    }, headers=auth_headers)
    assert res.status_code == 201, res.text


class TestStatusSnapshot:
    def test_requires_authentication(self, client, monkeypatch):
        monkeypatch.setenv("HEXCHORA_CP_INSECURE", "")
        assert client.get("/status").status_code == 401

    def test_viewer_can_read_status(self, client, monkeypatch):
        monkeypatch.setenv("HEXCHORA_CP_INSECURE", "")
        users_store.upsert("alice", ["viewer"])
        res = client.get("/status", headers={
            "X-Client-Cert-DN": "/CN=alice/O=viewer",
            "X-Client-Class": "human",
        })
        assert res.status_code == 200

    def test_aggregates_existing_domain_views(self, client, auth_headers,
                                              boot_tree, mock_agent_client, create_worker):
        worker = create_worker()
        assert client.post("/devices", json={"mac": MAC_A},
                           headers=auth_headers).status_code == 201
        _register_agent(client, auth_headers)
        assert client.post("/settings/enrollment-window",
                           json={"ttl_minutes": 30},
                           headers=auth_headers).status_code == 201
        for index in range(12):
            operations.record("test.op", "ok", index=index)

        res = client.get("/status", headers=auth_headers)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["observed_at"]
        assert body["revision"]
        assert res.headers["etag"] == f'"{body["revision"]}"'
        assert res.headers["cache-control"] == "private, no-cache"

        assert [w["worker_id"] for w in body["workers"]] == [worker["worker_id"]]
        assert body["workers"][0]["hostname"] == ""
        assert [d["mac"] for d in body["devices"]] == [MAC_A]
        assert body["agents"][0]["id"] == "a1b2c3d4e5f6"
        assert body["agents"][0]["health"] == "ok"
        assert body["boot_assets"]["firmware"][0]["file"] == "snponly.efi"
        assert body["enrollment_window"]["open"] is True
        assert body["enrollment_window"]["remaining_seconds"] > 0
        assert len(body["recent_operations"]) == 10
        assert body["recent_operations"][0]["index"] == 11
        assert body["errors"] == {}

    def test_etag_stable_and_conditional_304(self, client, auth_headers, boot_tree,
                                            create_worker):
        first_worker = create_worker()
        first = client.get("/status", headers=auth_headers)
        assert first.status_code == 200
        etag = first.headers["etag"]

        not_modified = client.get("/status", headers={
            **auth_headers, "If-None-Match": etag,
        })
        assert not_modified.status_code == 304
        assert not_modified.content == b""
        assert not_modified.headers["etag"] == etag

        weak = client.get("/status", headers={
            **auth_headers, "If-None-Match": f"W/{etag}, \"other\"",
        })
        assert weak.status_code == 304

        wildcard = client.get("/status", headers={**auth_headers, "If-None-Match": "*"})
        assert wildcard.status_code == 304

        second_worker = create_worker()
        changed = client.get("/status", headers={
            **auth_headers, "If-None-Match": etag,
        })
        assert changed.status_code == 200
        assert changed.headers["etag"] != etag
        assert [w["worker_id"] for w in changed.json()["workers"]] == sorted(
            [first_worker["worker_id"], second_worker["worker_id"]])

    def test_etag_ignores_window_countdown_but_body_keeps_it(
            self, client, auth_headers, boot_tree, monkeypatch):
        assert client.post("/settings/enrollment-window",
                           json={"ttl_minutes": 30}, headers=auth_headers).status_code == 201
        first = client.get("/status", headers=auth_headers)
        assert first.status_code == 200
        window = first.json()["enrollment_window"]
        assert window["remaining_seconds"] > 0
        etag = first.headers["etag"]
        shifted = {**window, "remaining_seconds": window["remaining_seconds"] - 1}
        monkeypatch.setattr(status_routes.routes_settings, "get_enrollment_window",
                            lambda: shifted)

        not_modified = client.get("/status", headers={
            **auth_headers, "If-None-Match": etag,
        })
        assert not_modified.status_code == 304
        assert not_modified.headers["etag"] == etag

        fresh = client.get("/status", headers=auth_headers)
        assert fresh.status_code == 200
        assert fresh.headers["etag"] == etag
        assert fresh.json()["enrollment_window"]["remaining_seconds"] == (
            window["remaining_seconds"] - 1)

    def test_component_error_is_mapped_without_fabricating_data(
            self, client, auth_headers, boot_tree, monkeypatch):
        def boom():
            raise RuntimeError("worker ledger unavailable")

        monkeypatch.setattr(status_routes.routes_workers, "list_workers", boom)
        res = client.get("/status", headers=auth_headers)
        assert res.status_code == 200
        body = res.json()
        assert body["workers"] is None
        assert body["errors"] == {"workers": "worker ledger unavailable"}
        assert body["devices"] == []
        assert body["boot_assets"]["firmware"][0]["file"] == "snponly.efi"
        assert body["recent_operations"] is not None

    def test_boot_asset_failure_is_mapped(self, client, auth_headers, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "DEFAULT_DNSMASQ_CONF", str(tmp_path / "missing.conf"))
        monkeypatch.setattr(config, "DEFAULT_TFTP_DIR", str(tmp_path))
        res = client.get("/status", headers=auth_headers)
        assert res.status_code == 200
        body = res.json()
        assert body["boot_assets"] is None
        assert "boot asset source missing" in body["errors"]["boot_assets"]

    def test_read_only_no_operation_side_effects(self, client, auth_headers, boot_tree):
        before = len(operations.read(limit=10000)["entries"])
        assert client.get("/status", headers=auth_headers).status_code == 200
        assert client.get("/status", headers=auth_headers).status_code == 200
        assert len(operations.read(limit=10000)["entries"]) == before
