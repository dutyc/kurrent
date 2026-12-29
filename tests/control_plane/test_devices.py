"""设备池域（Bearer 鉴权）：CRUD / 导入 / 绑定 / 换绑 / 批量 / 撤销。"""

import json

import pytest
import yaml

from control_plane.app.core.config import settings
from control_plane.app.storage import devices as devices_repo
from db_helpers import operations_text

MAC_A = "00:11:22:33:44:55"
MAC_B = "00:11:22:33:44:66"
MAC_C = "00:11:22:33:44:77"
MAC_D = "00:11:22:33:44:88"


@pytest.fixture()
def worker(client, auth_headers):
    """空转 worker 台账（不绑定设备）；返回控制面分配的 worker_id。"""
    def _make(hostname="worker-01"):
        payload = {"hostname": hostname} if hostname else {}
        res = client.post("/workers", json=payload, headers=auth_headers)
        assert res.status_code == 201, res.text
        return res.json()["worker_id"]
    return _make


class TestDeviceCrud:
    """设备池 CRUD。"""

    def test_create_device(self, client, auth_headers):
        res = client.post("/devices", json={"mac": MAC_A, "manufacturer": "Dell", "serial": "SN-1"},
                          headers=auth_headers)
        assert res.status_code == 201
        body = res.json()
        assert body["state"] == "pooled"
        assert body["source"] == "manual"
        assert body["fingerprint"]["manufacturer"] == "Dell"

    def test_create_duplicate_409(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        res = client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        assert res.status_code == 409

    def test_create_invalid_mac_400(self, client, auth_headers):
        res = client.post("/devices", json={"mac": "zzz"}, headers=auth_headers)
        assert res.status_code == 400

    def test_list_and_filter(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        client.post("/devices", json={"mac": MAC_B}, headers=auth_headers)
        all_devs = client.get("/devices", headers=auth_headers).json()
        assert len(all_devs) == 2
        assert client.get("/devices", params={"state": "bound"}, headers=auth_headers).json() == []
        assert len(client.get("/devices", params={"state": "pooled"}, headers=auth_headers).json()) == 2
        assert client.get("/devices", params={"state": "bogus"}, headers=auth_headers).status_code == 400

    def test_get_device_404(self, client, auth_headers):
        assert client.get(f"/devices/{MAC_A}", headers=auth_headers).status_code == 404

    def test_requires_token(self, client, monkeypatch):
        """无凭据 401（关闭开发模式；认证器链行为见 test_auth.py）。"""
        monkeypatch.setenv("HEXCHORA_CP_INSECURE", "")
        assert client.get("/devices").status_code == 401
        assert client.post("/devices", json={"mac": MAC_A}).status_code == 401


class TestDeviceImport:
    """批量导入：逐项独立，重复跳过，非法计 failed。"""

    def test_import_devices(self, client, auth_headers):
        res = client.post("/devices/import", json={"entries": [
            {"mac": MAC_A, "manufacturer": "Dell"},
            {"mac": MAC_B},
            {"mac": "bad-mac"},
        ]}, headers=auth_headers)
        assert res.status_code == 200
        body = res.json()
        assert [e["mac"] for e in body["created"]] == [MAC_A, MAC_B]
        assert body["failed"] == [{"mac": "bad-mac", "reason": "invalid mac"}]
        assert len(client.get("/devices", headers=auth_headers).json()) == 2

    def test_import_duplicates_skipped(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        res = client.post("/devices/import", json={"entries": [
            {"mac": MAC_A},
            {"mac": MAC_B},
        ]}, headers=auth_headers)
        body = res.json()
        assert [e["mac"] for e in body["skipped"]] == [MAC_A]
        assert [e["mac"] for e in body["created"]] == [MAC_B]

    def test_import_empty_400(self, client, auth_headers):
        assert client.post("/devices/import", json={"entries": []}, headers=auth_headers).status_code == 400

    def test_import_revoked_failed(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        client.delete(f"/devices/{MAC_A}", headers=auth_headers)
        res = client.post("/devices/import", json={"entries": [{"mac": MAC_A}]}, headers=auth_headers)
        assert res.json()["failed"] == [{"mac": MAC_A, "reason": "device revoked"}]


class TestDeviceBinding:
    """绑定/解绑/换绑：设备↔worker 一对一授权。"""

    def test_bind_unbind(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        worker_id = worker("worker-01")
        res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": worker_id},
                          headers=auth_headers)
        assert res.status_code == 200
        dev = res.json()
        assert dev["state"] == "bound"
        assert dev["bound_worker_id"] == worker_id
        # dnsmasq 实际绑定
        from control_plane.app.core.config import settings
        hosts = settings.dnsmasq_hosts_file.read_text(encoding="utf-8")
        assert "worker-01" in hosts and MAC_A in hosts
        # worker 投影含绑定设备
        w = client.get(f"/workers/{worker_id}", headers=auth_headers).json()
        assert w["bound_device"] == MAC_A
        assert w["readiness"] == "partial"  # 绑定无盘

        # 解绑 → 回池 + dnsmasq 清理
        res = client.delete(f"/devices/{MAC_A}/bind", headers=auth_headers)
        assert res.status_code == 200
        assert res.json()["state"] == "pooled"
        hosts = settings.dnsmasq_hosts_file.read_text(encoding="utf-8")
        assert "worker-01" not in hosts

    def test_bind_not_found_404(self, client, auth_headers, worker):
        res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": "deadbeef0000"},
                          headers=auth_headers)
        assert res.status_code == 404

    def test_bind_conflict_409(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        claimed_manual_device(MAC_B)
        w1 = worker("worker-01")
        w2 = worker("worker-02")
        client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1}, headers=auth_headers)
        # 设备已绑定 → 409
        res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w2}, headers=auth_headers)
        assert res.status_code == 409
        # worker 已绑定 → 409
        res = client.post(f"/devices/{MAC_B}/bind", params={"worker_id": w1}, headers=auth_headers)
        assert res.status_code == 409

    def test_bind_force_rebind(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        claimed_manual_device(MAC_B)
        w1 = worker("worker-01")
        w2 = worker("worker-02")
        client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1}, headers=auth_headers)
        # force 原子换绑：MAC_A → w2；w1 释放
        res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w2, "force": "true"},
                          headers=auth_headers)
        assert res.status_code == 200
        assert res.json()["bound_worker_id"] == w2
        w1_rec = client.get(f"/workers/{w1}", headers=auth_headers).json()
        assert w1_rec["bound_device"] is None
        # w1 可再绑定 MAC_B
        res = client.post(f"/devices/{MAC_B}/bind", params={"worker_id": w1}, headers=auth_headers)
        assert res.status_code == 200

    def test_bind_force_rebind_fences_old_worker(self, client, auth_headers, worker, claimed_manual_device):
        """换绑围栏：旧 Worker 凭据被吊销（删密钥库条目），审计留 device.fence。"""
        from control_plane.app.fleet.credentials import _generate_dhhc1

        claimed_manual_device(MAC_A)
        w1 = worker("worker-01")
        w2 = worker("worker-02")
        client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1}, headers=auth_headers)
        res = client.put(f"/workers/{w1}/credential",
                         json={"secret": _generate_dhhc1()}, headers=auth_headers)
        assert res.status_code == 200, res.text
        assert client.get(f"/workers/{w1}/credential",
                          headers=auth_headers).json()["exists"] is True
        res = client.post(f"/devices/{MAC_A}/bind",
                          params={"worker_id": w2, "force": "true"},
                          headers=auth_headers)
        assert res.status_code == 200
        assert client.get(f"/workers/{w1}/credential",
                          headers=auth_headers).json()["exists"] is False
        from db_helpers import operations_text
        ops = [json.loads(line) for line in operations_text().splitlines()]
        assert any(e["op"] == "device.fence" and e["status"] == "ok"
                   and e.get("worker_id") == w1 for e in ops)

    def test_bind_force_rebind_without_credential_skips_fence(self, client, auth_headers, worker,
                                                             claimed_manual_device):
        """旧 Worker 无凭据条目：围栏记 skipped，不产生吊销。"""
        claimed_manual_device(MAC_A)
        w1 = worker("worker-01")
        w2 = worker("worker-02")
        client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1}, headers=auth_headers)
        res = client.post(f"/devices/{MAC_A}/bind",
                          params={"worker_id": w2, "force": "true"},
                          headers=auth_headers)
        assert res.status_code == 200
        from db_helpers import operations_text
        ops = [json.loads(line) for line in operations_text().splitlines()]
        assert any(e["op"] == "device.fence" and e["status"] == "skipped"
                   and e.get("worker_id") == w1 for e in ops)

    def test_bind_idempotent(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        w1 = worker("worker-01")
        client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1}, headers=auth_headers)
        res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1}, headers=auth_headers)
        assert res.status_code == 200  # 幂等：重复绑定同 worker 直接返回

    def test_bind_requires_tpm_identity(self, client, auth_headers, worker, tpm_identity):
        """身份前置：无 AK 设备不得绑定；窗口期认领后可绑。"""
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        w1 = worker("worker-01")
        res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1},
                          headers=auth_headers)
        assert res.status_code == 409
        detail = res.json()["detail"]
        assert detail["code"] == "device_no_tpm_identity"
        assert detail["params"] == {"mac": MAC_A}
        assert "TPM identity" in detail["error"]
        client.post("/settings/enrollment-window", json={"ttl_minutes": 30}, headers=auth_headers)
        assert client.get("/devices/report",
                          params={"mac": MAC_A, **tpm_identity["report_params"]}).status_code == 200
        res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1},
                          headers=auth_headers)
        assert res.status_code == 200
        assert res.json()["bound_worker_id"] == w1

    def test_bind_requires_pinned_tpm_fingerprint(self, client, auth_headers, worker, tpm_identity):
        from control_plane.app.storage import devices as device_rows

        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        dev = device_rows.get(MAC_A)
        dev["identity"] = {
            "kind": "tpm_ak",
            "ak_public": tpm_identity["ak_public"],
            "ak_name": tpm_identity["ak_name"],
            "ak_type": "ecc_p256",
        }
        device_rows.upsert(dev)
        w1 = worker("worker-01")
        res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1},
                          headers=auth_headers)
        assert res.status_code == 409
        detail = res.json()["detail"]
        assert detail["code"] == "device_no_tpm_fingerprint"
        assert detail["params"] == {"mac": MAC_A}
        assert "pinned TPM fingerprint" in detail["error"]
        preview = client.post("/devices/bind/batch/preview", json={
            "mode": "manifest",
            "pairs": [{"mac": MAC_A, "worker_id": w1}],
        }, headers=auth_headers).json()
        assert preview["matched"] == []
        assert any("pinned TPM fingerprint" in item["reason"] for item in preview["conflicts"])

    def test_unbind_not_bound_409(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        res = client.delete(f"/devices/{MAC_A}/bind", headers=auth_headers)
        assert res.status_code == 409


class TestDeviceMac:
    """网卡更换：台账换 MAC，身份/绑定/基线随记录迁移。"""

    def test_change_mac_preserves_identity(self, client, auth_headers, claimed_manual_device):
        claimed_manual_device(MAC_A)
        before = client.get(f"/devices/{MAC_A}", headers=auth_headers).json()
        res = client.put(f"/devices/{MAC_A}/mac", json={"mac": MAC_B}, headers=auth_headers)
        assert res.status_code == 200, res.text
        assert res.json()["mac"] == MAC_B
        assert res.json()["identity"] == before["identity"]
        assert client.get(f"/devices/{MAC_A}", headers=auth_headers).status_code == 404
        ops = [json.loads(line) for line in operations_text().splitlines()]
        assert any(e["op"] == "device.mac" and e.get("old_mac") == MAC_A
                   and e.get("mac") == MAC_B for e in ops)

    def test_change_mac_reprojects_bound_device(self, client, auth_headers, worker,
                                                claimed_manual_device):
        claimed_manual_device(MAC_A)
        worker_id = worker("worker-01")
        client.post(f"/devices/{MAC_A}/bind", params={"worker_id": worker_id},
                    headers=auth_headers)
        res = client.put(f"/devices/{MAC_A}/mac", json={"mac": MAC_B}, headers=auth_headers)
        assert res.status_code == 200, res.text
        assert res.json()["state"] == "bound"
        assert res.json()["bound_worker_id"] == worker_id
        assert client.get(f"/workers/{worker_id}",
                          headers=auth_headers).json()["bound_device"] == MAC_B
        hosts = settings.dnsmasq_hosts_file.read_text(encoding="utf-8")
        assert MAC_B in hosts and MAC_A not in hosts

    def test_change_mac_conflict_409(self, client, auth_headers, claimed_manual_device):
        claimed_manual_device(MAC_A)
        claimed_manual_device(MAC_B)
        res = client.put(f"/devices/{MAC_A}/mac", json={"mac": MAC_B}, headers=auth_headers)
        assert res.status_code == 409
        assert "already exists" in res.json()["detail"]

    def test_change_mac_revoked_409(self, client, auth_headers, claimed_manual_device):
        claimed_manual_device(MAC_A)
        assert client.delete(f"/devices/{MAC_A}", headers=auth_headers).status_code == 200
        res = client.put(f"/devices/{MAC_A}/mac", json={"mac": MAC_B}, headers=auth_headers)
        assert res.status_code == 409

    def test_change_mac_same_is_noop(self, client, auth_headers, claimed_manual_device):
        claimed_manual_device(MAC_A)
        res = client.put(f"/devices/{MAC_A}/mac", json={"mac": MAC_A}, headers=auth_headers)
        assert res.status_code == 200
        assert res.json()["mac"] == MAC_A


class TestBatchBinding:
    """批量绑定预览 + 执行（manifest / sequential）。"""

    def test_batch_preview_matched(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        claimed_manual_device(MAC_B)
        w1 = worker("worker-01")
        w2 = worker("worker-02")
        res = client.post("/devices/bind/batch/preview", json={
            "mode": "manifest",
            "pairs": [{"mac": MAC_A, "worker_id": w1},
                      {"mac": MAC_B, "worker_id": w2}],
        }, headers=auth_headers)
        assert res.status_code == 200
        body = res.json()
        assert len(body["matched"]) == 2
        assert body["summary"] == {"total": 2, "ok": 2, "conflict": 0, "not_found": 0}
        # 预览无写入副作用
        assert len(client.get("/devices", params={"state": "bound"}, headers=auth_headers).json()) == 0

    def test_batch_preview_conflicts_and_not_found(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        client.post("/devices", json={"mac": MAC_C}, headers=auth_headers)  # 无 AK：身份前置冲突
        w1 = worker("worker-01")
        res = client.post("/devices/bind/batch/preview", json={
            "mode": "manifest",
            "pairs": [
                {"mac": MAC_A, "worker_id": w1},
                {"mac": MAC_A, "worker_id": w1},  # 清单内重复
                {"mac": MAC_C, "worker_id": w1},  # 无 TPM 身份：绑定前置冲突
                {"mac": MAC_B, "worker_id": w1},  # 设备不在池
                {"mac": "bad", "worker_id": w1},  # 非法 mac
            ],
        }, headers=auth_headers)
        body = res.json()
        assert len(body["matched"]) == 1
        assert len(body["conflicts"]) == 2
        assert body["conflicts"][0]["reason"] == "duplicate in manifest"
        assert body["conflicts"][1]["reason"] == "device has no TPM identity; boot once to claim it before binding"
        assert len(body["not_found"]) == 2
        assert body["not_found"][0]["reason"] == "device not in pool"
        assert body["not_found"][1]["reason"] == "invalid mac"

    def test_batch_bind_execute_and_idempotent(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        claimed_manual_device(MAC_B)
        w1 = worker("worker-01")
        w2 = worker("worker-02")
        res = client.post("/devices/bind/batch", json={
            "mode": "sequential",
            "macs": [MAC_A, MAC_B],
            "worker_ids": [w1, w2],
        }, headers=auth_headers)
        assert res.status_code == 200
        body = res.json()
        assert len(body["succeeded"]) == 2
        assert len(client.get("/devices", params={"state": "bound"}, headers=auth_headers).json()) == 2
        # 重跑 → 幂等 skipped
        res = client.post("/devices/bind/batch", json={
            "mode": "sequential",
            "macs": [MAC_A, MAC_B],
            "worker_ids": [w1, w2],
        }, headers=auth_headers)
        body = res.json()
        assert len(body["succeeded"]) == 0
        assert all(i["reason"] == "already bound" for i in body["skipped"])

    def test_batch_bind_pool_missing_failed(self, client, auth_headers, worker):
        w1 = worker("worker-01")
        res = client.post("/devices/bind/batch", json={
            "mode": "manifest",
            "pairs": [{"mac": MAC_A, "worker_id": w1}],
        }, headers=auth_headers)
        body = res.json()
        assert len(body["failed"]) == 1
        assert "not found" in body["failed"][0]["reason"]


class TestDeviceRevoke:
    """吊销：pooled → revoked；已绑定需先解绑；已吊销 409。"""

    def test_revoke_pooled(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        res = client.delete(f"/devices/{MAC_A}", headers=auth_headers)
        assert res.status_code == 200
        assert res.json()["state"] == "revoked"
        assert client.get(f"/devices/{MAC_A}", headers=auth_headers).json()["state"] == "revoked"
        assert f"{MAC_A},ignore" in settings.dnsmasq_hosts_file.read_text(encoding="utf-8")

    def test_report_clears_stale_dhcp_block(self, client, auth_headers, register_claimed_device):
        settings.dnsmasq_hosts_file.write_text(f"{MAC_A},ignore\n", encoding="utf-8")
        register_claimed_device(MAC_A)
        assert f"{MAC_A},ignore" not in settings.dnsmasq_hosts_file.read_text(encoding="utf-8")

    def test_revoke_bound_409(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        w1 = worker("worker-01")
        client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1}, headers=auth_headers)
        res = client.delete(f"/devices/{MAC_A}", headers=auth_headers)
        assert res.status_code == 409
        assert "unbind first" in res.json()["detail"]

    def test_revoke_twice_409(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        client.delete(f"/devices/{MAC_A}", headers=auth_headers)
        res = client.delete(f"/devices/{MAC_A}", headers=auth_headers)
        assert res.status_code == 409

    def test_purge_revoked_only(self, client, auth_headers):
        """清除已吊销设备：dry_run 只预览；pooled 不受影响；重复清除幂等。"""
        for mac in (MAC_A, MAC_B):
            client.post("/devices", json={"mac": mac}, headers=auth_headers)
        client.delete(f"/devices/{MAC_A}", headers=auth_headers)

        preview = client.delete("/devices/revoked", params={"dry_run": True},
                                headers=auth_headers).json()
        assert preview == {"purged": [MAC_A], "count": 1, "dry_run": True}
        assert client.get(f"/devices/{MAC_A}", headers=auth_headers).status_code == 200

        res = client.delete("/devices/revoked", headers=auth_headers)
        assert res.json() == {"purged": [MAC_A], "count": 1, "dry_run": False}
        assert client.get(f"/devices/{MAC_A}", headers=auth_headers).status_code == 404
        assert client.get(f"/devices/{MAC_B}", headers=auth_headers).status_code == 200
        assert '"device.purge"' in operations_text()

        assert client.delete("/devices/revoked", headers=auth_headers).json()["count"] == 0

    def test_purge_can_be_scoped_to_given_macs(self, client, auth_headers):
        """`mac` 可重复给出以限定范围：未列出的 revoked 设备保留，未吊销的忽略。"""
        for item in (MAC_A, MAC_B, MAC_C):
            client.post("/devices", json={"mac": item}, headers=auth_headers)
        for item in (MAC_A, MAC_B):
            client.delete(f"/devices/{item}", headers=auth_headers)

        res = client.delete("/devices/revoked",
                            params=[("mac", MAC_A), ("mac", MAC_C)],
                            headers=auth_headers)
        assert res.json()["purged"] == [MAC_A]
        assert client.get(f"/devices/{MAC_B}", headers=auth_headers).json()["state"] == "revoked"
        assert client.get(f"/devices/{MAC_C}", headers=auth_headers).json()["state"] == "pooled"
        assert client.delete("/devices/revoked", params={"mac": "zzz"},
                             headers=auth_headers).status_code == 400

    def test_purge_leaves_bound_devices(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        client.post("/devices", json={"mac": MAC_B}, headers=auth_headers)
        w1 = worker("worker-01")
        client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1},
                    headers=auth_headers)
        client.delete(f"/devices/{MAC_B}", headers=auth_headers)

        assert client.delete("/devices/revoked", headers=auth_headers).json()["purged"] == [MAC_B]
        assert client.get(f"/devices/{MAC_A}", headers=auth_headers).json()["state"] == "bound"

    def test_revoked_cannot_bind(self, client, auth_headers, worker):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        client.delete(f"/devices/{MAC_A}", headers=auth_headers)
        w1 = worker("worker-01")
        res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1},
                          headers=auth_headers)
        assert res.status_code in (404, 409)


class TestDeviceBootFirmware:
    """设备首跳固件：台账字段 + DHCP 标签投影 + 切换端点。"""

    def test_create_defaults_to_snponly(self, client, auth_headers):
        res = client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        assert res.status_code == 201
        assert res.json()["boot_firmware"] == "snponly"

    def test_create_accepts_full_and_rejects_unknown(self, client, auth_headers):
        res = client.post("/devices", json={"mac": MAC_A, "boot_firmware": "full"}, headers=auth_headers)
        assert res.status_code == 201
        assert res.json()["boot_firmware"] == "full"
        bad = client.post("/devices", json={"mac": MAC_B, "boot_firmware": "bogus"}, headers=auth_headers)
        assert bad.status_code == 422

    def test_import_carries_boot_firmware(self, client, auth_headers):
        client.post("/devices/import", json={"entries": [
            {"mac": MAC_A, "boot_firmware": "full"},
            {"mac": MAC_B},
        ]}, headers=auth_headers)
        devs = {d["mac"]: d for d in client.get("/devices", headers=auth_headers).json()}
        assert devs[MAC_A]["boot_firmware"] == "full"
        assert devs[MAC_B]["boot_firmware"] == "snponly"

    def test_bind_projects_full_tag(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A, boot_firmware="full")
        w1 = worker("worker-01")
        res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1},
                          headers=auth_headers)
        assert res.status_code == 200
        hosts = settings.dnsmasq_hosts_file.read_text(encoding="utf-8")
        assert f"{MAC_A},set:full,worker-01" in hosts

    def test_switch_repaints_projection_both_ways(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        w1 = worker("worker-01")
        client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1}, headers=auth_headers)
        assert f"{MAC_A},worker-01" in settings.dnsmasq_hosts_file.read_text(encoding="utf-8")

        res = client.put(f"/devices/{MAC_A}/boot-firmware", json={"boot_firmware": "full"},
                         headers=auth_headers)
        assert res.status_code == 200
        assert res.json()["boot_firmware"] == "full"
        assert f"{MAC_A},set:full,worker-01" in settings.dnsmasq_hosts_file.read_text(encoding="utf-8")

        res = client.put(f"/devices/{MAC_A}/boot-firmware", json={"boot_firmware": "snponly"},
                         headers=auth_headers)
        assert res.status_code == 200
        assert res.json()["boot_firmware"] == "snponly"
        hosts = settings.dnsmasq_hosts_file.read_text(encoding="utf-8")
        assert f"{MAC_A},worker-01" in hosts
        assert "set:full" not in hosts

    def test_switch_pooled_updates_ledger_only(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        res = client.put(f"/devices/{MAC_A}/boot-firmware", json={"boot_firmware": "full"},
                         headers=auth_headers)
        assert res.status_code == 200
        assert res.json()["boot_firmware"] == "full"
        # 未绑定：不产生 DHCP 投影（文件可能尚未创建）
        hosts_path = settings.dnsmasq_hosts_file
        hosts = hosts_path.read_text(encoding="utf-8") if hosts_path.exists() else ""
        assert MAC_A not in hosts

    def test_switch_404_and_revoked_409(self, client, auth_headers):
        assert client.put(f"/devices/{MAC_A}/boot-firmware", json={"boot_firmware": "full"},
                          headers=auth_headers).status_code == 404
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        client.delete(f"/devices/{MAC_A}", headers=auth_headers)
        assert client.put(f"/devices/{MAC_A}/boot-firmware", json={"boot_firmware": "full"},
                          headers=auth_headers).status_code == 409

    def test_legacy_record_projects_default_firmware(self, client, auth_headers):
        """存量台账记录没有 boot_firmware 字段：列表与详情都按默认 snponly 投影。"""
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        stored = devices_repo.get(MAC_A)
        stored.pop("boot_firmware", None)
        devices_repo.upsert(stored)

        listed = {d["mac"]: d for d in client.get("/devices", headers=auth_headers).json()}
        assert listed[MAC_A]["boot_firmware"] == "snponly"
        detail = client.get(f"/devices/{MAC_A}", headers=auth_headers).json()
        assert detail["boot_firmware"] == "snponly"

    def test_rebind_failure_restores_firmware_tags(self, client, auth_headers, worker, monkeypatch, claimed_manual_device):
        """换绑失败回滚按各自设备的 boot_firmware 重投影标签，不得写回无标签绑定。"""
        from control_plane.app.fleet import routes_devices as devices_router

        claimed_manual_device(MAC_A, boot_firmware="full")
        claimed_manual_device(MAC_B, boot_firmware="full")
        w1 = worker("worker-01")
        w2 = worker("worker-02")
        client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1}, headers=auth_headers)
        client.post(f"/devices/{MAC_B}/bind", params={"worker_id": w2}, headers=auth_headers)

        real_add = devices_router.dnsmasq.add_binding

        def fail_new_binding(mac, hostname, tag=None):
            if mac == MAC_A and hostname == "worker-02":
                raise OSError("simulated dnsmasq failure")
            return real_add(mac, hostname, tag)

        monkeypatch.setattr(devices_router.dnsmasq, "add_binding", fail_new_binding)
        res = client.post(f"/devices/{MAC_A}/bind",
                          params={"worker_id": w2, "force": True}, headers=auth_headers)
        assert res.status_code == 500

        dev_a = client.get(f"/devices/{MAC_A}", headers=auth_headers).json()
        dev_b = client.get(f"/devices/{MAC_B}", headers=auth_headers).json()
        assert dev_a["state"] == "bound" and dev_a["bound_worker_id"] == w1
        assert dev_b["state"] == "bound" and dev_b["bound_worker_id"] == w2

        hosts = settings.dnsmasq_hosts_file.read_text(encoding="utf-8")
        assert f"{MAC_A},set:full,worker-01" in hosts
        assert f"{MAC_B},set:full,worker-02" in hosts


