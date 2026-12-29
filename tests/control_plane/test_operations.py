"""审计日志域（Bearer 鉴权）：游标分页 + 设备 MAC 过滤。"""

MAC_A = "00:11:22:33:44:55"
MAC_B = "00:11:22:33:44:66"


class TestOperations:
    """/operations：审计读取、分页、mac 过滤。"""

    def test_empty_log(self, client, auth_headers):
        res = client.get("/operations", headers=auth_headers)
        assert res.status_code == 200
        body = res.json()
        assert body["entries"] == []
        assert body["next_cursor"] == 0

    def test_requires_token(self, client, monkeypatch):
        """无凭据 401（关闭开发模式；认证器链行为见 test_auth.py）。"""
        monkeypatch.setenv("HEXCHORA_CP_INSECURE", "")
        assert client.get("/operations").status_code == 401

    def test_records_operations(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        body = client.get("/operations", headers=auth_headers).json()
        assert len(body["entries"]) == 1
        entry = body["entries"][0]
        assert entry["op"] == "device.register"
        assert entry["status"] == "ok"
        assert entry["mac"] == MAC_A
        assert entry["id"] >= 1
        assert "ts" in entry

    def test_operation_client_uses_nginx_real_ip(self, client, auth_headers):
        """控制面在 UDS 后拿不到 TCP 对端，操作审计的来源取 nginx 覆盖写入的 X-Real-IP。"""
        client.post("/devices", json={"mac": MAC_A},
                    headers={**auth_headers, "X-Real-IP": "203.0.113.9"})
        entry = client.get("/operations", headers=auth_headers).json()["entries"][0]
        assert entry["client"] == "203.0.113.9"

    def test_pagination_since_limit(self, client, auth_headers):
        for mac in (MAC_A, MAC_B):
            client.post("/devices", json={"mac": mac}, headers=auth_headers)
        client.post("/devices", json={"mac": "00:11:22:33:44:99"}, headers=auth_headers)
        # limit=2 游标分页（id 为进程内自增，不断言绝对值）
        page1 = client.get("/operations", params={"limit": 2}, headers=auth_headers).json()
        assert len(page1["entries"]) == 2
        assert page1["next_cursor"] == page1["entries"][-1]["id"]
        page2 = client.get("/operations", params={"since": page1["next_cursor"]}, headers=auth_headers).json()
        assert len(page2["entries"]) == 1
        assert page2["next_cursor"] == page2["entries"][-1]["id"]

    def test_latest_page_desc(self, client, auth_headers):
        """order=desc 取最新 limit 条并按新到旧返回（概览页用）。"""
        for mac in (MAC_A, MAC_B, "00:11:22:33:44:99"):
            client.post("/devices", json={"mac": mac}, headers=auth_headers)
        body = client.get(
            "/operations", params={"limit": 2, "order": "desc"}, headers=auth_headers
        ).json()
        assert [e["mac"] for e in body["entries"]] == ["00:11:22:33:44:99", MAC_B]
        assert body["entries"][0]["id"] > body["entries"][1]["id"]
        assert body["next_cursor"] == body["entries"][0]["id"]

    def test_latest_page_desc_before_pagination(self, client, auth_headers):
        for mac in (MAC_A, MAC_B, "00:11:22:33:44:99"):
            client.post("/devices", json={"mac": mac}, headers=auth_headers)
        page1 = client.get(
            "/operations", params={"limit": 2, "order": "desc"}, headers=auth_headers
        ).json()
        assert [e["mac"] for e in page1["entries"]] == ["00:11:22:33:44:99", MAC_B]
        page2 = client.get(
            "/operations",
            params={"limit": 2, "order": "desc", "before": page1["entries"][-1]["id"]},
            headers=auth_headers,
        ).json()
        assert [e["mac"] for e in page2["entries"]] == [MAC_A]
        assert page2["entries"][0]["id"] < page1["entries"][-1]["id"]

    def test_negative_limit_rejected(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        for params in ({"limit": -1}, {"limit": -1, "order": "desc"}):
            assert client.get("/operations", params=params, headers=auth_headers).status_code == 422
        # limit=0 合法：空页（desc 也不得因 deque(maxlen=0) 报错）
        body = client.get("/operations", params={"limit": 0, "order": "desc"},
                          headers=auth_headers).json()
        assert body["entries"] == []
        assert body["next_cursor"] == 0

    def test_latest_page_desc_with_mac_filter(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        client.post("/devices", json={"mac": MAC_B}, headers=auth_headers)
        body = client.get(
            "/operations",
            params={"mac": MAC_A, "limit": 1, "order": "desc"},
            headers=auth_headers,
        ).json()
        assert [e["mac"] for e in body["entries"]] == [MAC_A]
        assert body["next_cursor"] == body["entries"][0]["id"]

    def test_filter_by_mac(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        client.post("/devices", json={"mac": MAC_B}, headers=auth_headers)
        res = client.get("/operations", params={"mac": MAC_A}, headers=auth_headers)
        assert res.status_code == 200
        body = res.json()
        assert len(body["entries"]) == 1
        assert body["entries"][0]["mac"] == MAC_A
        assert body["next_cursor"] == body["entries"][-1]["id"]

    def test_filter_by_op_before_limit(self, client, auth_headers):
        """op 过滤同样先过滤再计 limit：limit=1 仍能取到唯一匹配项。"""
        for mac in (MAC_A, MAC_B, "00:11:22:33:44:99"):
            client.post("/devices", json={"mac": mac}, headers=auth_headers)
        client.put(f"/devices/{MAC_A}/boot-firmware", json={"boot_firmware": "full"},
                   headers=auth_headers)

        body = client.get("/operations", params={"op": "device.boot_firmware", "limit": 1},
                          headers=auth_headers).json()
        assert [entry["op"] for entry in body["entries"]] == ["device.boot_firmware"]
        assert body["next_cursor"] == body["entries"][0]["id"]

        register = client.get("/operations", params={"op": "device.register", "limit": 2},
                              headers=auth_headers).json()
        assert len(register["entries"]) == 2
        assert all(entry["op"] == "device.register" for entry in register["entries"])

    def test_q_filters_across_fields_before_limit(self, client, auth_headers):
        from control_plane.app.storage import operations

        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        client.post("/devices", json={"mac": MAC_B}, headers=auth_headers)
        operations.record("custom.note", "ok", note="Needle-Token")

        body = client.get("/operations", params={"q": "needle-token", "limit": 1},
                          headers=auth_headers).json()
        assert [entry["op"] for entry in body["entries"]] == ["custom.note"]

        body = client.get("/operations", params={
            "q": MAC_A, "limit": 1, "order": "desc",
        }, headers=auth_headers).json()
        assert [entry["mac"] for entry in body["entries"]] == [MAC_A]

    def test_filter_by_mac_empty(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        body = client.get("/operations", params={"mac": "00:99:88:77:66:55"}, headers=auth_headers).json()
        assert body["entries"] == []
        assert body["next_cursor"] == 0

    def test_mac_normalized(self, client, auth_headers):
        client.post("/devices", json={"mac": MAC_A}, headers=auth_headers)
        # 大小写规范化后匹配（契约：canonical_mac 仅接受冒号分隔格式）
        body = client.get("/operations", params={"mac": MAC_A.upper()}, headers=auth_headers).json()
        assert len(body["entries"]) == 1


class TestOperationCategories:
    def test_category_filter_priority_sources_and_pagination(self, client, auth_headers):
        from control_plane.app.storage import operations
        operations.record("cat.other", "ok", note="a")
        operations.record("cat.agent_col", "ok", agent_id="a1b2c3d4e5f6")
        operations.record("cat.agent_payload", "ok", agent="a2b3c4d5e6f7")
        operations.record("cat.worker_priority", "ok", worker_id="0123456789ab", agent="a2b3c4d5e6f7")
        operations.record("cat.other2", "ok", note="b")

        def entries(params):
            res = client.get("/operations", params=params, headers=auth_headers)
            assert res.status_code == 200, res.text
            return [e["op"] for e in res.json()["entries"]]

        assert entries({"category": "worker"}) == ["cat.worker_priority"]
        assert entries({"category": "agent"}) == ["cat.agent_col", "cat.agent_payload"]
        assert entries({"category": "other"}) == ["cat.other", "cat.other2"]
        # filter happens before limit and cursor pagination
        assert entries({"category": "other", "limit": 1}) == ["cat.other"]
        page = client.get("/operations", params={"category": "other", "limit": 1},
                          headers=auth_headers).json()
        assert [e["op"] for e in page["entries"]] == ["cat.other"]
        assert page["next_cursor"] == page["entries"][-1]["id"]
        next_page = client.get("/operations", params={
            "category": "other", "limit": 1, "since": page["next_cursor"],
        }, headers=auth_headers).json()
        assert [e["op"] for e in next_page["entries"]] == ["cat.other2"]
        # desc page also respects category and before cursor
        desc = client.get("/operations", params={"category": "agent", "limit": 1, "order": "desc"},
                          headers=auth_headers).json()
        assert [e["op"] for e in desc["entries"]] == ["cat.agent_payload"]
        assert desc["next_cursor"] == desc["entries"][0]["id"]
        desc_older = client.get("/operations", params={
            "category": "agent", "limit": 1, "order": "desc",
            "before": desc["next_cursor"],
        }, headers=auth_headers).json()
        assert [e["op"] for e in desc_older["entries"]] == ["cat.agent_col"]

    def test_invalid_category_rejected(self, client, auth_headers):
        assert client.get("/operations", params={"category": "invalid"},
                          headers=auth_headers).status_code == 422
