"""部署注册窗口（平台密钥注册与设备认领共用一个窗口）测试。"""

MAC = "52:54:00:50:00:21"


class TestEnrollmentWindow:
    """/settings/enrollment-window 与引导侧 /boot/phase、/devices/enroll-report。"""

    def test_window_closed_by_default(self, client, auth_headers):
        body = client.get("/settings/enrollment-window", headers=auth_headers).json()
        assert body["open"] is False
        assert body["opened_at"] is None
        assert body["closes_at"] is None
        assert body["remaining_seconds"] == 0
        assert body["platform_enrolled"] == []
        assert body["limits"]["ttl_minutes_min"] == 1
        assert body["limits"]["ttl_minutes_max"] == 60
        assert body["limits"]["max_devices"] == 1000

    def test_open_and_close_window(self, client, auth_headers):
        res = client.post("/settings/enrollment-window", json={"ttl_minutes": 30},
                          headers=auth_headers)
        assert res.status_code == 201
        body = res.json()
        assert body["open"] is True
        assert body["opened_at"]
        assert body["closes_at"]
        assert body["remaining_seconds"] > 0
        assert body["platform_enrolled"] == []
        assert client.post("/settings/enrollment-window", json={"ttl_minutes": 30},
                           headers=auth_headers).status_code == 409

        assert client.delete("/settings/enrollment-window", headers=auth_headers).status_code == 200
        assert client.get("/settings/enrollment-window",
                          headers=auth_headers).json()["open"] is False
        assert client.delete("/settings/enrollment-window", headers=auth_headers).status_code == 409

    def test_old_window_endpoints_removed(self, client, auth_headers):
        for path in ("/settings/registration-window", "/settings/platform-enrollment"):
            assert client.get(path, headers=auth_headers).status_code == 404
            assert client.post(path, json={"ttl_minutes": 30},
                               headers=auth_headers).status_code == 404
            assert client.delete(path, headers=auth_headers).status_code == 404

    def test_requires_token(self, client, monkeypatch):
        """无凭据 401（关闭开发模式）。"""
        monkeypatch.setenv("HEXCHORA_CP_INSECURE", "")
        assert client.get("/settings/enrollment-window").status_code == 401
        assert client.post("/settings/enrollment-window",
                           json={"ttl_minutes": 30}).status_code == 401
        assert client.delete("/settings/enrollment-window").status_code == 401

    def test_phase_script_follows_window(self, client, auth_headers):
        """窗口关闭返回空脚本；开启下发 sbenroll 与上报，不自行 reboot（由上报结果决定）。"""
        closed = client.get("/boot/phase")
        assert closed.status_code == 200
        assert closed.text.strip() == "#!ipxe"

        client.post("/settings/enrollment-window", json={"ttl_minutes": 30},
                    headers=auth_headers)
        body = client.get("/boot/phase").text
        assert "sbenroll" in body
        assert "devices/enroll-report?mac=${netX/mac}&result=${sbenroll-result}" in body
        assert "reboot" not in body

    def test_first_ok_report_reboots_and_registers_once(self, client, auth_headers):
        client.post("/settings/enrollment-window", json={"ttl_minutes": 30},
                    headers=auth_headers)
        first = client.get("/devices/enroll-report", params={"mac": MAC, "result": "ok"})
        assert first.status_code == 200
        assert first.text.strip().splitlines()[-1] == "reboot"

        # 重复上报：不再重启，继续引导（窗期内的已注册设备不应形成重启循环）
        second = client.get("/devices/enroll-report", params={"mac": MAC, "result": "ok"})
        assert second.text.strip() == "#!ipxe"

        body = client.get("/settings/enrollment-window", headers=auth_headers).json()
        assert [item["mac"] for item in body["platform_enrolled"]] == [MAC]
        assert body["platform_enrolled"][0]["at"]

        # 关闭窗口后清单保留
        client.delete("/settings/enrollment-window", headers=auth_headers)
        body = client.get("/settings/enrollment-window", headers=auth_headers).json()
        assert body["open"] is False
        assert [item["mac"] for item in body["platform_enrolled"]] == [MAC]

    def test_ok_report_outside_window_rejected(self, client, auth_headers):
        """窗口关闭时匿名 ok 上报不得写台账（防污染清单与抑制真机首次重启）。"""
        res = client.get("/devices/enroll-report", params={"mac": MAC, "result": "ok"})
        assert res.status_code == 200
        assert res.text.strip() == "#!ipxe"
        body = client.get("/settings/enrollment-window", headers=auth_headers).json()
        assert body["platform_enrolled"] == []
        ops = client.get("/operations", params={"op": "platform.enroll"},
                         headers=auth_headers).json()["entries"]
        assert any(entry["status"] == "rejected" and entry.get("reason") == "window_closed"
                   and entry.get("mac") == MAC for entry in ops)

    def test_window_expires(self, client, auth_headers):
        """部署注册窗口 TTL 到期自动关闭：phase/上报随之为空；可重新开启。"""
        import datetime as dt

        from control_plane.app.storage import settings as settings_repo
        from control_plane.app.trust.trust import ENROLLMENT_WINDOW_KEY

        client.post("/settings/enrollment-window", json={"ttl_minutes": 30},
                    headers=auth_headers)
        expired = (dt.datetime.now().astimezone() - dt.timedelta(minutes=31))
        settings_repo.set(ENROLLMENT_WINDOW_KEY,
                          {"opened_at": expired.isoformat(), "ttl_minutes": 30,
                           "max_devices": None})

        body = client.get("/settings/enrollment-window", headers=auth_headers).json()
        assert body["open"] is False
        assert body["remaining_seconds"] == 0
        assert client.get("/boot/phase").text.strip() == "#!ipxe"
        assert client.get("/devices/enroll-report",
                          params={"mac": MAC, "result": "ok"}).text.strip() == "#!ipxe"
        assert client.get("/settings/enrollment-window",
                          headers=auth_headers).json()["platform_enrolled"] == []
        # 到期后允许重新开启、也可清理旧记录
        assert client.post("/settings/enrollment-window", json={"ttl_minutes": 30},
                           headers=auth_headers).status_code == 201
        assert client.delete("/settings/enrollment-window",
                             headers=auth_headers).status_code == 200

    def test_failed_report_does_not_register(self, client, auth_headers):
        for result in ("foreign", "failed"):
            res = client.get("/devices/enroll-report", params={"mac": MAC, "result": result})
            assert res.status_code == 200
            assert res.text.strip() == "#!ipxe"

        body = client.get("/settings/enrollment-window", headers=auth_headers).json()
        assert body["platform_enrolled"] == []
        ops = client.get("/operations", params={"op": "platform.enroll"},
                         headers=auth_headers).json()["entries"]
        assert [entry["status"] for entry in ops] == ["failed", "failed"]
        assert [entry["result"] for entry in ops] == ["foreign", "failed"]

    def test_invalid_report_is_ignored(self, client, auth_headers):
        assert client.get("/devices/enroll-report",
                          params={"mac": "not-a-mac", "result": "ok"}).text.strip() == "#!ipxe"
        assert client.get("/devices/enroll-report",
                          params={"mac": MAC, "result": "bogus"}).text.strip() == "#!ipxe"
        ops = client.get("/operations", params={"op": "platform.enroll"},
                         headers=auth_headers).json()["entries"]
        assert ops == []