def test_projection_rebuilds_from_ledger(client, auth_headers, worker, claimed_manual_device):
    """dhcp-hosts.conf 丢失后由台账重建：绑定与 full 标签恢复，已吊销设备写 ignore。"""
    from control_plane.app.boot.dnsmasq import DnsmasqHosts
    from control_plane.app.storage import devices as device_rows, workers as worker_rows

    w1 = worker("worker-01")
    claimed_manual_device(MAC_A, boot_firmware="full")
    client.post("/devices", json={"mac": MAC_B}, headers=auth_headers)
    client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1}, headers=auth_headers)
    client.delete(f"/devices/{MAC_B}", headers=auth_headers)

    settings.dnsmasq_hosts_file.unlink()
    DnsmasqHosts(settings.dnsmasq_hosts_file).rebuild_from(device_rows.load(), worker_rows.load())

    hosts = settings.dnsmasq_hosts_file.read_text(encoding="utf-8")
    assert f"{MAC_A},set:full,worker-01" in hosts
    assert f"{MAC_B},ignore" in hosts


def test_bind_force_rebind_evicting_target_device_fences_target_worker(
        client, auth_headers, worker, claimed_manual_device):
    """force 换绑把目标 Worker 原设备挤出时必须围栏目标 Worker 凭据。"""
    from control_plane.app.fleet.credentials import _generate_dhhc1

    claimed_manual_device(MAC_A)
    claimed_manual_device(MAC_B)
    w1 = worker("worker-01")
    w2 = worker("worker-02")
    assert client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1},
                       headers=auth_headers).status_code == 200
    assert client.post(f"/devices/{MAC_B}/bind", params={"worker_id": w2},
                       headers=auth_headers).status_code == 200
    res = client.put(f"/workers/{w2}/credential", json={"secret": _generate_dhhc1()},
                     headers=auth_headers)
    assert res.status_code == 200, res.text
    # MAC_A → w2 强制换绑：MAC_B 回池（从 w2 挤出）
    res = client.post(f"/devices/{MAC_A}/bind",
                      params={"worker_id": w2, "force": "true"},
                      headers=auth_headers)
    assert res.status_code == 200, res.text
    assert res.json()["bound_worker_id"] == w2
    pooled = client.get(f"/devices/{MAC_B}", headers=auth_headers).json()
    assert pooled["state"] == "pooled"
    assert client.get(f"/workers/{w2}/credential",
                      headers=auth_headers).json()["exists"] is False
    from db_helpers import operations_text
    ops = [json.loads(line) for line in operations_text().splitlines()]
    assert any(e["op"] == "device.fence" and e["status"] == "ok"
               and e.get("worker_id") == w2
               and e.get("reason") == "target_device_evicted" for e in ops)


