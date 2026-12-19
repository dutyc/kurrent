"""结构化 Agent 错误契约：code/params envelope 与稳定分类。"""

from control_plane.app.fleet.client import AgentAPIError, AgentClient, agent_error_detail


def test_agent_error_detail_preserves_message_code_params_and_override():
    exc = AgentAPIError("a1b2c3d4e5f6", 504, "timed out", code="agent_timeout", params={"timeout": 5})
    assert agent_error_detail(exc) == {
        "agent": "a1b2c3d4e5f6", "error": "timed out", "code": "agent_timeout", "params": {"timeout": 5},
    }
    assert agent_error_detail(exc, agent="http://x:8000")["agent"] == "http://x:8000"
    plain = AgentAPIError("a1b2c3d4e5f6", 500, "boom")
    assert agent_error_detail(plain) == {"agent": "a1b2c3d4e5f6", "error": "boom", "code": "agent_error"}


def test_probe_forwards_agent_error_code_and_params(client, auth_headers, monkeypatch):
    def boom(self):
        raise AgentAPIError("_probe", 504, "health check timed out",
                            code="agent_timeout", params={"timeout": 5})
    monkeypatch.setattr(AgentClient, "healthz", boom)
    res = client.post("/agents/probe", json={"base_url": "http://x:8000"}, headers=auth_headers)
    assert res.status_code == 502
    assert res.json()["detail"] == {
        "agent": "http://x:8000",
        "error": "health check timed out",
        "code": "agent_timeout",
        "params": {"timeout": 5},
    }


def test_probe_capabilities_http_error_keeps_code(client, auth_headers, monkeypatch):
    monkeypatch.setattr(AgentClient, "healthz", lambda self: {"status": "ok"})

    def boom(self):
        raise AgentAPIError("_probe", 502, "agent HTTP 503", code="agent_http_error",
                            params={"status": 503})
    monkeypatch.setattr(AgentClient, "capabilities", boom)
    res = client.post("/agents/probe", json={"base_url": "http://x:8000"}, headers=auth_headers)
    assert res.status_code == 502
    detail = res.json()["detail"]
    assert detail["code"] == "agent_http_error"
    assert detail["params"] == {"status": 503}
