"""Agent 监听地址族选择：按节点声明可达地址与系统 IPv6 能力推导绑定地址。"""

from types import SimpleNamespace

import pytest

from app import serve


def _cfg(*, storager_ip="192.168.1.10", advertise_url="",
         control_plane="https://192.168.1.2"):
    return SimpleNamespace(spec=SimpleNamespace(
        agent=SimpleNamespace(storager_ip=storager_ip, advertise_url=advertise_url),
        control_plane=SimpleNamespace(url=control_plane),
    ))


def test_agent_listens_on_host_port_4840():
    assert serve.LISTEN_PORT == 4840


@pytest.mark.parametrize("cfg", [
    _cfg(),
    _cfg(advertise_url="https://192.168.1.10:4840"),
    _cfg(storager_ip=""),
])
def test_ipv4_only_declaration_binds_ipv4_wildcard(cfg):
    assert serve.declaration_uses_ipv6(cfg) is False
    assert serve.resolve_bind_host(cfg, ipv6_available=True) == "0.0.0.0"
    assert serve.resolve_bind_host(cfg, ipv6_available=False) == "0.0.0.0"


@pytest.mark.parametrize("cfg", [
    _cfg(storager_ip="fd00:80::10"),
    _cfg(advertise_url="https://[fd00:80::10]:4840"),
    _cfg(control_plane="https://[fd00:80::2]"),
    # dual-stack：IPv4 advertise 与 IPv6 controlPlane 混用仍需要 IPv6 监听
    _cfg(storager_ip="192.168.1.10", advertise_url="https://192.168.1.10:4840",
         control_plane="https://[fd00:80::2]:443"),
])
def test_ipv6_or_dual_stack_declaration_binds_dual_stack_wildcard(cfg):
    assert serve.declaration_uses_ipv6(cfg) is True
    assert serve.resolve_bind_host(cfg, ipv6_available=True) == "::"
    with pytest.raises(RuntimeError, match="IPv6 dual-stack bind is unavailable"):
        serve.resolve_bind_host(cfg, ipv6_available=False)


def test_ipv6_listen_socket_enables_dual_stack(monkeypatch):
    calls = {"setsockopt": []}

    class FakeSocket:
        def setsockopt(self, level, option, value):
            calls["setsockopt"].append((level, option, value))

        def bind(self, addr):
            calls["bind"] = addr

        def set_inheritable(self, value):
            calls["inheritable"] = value

    def fake_socket(family, kind, proto):
        calls["family"] = family
        calls["kind"] = kind
        calls["proto"] = proto
        return FakeSocket()

    monkeypatch.setattr(serve.socket, "socket", fake_socket)
    sock = serve.bind_listen_socket("::", 4840)
    assert isinstance(sock, FakeSocket)
    assert calls["family"] == serve.socket.AF_INET6
    assert calls["kind"] == serve.socket.SOCK_STREAM
    assert calls["proto"] == serve.socket.IPPROTO_TCP
    assert (serve.socket.IPPROTO_IPV6, serve.socket.IPV6_V6ONLY, 0) in calls["setsockopt"]
    assert calls["bind"] == ("::", 4840)
    assert calls["inheritable"] is True


def test_ipv4_listen_socket_binds_ipv4(monkeypatch):
    calls = {"setsockopt": []}

    class FakeSocket:
        def setsockopt(self, level, option, value):
            calls["setsockopt"].append((level, option, value))

        def bind(self, addr):
            calls["bind"] = addr

        def set_inheritable(self, value):
            calls["inheritable"] = value

    def fake_socket(family, kind, proto):
        calls["family"] = family
        return FakeSocket()

    monkeypatch.setattr(serve.socket, "socket", fake_socket)
    serve.bind_listen_socket("0.0.0.0", 4840)
    assert calls["family"] == serve.socket.AF_INET
    assert calls["bind"] == ("0.0.0.0", 4840)


def test_open_listen_socket_refuses_ipv4_fallback_when_ipv6_bind_fails(monkeypatch):
    cfg = _cfg(storager_ip="fd00:80::10")
    attempts = []

    def fake_bind(host, port=serve.LISTEN_PORT):
        attempts.append((host, port))
        if host == "::":
            raise OSError("ipv6 bind failed")
        return "ipv4-socket"

    monkeypatch.setattr(serve, "bind_listen_socket", fake_bind)
    with pytest.raises(RuntimeError, match="refusing IPv4 fallback"):
        serve.open_listen_socket(cfg, 4840, ipv6_available=True)
    assert attempts == [("::", 4840)]


def test_open_listen_socket_binds_ipv4_for_ipv4_declaration(monkeypatch):
    cfg = _cfg()
    attempts = []

    def fake_bind(host, port=serve.LISTEN_PORT):
        attempts.append((host, port))
        return "ipv4-socket"

    monkeypatch.setattr(serve, "bind_listen_socket", fake_bind)
    for ipv6_available in (True, False):
        assert serve.open_listen_socket(
            cfg, 4840, ipv6_available=ipv6_available) == ("0.0.0.0", "ipv4-socket")
    assert attempts == [("0.0.0.0", 4840), ("0.0.0.0", 4840)]


def test_real_ipv4_socket_binding():
    import socket

    sock = serve.bind_listen_socket("0.0.0.0", 0)
    try:
        sock.listen(1)
        assert sock.family == socket.AF_INET
        host, port = sock.getsockname()
        assert host == "0.0.0.0"
        assert port > 0
    finally:
        sock.close()


def test_real_ipv6_dual_stack_socket_binding():
    import socket

    if not serve.ipv6_dual_stack_available():
        pytest.skip("dual-stack IPv6 is unavailable on this test host")
    sock = serve.bind_listen_socket("::", 0)
    client = None
    conn = None
    try:
        sock.listen(1)
        assert sock.family == socket.AF_INET6
        assert sock.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 0
        port = sock.getsockname()[1]
        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client.settimeout(2)
        client.connect(("127.0.0.1", port))
        conn, _ = sock.accept()
    finally:
        if conn is not None:
            conn.close()
        if client is not None:
            client.close()
        sock.close()