def test_bind_and_unbind_blank_hostname_worker_skips_dnsmasq_projection(
        client, auth_headers, worker, claimed_manual_device):
    claimed_manual_device(MAC_A)
    worker_id = worker("")
    res = client.post(f"/devices/{MAC_A}/bind", params={"worker_id": worker_id},
                      headers=auth_headers)
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "bound"
    assert res.json()["bound_worker_id"] == worker_id
    hosts = (settings.dnsmasq_hosts_file.read_text(encoding="utf-8")
             if settings.dnsmasq_hosts_file.exists() else "")
    assert MAC_A not in hosts

    res = client.delete(f"/devices/{MAC_A}/bind", headers=auth_headers)
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "pooled"


def test_rebind_to_blank_hostname_worker_clears_old_projection(
        client, auth_headers, worker, claimed_manual_device):
    claimed_manual_device(MAC_A)
    blank_worker = worker("")
    other_worker = worker("worker-02")
    assert client.post(f"/devices/{MAC_A}/bind", params={"worker_id": other_worker},
                       headers=auth_headers).status_code == 200
    assert f"{MAC_A},worker-02" in settings.dnsmasq_hosts_file.read_text(encoding="utf-8")

    res = client.post(f"/devices/{MAC_A}/bind",
                      params={"worker_id": blank_worker, "force": True},
                      headers=auth_headers)
    assert res.status_code == 200, res.text
    assert res.json()["bound_worker_id"] == blank_worker
    hosts = settings.dnsmasq_hosts_file.read_text(encoding="utf-8")
    assert MAC_A not in hosts


