"""Agent 服务入口：按节点声明选择监听地址族，mTLS 上下文 + peer cert hook + CRL 刷新 + uvicorn。

证书引导/轮换仍在 app.main 导入时执行（ensure_pki）；本模块只负责把校验层
（CN/issuer/CRL）装到运行中的服务上。显式固定 http="h11"：peer cert hook 依赖
h11 的 RequestResponseCycle。

host 网络下直接监听宿主 4840：声明含 IPv6 可达地址（storagerIp/advertiseUrl/
controlPlane.url 为 IPv6 字面量）时绑定双栈 `::`（IPV6_V6ONLY=0），系统不支持
或绑定失败时直接报错退出；纯 IPv4 声明绑定 `0.0.0.0`。
"""

import ipaddress
import logging
import os
import socket
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn

from . import security
from .config import CONFIG, DEFAULT_PKI_DIR
from .main import app
from .pki_client import build_client

log = logging.getLogger("agent")

LISTEN_PORT = 4840
IPV4_BIND_HOST = "0.0.0.0"
IPV6_BIND_HOST = "::"


def _host_is_ipv6(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).version == 6
    except ValueError:
        return False


def _url_host_is_ipv6(url: str) -> bool:
    if not url:
        return False
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    return _host_is_ipv6(host)


def declaration_uses_ipv6(config) -> bool:
    """节点声明中任一可达地址使用 IPv6 字面量（IPv6-only 或 dual-stack）。"""
    agent = config.spec.agent
    return (
        _host_is_ipv6((agent.storager_ip or "").strip())
        or _url_host_is_ipv6((agent.advertise_url or "").strip())
        or _url_host_is_ipv6(config.spec.control_plane.url.strip())
    )


def ipv6_dual_stack_available() -> bool:
    """当前主机是否支持绑定双栈 IPv6 通配地址。"""
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            probe.bind((IPV6_BIND_HOST, 0))
    except OSError:
        return False
    return True


def resolve_bind_host(config, *, ipv6_available: bool | None = None) -> str:
    if ipv6_available is None:
        ipv6_available = ipv6_dual_stack_available()
    if not declaration_uses_ipv6(config):
        return IPV4_BIND_HOST
    if not ipv6_available:
        raise RuntimeError(
            "IPv6 dual-stack bind is unavailable on this host, but the node declaration uses IPv6")
    return IPV6_BIND_HOST


def bind_listen_socket(host: str, port: int = LISTEN_PORT) -> socket.socket:
    """创建监听 socket；IPv6 通配地址显式关闭 V6ONLY 以覆盖 dual-stack。"""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if family == socket.AF_INET6:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    sock.bind((host, port))
    sock.set_inheritable(True)
    return sock


def open_listen_socket(config, port: int = LISTEN_PORT, *,
                       ipv6_available: bool | None = None) -> tuple[str, socket.socket]:
    """按声明选择监听地址并打开 socket；IPv6 声明绑定失败直接报错，不回退 IPv4。"""
    host = resolve_bind_host(config, ipv6_available=ipv6_available)
    try:
        return host, bind_listen_socket(host, port)
    except OSError as exc:
        if host == IPV6_BIND_HOST:
            raise RuntimeError(
                f"IPv6 bind on {IPV6_BIND_HOST}:{port} failed; refusing IPv4 fallback: {exc}"
            ) from exc
        raise


def main() -> None:
    security.install_peer_cert_hook()
    if os.environ.get(security.INSECURE_ENV) == "1":
        log.warning("component security disabled: %s=1", security.INSECURE_ENV)
    pki_dir = Path(DEFAULT_PKI_DIR)
    context = security.build_server_context(pki_dir, "ca-control.crt")
    security.start_refresh_thread(build_client(), pki_dir, security.CRL_STORE,
                                  on_trust_change=security.exec_restart("app.serve"))
    host, sock = open_listen_socket(CONFIG)
    log.info("agent listening on %s port %d", host, LISTEN_PORT)
    config = uvicorn.Config(
        app, host=host, port=LISTEN_PORT, http="h11",
        log_level="info", proxy_headers=False,
        ssl_context_factory=lambda _config, _default: context,
    )
    server = uvicorn.Server(config)
    server.run(sockets=[sock])


if __name__ == "__main__":
    main()
