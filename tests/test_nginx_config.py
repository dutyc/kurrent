"""部署形态回归：管理面只经 unix socket，身份头默认拒绝，PEP 不持有 CA 私钥。

这些属性在 TestClient 里看不到，只能对 nginx/compose/Dockerfile 做静态断言，
再由 tests/deploy/probe_edge.sh 在真实容器上复核。
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONF = ROOT / "webui" / "deploy" / "nginx" / "nginx.conf"
SNIPPETS = ROOT / "webui" / "deploy" / "nginx" / "snippets"
COMPOSE = ROOT / "docker-compose.yml"
STORAGE_COMPOSE = ROOT / "storager" / "nvmeof" / "docker-compose.yml"
DOCKERFILE = ROOT / "control_plane" / "Dockerfile"
NGINX_DOCKERFILE = ROOT / "webui" / "deploy" / "Dockerfile"
LISTEN_HTTP = "/etc/nginx/pki/listen-http.conf"
LISTEN_HTTPS = "/etc/nginx/pki/listen-https.conf"
LISTEN_BOOT = "/etc/nginx/pki/listen-boot.conf"


def _location_blocks(text: str) -> dict[str, str]:
    """提取 location 块（本配置没有嵌套 location，按花括号配对截取）。

    同名 location 可能在 443 与管理/引导块各出现一次；保留首次出现（443 在前）。
    """
    blocks: dict[str, str] = {}
    for match in re.finditer(r"location\s+(?:=|~\s*|\^~)?\s*([^\s{]+)\s*\{", text):
        depth, index = 1, match.end()
        while depth and index < len(text):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
            index += 1
        blocks.setdefault(match.group(1), text[match.end():index - 1])
    return blocks


def _server_blocks(text: str) -> list[str]:
    """按花括号配对截取每个 server 块（避免把同名 location 混在一起）。"""
    blocks: list[str] = []
    for match in re.finditer(r"\bserver\s*\{", text):
        depth, index = 1, match.end()
        while depth and index < len(text):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
            index += 1
        blocks.append(text[match.end():index - 1])
    return blocks


def _server_block_with_include(text: str, include: str) -> str:
    for block in _server_blocks(text):
        if re.search(rf"^\s*include\s+{re.escape(include)};", block, re.M):
            return block
    raise AssertionError(f"server block including {include} not found")


def _service_block(compose: str, name: str) -> str:
    services = compose[compose.index("services:") + len("services:"):]
    volumes = re.search(r"^volumes:\s*$", services, re.M)
    if volumes:
        services = services[:volumes.start()]
    match = re.search(rf"^  {re.escape(name)}:\s*$", services, re.M)
    assert match, f"service {name} not found"
    rest = services[match.end():]
    nxt = re.search(r"^  [A-Za-z0-9_.-]+:\s*$", rest, re.M)
    return services[match.start():match.end() + (nxt.start() if nxt else len(rest))]


def test_management_plane_is_unix_socket_only():
    text = CONF.read_text(encoding="utf-8")
    assert "server unix:/run/hexchora/cp.sock;" in text
    assert "hexchora-control-plane:8080" not in text

    compose = COMPOSE.read_text(encoding="utf-8")
    control = _service_block(compose, "hexchora-control-plane")
    assert "network_mode: host" in control
    assert "ports:" not in control
    assert "extra_hosts" not in control
    assert "127.0.0.1:4839" not in compose
    assert compose.count("hexchora-run:/run/hexchora") == 2
    assert "HEXCHORA_HTTPS_PORT=${HEXCHORA_HTTPS_PORT:-443}" in control
    assert "HEXCHORA_BOOT_HTTPS_PORT=${HEXCHORA_BOOT_HTTPS_PORT:-4443}" in control
    assert "healthcheck:" in control

    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    assert "--uds /run/hexchora/cp.sock" in dockerfile
    assert "--host" not in dockerfile
    assert "healthcheck.py" in dockerfile


def test_identity_headers_default_to_none_and_opt_in():
    text = CONF.read_text(encoding="utf-8")

    # server 级默认清空（每个反代 location 仍须显式 include，见下一个断言）
    for header in ("DN", "Issuer", "Serial", "Fingerprint", "Class"):
        assert f'proxy_set_header X-Client-{header} "";' in text or \
               f'proxy_set_header X-Client-Cert-{header} "";' in text

    blocks = _location_blocks(text)
    proxying = {path: body for path, body in blocks.items() if "proxy_pass" in body}
    assert set(proxying) == {
        "/healthz", "/boot/phase", "/boot/ipxe", "/boot-vars", "/devices/report",
        "/devices/enroll-report", "/devices/challenge",
        "/api/cp/", "/api/cp/enroll/renew", "/api/cp/enroll/crl",
    }

    for path, body in proxying.items():
        includes = re.findall(r"include\s+snippets/proxy-identity-(\w+)\.conf;", body)
        assert len(includes) == 1, f"{path} must include exactly one identity snippet, got {includes}"
        expected = ("client" if path in
                    {"/api/cp/", "/api/cp/enroll/renew", "/api/cp/enroll/crl"} else "none")
        assert includes[0] == expected, f"{path} identity snippet should be {expected}"

    # 客户端自带头不得被原样转发：none 片段必须清空全部五个头
    none = (SNIPPETS / "proxy-identity-none.conf").read_text(encoding="utf-8")
    for header in ("DN", "Issuer", "Serial", "Fingerprint", "Class"):
        prefix = "X-Client-" if header == "Class" else "X-Client-Cert-"
        assert f'proxy_set_header {prefix}{header} "";' in none
    client = (SNIPPETS / "proxy-identity-client.conf").read_text(encoding="utf-8")
    for var in ("$valid_client_dn", "$valid_client_issuer",
                "$valid_client_serial", "$valid_client_fp", "$valid_client_class"):
        assert var in client
    # 审计取证：验证结果与失败时的原始 issuer（不参与身份判断）
    assert "X-Client-Cert-Verify $ssl_client_verify;" in client
    assert "X-Client-Cert-Raw-Issuer $ssl_client_i_dn;" in client
    assert 'proxy_set_header X-Client-Cert-Raw-Issuer "";' in none

    # issuer → class：只有 users/nodes 两个域进 443；组件证书不得被当作 human
    assert "map $ssl_client_i_dn $client_class_raw" in text
    assert '"~*CN=hexchora-ca-users" human;' in text
    assert '"~*CN=hexchora-ca-nodes" component;' in text
    assert "ssl_client_certificate /etc/nginx/pki/ca-bundle.pem;" in text
    # 客户端证书链的 CRL 校验：users + nodes 拼接（控制面吊销后 reload 生效）
    assert "ssl_crl /etc/nginx/pki/clients.crl;" in text

    blocks = _location_blocks(text)
    assert 'if ($valid_client_class = "component") { return 403; }' in blocks["/api/cp/"]
    assert 'add_header Cache-Control "no-store" always;' in blocks["/api/cp/"]
    # location 级 add_header 会取消 server 级继承：安全头必须在本地重列
    for header in ("X-Content-Type-Options nosniff", "X-Frame-Options SAMEORIGIN",
                   "Referrer-Policy no-referrer"):
        assert f"add_header {header} always;" in blocks["/api/cp/"]
    renew = blocks["/api/cp/enroll/renew"]
    assert 'if ($valid_client_class != "component") { return 403; }' in renew
    # 审计来源：renew 也必须带上 nginx 覆盖写入的真实客户端地址
    assert "proxy_set_header X-Real-IP $remote_addr;" in renew
    crl = blocks["/api/cp/enroll/crl"]
    assert 'if ($ssl_client_verify != "SUCCESS") { return 401; }' in crl
    assert 'if ($valid_client_class != "component") { return 403; }' in crl
    assert "proxy_pass http://control_plane/enroll/crl;" in crl


def test_component_class_covers_legacy_promoted_ca():
    """遗留单 CA（CN=hexchora-ca）提升为 nodes 域后，存量组件证书仍判为 component：
    通用模式必须带 DN 边界，不能把 hexchora-ca-users 吞掉。"""
    text = CONF.read_text(encoding="utf-8")
    assert '"~*CN=hexchora-ca(,|/|$)" component;' in text
    assert '"~*CN=hexchora-ca-users" human;' in text


def test_public_nodes_crl_is_unauthenticated_and_read_only():
    """被吊销证书无法通过 mTLS CRL 端点自取吊销表：公开一条只读的 nodes.crl，
    供组件启动自检。只含序列号，不注入身份头，禁止缓存。"""
    text = CONF.read_text(encoding="utf-8")
    assert "location = /crl/nodes.crl {" in text
    block = _location_blocks(text)["/crl/nodes.crl"]
    assert "alias /etc/nginx/pki/nodes.crl;" in block
    assert "default_type application/pkix-crl;" in block
    assert "proxy_pass" not in block
    assert "ssl_client_verify" not in block
    assert "valid_client_class" not in block
    assert "proxy-identity" not in block
    assert 'if ($request_method !~ ^(GET|HEAD)$) { return 405; }' in block
    assert 'add_header Cache-Control "no-store" always;' in block
    for header in ("X-Content-Type-Options nosniff", "X-Frame-Options SAMEORIGIN",
                   "Referrer-Policy no-referrer"):
        assert f"add_header {header} always;" in block


def test_spa_csp_header_is_scoped_to_browser_entry():
    """CSP 只加在 443 SPA 入口：4443 是 iPXE 文本端点，API/CRL 为 JSON/CRL 且自带 add_header。"""
    text = CONF.read_text(encoding="utf-8")
    spa = _server_block_with_include(text, LISTEN_HTTPS)
    assert "add_header Content-Security-Policy" in spa
    assert "default-src 'self'" in spa
    assert "script-src 'self'" in spa
    assert "style-src 'self' 'unsafe-inline'" in spa
    assert "frame-ancestors 'self'" in spa
    assert "Content-Security-Policy" not in _server_block_with_include(text, LISTEN_BOOT)
    blocks = _location_blocks(text)
    for path in ("/api/cp/", "/crl/nodes.crl"):
        assert "Content-Security-Policy" not in blocks[path]


def test_control_plane_has_no_docker_access():
    """控制面不再经 docker.sock 操作 nginx/dnsmasq：容器不挂 socket，代码不依赖 SDK。"""
    compose = COMPOSE.read_text(encoding="utf-8")
    assert "docker.sock" not in _service_block(compose, "hexchora-control-plane")
    requirements = (ROOT / "control_plane" / "requirements.txt").read_text(encoding="utf-8")
    assert "docker==" not in requirements
    for path in (ROOT / "control_plane" / "app").rglob("*.py"):
        code = path.read_text(encoding="utf-8")
        assert "import docker" not in code, path
        assert "from docker" not in code, path


def test_nginx_reloads_itself_on_crl_change():
    """CRL 变化 / 控制面哨兵 → 容器内 watcher 自己 `nginx -s reload` 并回写 ack。"""
    dockerfile = NGINX_DOCKERFILE.read_text(encoding="utf-8")
    assert "hexchora-watch.sh" in dockerfile
    script = (ROOT / "webui" / "deploy" / "nginx" / "hexchora-watch.sh").read_text(encoding="utf-8")
    assert "nginx -s reload" in script
    assert "nginx.reload" in script and "nginx.ack" in script
    assert "tls-management.conf" in script and "tls-boot.conf" in script
    # 控制面与 nginx 共享 hexchora-run 卷（哨兵文件载体）
    compose = COMPOSE.read_text(encoding="utf-8")
    nginx = _service_block(compose, "hexchora-nginx")
    assert "hexchora-run:/run/hexchora" in nginx


def test_pep_never_mounts_ca_private_key():
    compose = COMPOSE.read_text(encoding="utf-8")
    assert "./control_plane/state/pki:/etc/nginx/pki:ro" not in compose
    # 只挂公开信任包目录（控制面写入 users + nodes 的 bundle），不挂任何私钥；
    # 挂载源是状态根下的绝对路径（仓库内相对路径会随 checkout 移动而断）
    nginx = _service_block(compose, "hexchora-nginx")
    assert "/control-plane/state/pki/nginx:/etc/nginx/pki:ro" in nginx
    assert "${HEXCHORA_STATE_DIR" in nginx

    dockerfile = NGINX_DOCKERFILE.read_text(encoding="utf-8")
    assert "nginx/snippets/ /etc/nginx/snippets/" in dockerfile
    assert "ca-bundle.pem" in dockerfile  # 启动前等待信任包就绪（控制面先生成）
    assert "clients.crl" in dockerfile    # 启动前等待 CRL 就绪（ssl_crl 缺文件会启动失败）


def test_boot_routes_are_exact_and_never_inject_identity():
    text = CONF.read_text(encoding="utf-8")
    assert "location ~ ^/(devices/|boot-vars)" not in text
    assert "location ^~ /devices/ {" in text

    for path in ("/boot/phase", "/boot/ipxe", "/boot-vars", "/devices/report",
                 "/devices/enroll-report", "/devices/challenge"):
        assert f"location = {path} {{" in text
    # 除精确端点外不暴露其他 /boot/ 路径
    assert not re.search(r"location\s+(?:\^~|~)\s+/boot/", text)
    block = _location_blocks(text)["/boot/ipxe"]
    assert "proxy-identity-none.conf" in block
    assert "proxy_pass http://control_plane;" in block
    assert "proxy_set_header Host $host;" in block
    assert 'add_header Cache-Control "no-store" always;' in block
    for header in ("X-Content-Type-Options nosniff", "X-Frame-Options SAMEORIGIN",
                   "Referrer-Policy no-referrer"):
        assert f"add_header {header} always;" in block
    assert "proxy_read_timeout 5s;" in block
    assert "proxy_connect_timeout 2s;" in block


def test_secureboot_listener_is_isolated():
    """4443 只服务 Secure Boot 引导：boot CA 证书与五个引导端点；不暴露静态资产。"""
    text = CONF.read_text(encoding="utf-8")
    block = _server_block_with_include(text, LISTEN_BOOT)
    assert "ssl_certificate     /etc/nginx/certs/boot-server.crt;" in block
    assert "ssl_certificate_key /etc/nginx/certs/boot-server.key;" in block
    assert "ssl_verify_client" not in block
    assert "/api/cp/" not in block
    assert "root /usr/share/nginx/html" not in block
    assert "proxy-identity-client" not in block

    locations = _location_blocks(block)
    proxying = {path: body for path, body in locations.items() if "proxy_pass" in body}
    assert set(proxying) == {"/boot/phase", "/boot-vars", "/devices/report",
                             "/devices/enroll-report", "/devices/challenge"}
    assert "/boot/ipxe" not in locations
    for path, body in proxying.items():
        assert "proxy-identity-none.conf" in body, path
    assert 'return 404;' in locations["/"]
    assert 'return 404;' in locations["/devices/"]
    assert "/tftp/" not in locations
    assert "/file/" not in locations
    assert "alias /tftp/;" not in block


def test_secureboot_compose_host_network_and_cert_wait():
    compose = COMPOSE.read_text(encoding="utf-8")
    assert "HEXCHORA_BOOT_HTTPS_PORT=${HEXCHORA_BOOT_HTTPS_PORT:-4443}" in compose
    assert "host.docker.internal" not in compose
    nginx = _service_block(compose, "hexchora-nginx")
    assert "network_mode: host" in nginx
    assert "ports:" not in nginx
    assert "extra_hosts" not in nginx
    dnsmasq = _service_block(compose, "hexchora-dnsmasq")
    assert "network_mode: host" in dnsmasq

    dockerfile = NGINX_DOCKERFILE.read_text(encoding="utf-8")
    assert "/etc/nginx/certs/boot-server.crt" in dockerfile


def test_storage_compose_uses_host_network_without_port_mapping():
    compose = STORAGE_COMPOSE.read_text(encoding="utf-8")
    for name in ("storager-agent", "nvmet-host"):
        block = _service_block(compose, name)
        assert "network_mode: host" in block, name
        assert "ports:" not in block, name
        assert "extra_hosts" not in block, name
    assert "host.docker.internal" not in compose
    assert "127.0.0.1" not in compose
    assert "hexchora-nvmet-run:/run/hexchora/nvmet" in compose


def test_edge_hardening_headers_and_tls():
    """不回显版本；TLS 协议由 spec.crypto 渲染片段提供；基础安全响应头。"""
    text = CONF.read_text(encoding="utf-8")
    assert "server_tokens off;" in text
    assert "include /etc/nginx/pki/tls-management.conf;" in text
    assert "include /etc/nginx/pki/tls-boot.conf;" in text
    assert "ssl_protocols " not in text
    dockerfile = (ROOT / "webui" / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    assert "tls-management.conf" in dockerfile and "tls-boot.conf" in dockerfile
    for header in ("X-Content-Type-Options nosniff",
                   "X-Frame-Options SAMEORIGIN",
                   "Referrer-Policy no-referrer"):
        assert f"add_header {header} always;" in text



def test_no_directory_listing_in_nginx():
    """引导链清单由控制面解析脚本生成：nginx 不提供目录列表，也没有 njs 执行面。"""
    text = CONF.read_text(encoding="utf-8")
    assert "location /browse/" not in text
    assert "location /api/browse/" not in text
    assert "js_content" not in text
    assert not (ROOT / "webui" / "deploy" / "nginx" / "njs").exists()


def test_static_roots_do_not_follow_symlinks():
    """tftp/ 由宿主机维护，解包可能带入符号链接：不得借此读出容器内其它路径
    （nginx 容器内还挂着 TOFU 服务端私钥）。"""
    text = CONF.read_text(encoding="utf-8")
    blocks = _location_blocks(text)
    assert "disable_symlinks on from=/tftp;" in blocks["/tftp/"]
    assert "location /file/" not in text


def test_dnsmasq_tftp_root_only_has_first_stage_files():
    """TFTP 根只挂首跳的固件与指针；配置、菜单等脚本必须经 HTTPS 提供。"""
    compose = COMPOSE.read_text(encoding="utf-8")
    dnsmasq = _service_block(compose, "hexchora-dnsmasq")
    assert "- ./tftp:/var/tftp:ro" not in dnsmasq
    assert "- ./tftp/snponly.efi:/var/tftp/snponly.efi:ro" in dnsmasq
    assert "- ./tftp/boot.ipxe:/var/tftp/boot.ipxe:ro" in dnsmasq


def test_management_proxy_preserves_external_host_port_for_origin_check():
    """自定义 HTTPS 端口下 Origin/(Host) 校验必须看到浏览器发出的 host:port。"""
    text = CONF.read_text(encoding="utf-8")
    block = _location_blocks(text)["/api/cp/"]
    assert "proxy_set_header Host $http_host;" in block
    assert "proxy_set_header Host $host;" not in block


def test_http_redirect_uses_rendered_san_and_port_snippet():
    """80 端口重定向不硬编码 443、不反射任意 Host：规则来自控制面渲染片段。"""
    text = CONF.read_text(encoding="utf-8")
    server80 = _server_block_with_include(text, LISTEN_HTTP)
    assert "include /etc/nginx/pki/http-redirect.conf;" in server80
    assert "return 301 https://$host$request_uri;" not in server80
    dockerfile = NGINX_DOCKERFILE.read_text(encoding="utf-8")
    assert "http-redirect.conf" in dockerfile
    watcher = (ROOT / "webui" / "deploy" / "nginx" / "hexchora-watch.sh").read_text(
        encoding="utf-8")
    assert "http-redirect.conf" in watcher


def test_nginx_listeners_come_from_generated_snippets():
    """listen 指令全部来自控制面渲染片段，server 块不硬编码端口/地址族。"""
    text = CONF.read_text(encoding="utf-8")
    assert not re.search(r"^\s*listen\b", text, re.M)
    for include in (LISTEN_HTTP, LISTEN_HTTPS, LISTEN_BOOT):
        assert text.count(f"include {include};") == 1
    server80 = _server_block_with_include(text, LISTEN_HTTP)
    assert "include /etc/nginx/pki/http-redirect.conf;" in server80
    spa = _server_block_with_include(text, LISTEN_HTTPS)
    assert "ssl_certificate     /etc/nginx/certs/server.crt;" in spa
    boot = _server_block_with_include(text, LISTEN_BOOT)
    assert "ssl_certificate     /etc/nginx/certs/boot-server.crt;" in boot


def test_nginx_waits_for_listen_snippets_and_reloads_on_change():
    """启动前等待三个 listen 片段就绪；片段变化触发容器内 watcher reload。"""
    dockerfile = NGINX_DOCKERFILE.read_text(encoding="utf-8")
    wait_cmd = next(line for line in dockerfile.splitlines() if line.startswith("CMD "))
    for snippet in (LISTEN_HTTP, LISTEN_HTTPS, LISTEN_BOOT):
        assert f"[ ! -f {snippet} ]" in wait_cmd
    watcher = (ROOT / "webui" / "deploy" / "nginx" / "hexchora-watch.sh").read_text(
        encoding="utf-8")
    for snippet in (LISTEN_HTTP, LISTEN_HTTPS, LISTEN_BOOT):
        assert snippet in watcher
    assert "nginx -t" in watcher and "nginx -s reload" in watcher