class TestBindContractCodes:
    def test_preview_codes_and_worker_not_found_bucket(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        claimed_manual_device(MAC_B)
        client.post("/devices", json={"mac": MAC_C}, headers=auth_headers)
        unregistered = "00:11:22:33:44:99"
        w1 = worker("worker-01")
        res = client.post("/devices/bind/batch/preview", json={
            "mode": "manifest",
            "pairs": [
                {"mac": MAC_A, "worker_id": w1},
                {"mac": MAC_A, "worker_id": w1},
                {"mac": MAC_C, "worker_id": w1},
                {"mac": unregistered, "worker_id": w1},
                {"mac": "bad", "worker_id": w1},
                {"mac": MAC_B, "worker_id": "deadbeef0000"},
            ],
        }, headers=auth_headers)
        assert res.status_code == 200
        body = res.json()
        conflicts = {item["code"]: item for item in body["conflicts"]}
        assert conflicts["duplicate_in_manifest"]["params"]["mac"] == MAC_A
        assert conflicts["device_no_tpm_identity"]["params"]["mac"] == MAC_C
        not_found = {item["code"]: item for item in body["not_found"]}
        assert not_found["device_not_registered"]["params"]["mac"] == unregistered
        assert not_found["invalid_mac"]["params"]["mac"] == "bad"
        assert not_found["worker_not_found"]["params"]["worker_id"] == "deadbeef0000"
        assert all("reason" in item for item in body["conflicts"] + body["not_found"])

    def test_bind_execute_skip_and_failure_codes(self, client, auth_headers, worker, claimed_manual_device):
        claimed_manual_device(MAC_A)
        w1 = worker("worker-01")
        client.post(f"/devices/{MAC_A}/bind", params={"worker_id": w1}, headers=auth_headers)
        again = client.post("/devices/bind/batch", json={
            "mode": "sequential", "macs": [MAC_A], "worker_ids": [w1],
        }, headers=auth_headers).json()
        assert again["skipped"][0]["code"] == "already_bound"
        failed = client.post("/devices/bind/batch", json={
            "mode": "sequential", "macs": [MAC_B], "worker_ids": ["deadbeef0000"],
        }, headers=auth_headers).json()
        assert failed["failed"][0]["code"] == "worker_not_found"
        assert failed["failed"][0]["params"]["worker_id"] == "deadbeef0000"
