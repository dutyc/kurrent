"""引导脚本不变量：IPv4/IPv6 双栈入口、netX/mac 身份与无秘密回归。"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BOOT = ROOT / "tftp/boot.ipxe"
CFG = ROOT / "tftp/boot.ipxe.cfg"
MENU = ROOT / "tftp/menu.ipxe"


def _code(path: Path) -> str:
    """去除注释后的脚本代码，避免注释文本干扰断言。"""
    return "\n".join(
        line.split("#", 1)[0] for line in path.read_text(encoding="utf-8").splitlines()
    )


def _lines(path: Path) -> list[str]:
    return [line.strip() for line in _code(path).splitlines() if line.strip()]


def test_boot_ipxe_defaults_https_port_only_when_unset():
    lines = _lines(BOOT)
    assert "isset ${https-port} || set https-port 443" in lines
    assert "set https-port 443" not in lines
    assert "tftp://" not in _code(BOOT)


def test_boot_ipxe_keeps_ipv4_next_server_path_and_menu_chain():
    lines = _lines(BOOT)
    assert any(
        line.startswith("isset ${next-server} && ")
        and "chain --autofree https://${next-server}:${https-port}/tftp/boot.ipxe.cfg" in line
        and line.endswith("||")
        for line in lines
    )
    assert any(
        line.startswith("isset ${menu-url} && ")
        and "chain --replace --autofree ${menu-url}" in line
        and line.endswith("||")
        for line in lines
    )
    assert not any(line.startswith("set https-url ") for line in lines)


def test_boot_cfg_preserves_preset_values_and_derives_ipv4_defaults():
    lines = _lines(CFG)
    for assignment in (
        "isset ${controller_ip} || set controller_ip ${next-server}",
        "isset ${https-port} || set https-port 443",
        "isset ${https-url} || set https-url https://${controller_ip}:${https-port}/",
    ):
        assert assignment in lines, assignment
    for var in ("controller_ip", "https-port", "https-url"):
        assert not any(line.startswith(f"set {var} ") for line in lines), var
    # menu-url 与 storager-ip 默认值由（可选预置的）https-url / controller_ip 派生，
    # IPv6 预置的 controller_ip 为裸地址，storager-ip 默认同样保持裸地址。
    assert "set menu-url ${https-url}tftp/menu.ipxe" in lines
    assert "set storager-ip ${controller_ip}" in lines


def test_boot_cfg_uses_netx_mac_identity_and_safe_hostname():
    code = _code(CFG)
    lines = _lines(CFG)
    assert "set q-mac ${netX/mac}" in lines
    assert "set q-net-mac ${netX/mac}" in lines
    assert "set q-mac ${mac}" not in lines
    # ${mac} 仅由 DHCPv4 设置，IPv6-only 下为空；脚本代码中不得再依赖它。
    assert "${mac}" not in code
    assert "${netX/mac:uristring}" not in code
    assert "isset ${hostname} && set q-hostname ${hostname} || set q-hostname" in lines
    assert "set q-hostname ${hostname}" not in lines
    assert "${hostname:uristring}" not in code
    fallback = (
        "isset ${hostname} && set initiator-iqn ${base-iqn}:${hostname} || "
        "set initiator-iqn ${base-iqn}:${netX/mac}"
    )
    assert code.count(fallback) == 2


def test_boot_cfg_keeps_attestation_paths_and_has_no_embedded_secrets():
    code = _code(CFG)
    for token in (
        "akgen",
        "akpub",
        "quote ${nonce}",
        "ak_public=${q-ak-public:uristring}",
        "ak_name=${q-ak-name:uristring}",
        "ak_type=${q-ak-type:uristring}",
        "sb=${q-sb:uristring}",
        "attestation=${attestation:uristring}",
        '"version":2',
        '"pcr":{"bank":"sha256","selection":[0,2,4,7]}',
    ):
        assert token in code, token
    for stale in ("keygen", "sign ${nonce}", "sig=${sig}",
                  "quote=${quote}", "quote_sig=${quote-sig}"):
        assert stale not in code, stale
    # 明文引导脚本不带任何密钥/凭据或密钥材料。
    assert "DHHC-1:" not in code
    assert "BEGIN " not in code
    assert not re.search(
        r"^set\s+(?:nvmeof-secret|nvmeof-tls-psk|server-fingerprint|trust)\b", code, re.M
    )
    # 引导端点路径与调用次数保持不变；所有查询参数经快照变量再做 :uristring 编码。
    assert code.count("devices/report?") == 2
    assert code.count("devices/challenge?") == 1
    assert code.count("boot-vars?") == 3
    query_lines = [line for line in code.splitlines() if "chain " in line and "?" in line]
    assert len(query_lines) == 6
    for line in query_lines:
        query = line.split("?", 1)[1].split(" ", 1)[0]
        for name in re.findall(r"\$\{([^}]+)\}", query):
            if name == "ek-report-params":
                continue
            assert name.endswith(":uristring"), (line, name)


def test_menu_keeps_dual_stack_data_plane_selection():
    code = _code(MENU)
    assert "isset ${data-plane-adrfam} || set data-plane-adrfam ipv4" in code
    assert "isset ${storager-uri-host} || set storager-uri-host ${storager-ip}" in code
    assert "iseq ${data-plane-adrfam} ipv6 || set netX/gateway ${storager-ip}" in code
    assert "\nset netX/gateway" not in code
    assert "set root-path nvme://${storager-uri-host}:${nvmeof-tls-port}/${disk-nqn}" in code


def _labels(path: Path) -> list[str]:
    return [line[1:].split()[0] for line in _lines(path) if line.startswith(":")]


def _goto_targets(path: Path) -> list[str]:
    targets = []
    for line in _lines(path):
        tokens = line.split()
        for i, token in enumerate(tokens):
            if token == "goto":
                assert i + 1 < len(tokens), line
                targets.append(tokens[i + 1])
    return targets


def _menu_item_labels() -> list[str]:
    items = []
    for line in _lines(MENU):
        if not line.startswith("item"):
            continue
        tokens = line.split()
        if len(tokens) == 1 or "--gap" in tokens:
            continue
        idx = 1
        while idx < len(tokens) and tokens[idx].startswith("--"):
            idx += 2 if tokens[idx] == "--key" else 1
        assert idx < len(tokens), line
        items.append(tokens[idx])
    return items


def test_scripts_have_unique_labels_and_resolvable_goto_targets():
    for path in (BOOT, CFG, MENU):
        labels = _labels(path)
        if path is not BOOT:
            assert labels, path
        assert len(labels) == len(set(labels)), path
        for target in _goto_targets(path):
            if target.startswith("${"):
                continue
            assert target in labels, (path.name, target, labels)


def test_boot_ipxe_falls_through_when_next_server_or_menu_url_is_empty():
    lines = _lines(BOOT)
    next_server = next(
        i for i, line in enumerate(lines) if "isset ${next-server} && chain" in line)
    assert lines[next_server].endswith("||")
    assert lines[next_server + 1].startswith("isset ${menu-url} && chain")
    assert lines[next_server + 1].endswith("||")
    assert next_server + 1 == len(lines) - 1


def test_boot_cfg_failure_branches_target_declared_fallbacks():
    lines = _lines(CFG)
    assert any(
        "devices/challenge?" in line
        and line.endswith("&& goto quoted || goto bootvars")
        for line in lines
    )
    assert "quote ${nonce} || goto bootvars" in lines
    assert any(
        "boot-vars?" in line and "attestation=${attestation:uristring} || goto retry-vars" in line
        for line in lines
    )
    assert any(
        "boot-vars?" in line and line.endswith("|| goto vars-done")
        for line in lines
    )
    assert lines.count("goto vars-done") >= 2
    assert any("boot-vars?" in line and line.endswith("|| goto vars-done")
               for line in lines if "attestation=" not in line)
    assert "akpub || goto report-fingerprint" in lines
    assert "goto report-done" in lines


def test_menu_items_and_failure_paths_are_resolvable():
    labels = set(_labels(MENU))
    items = _menu_item_labels()
    assert items
    assert len(items) == len(set(items))
    assert set(items) <= labels
    assert "goto ${selected}" in _lines(MENU)
    lines = _lines(MENU)
    assert "choose --timeout ${menu-timeout} --default ${menu-default} selected || goto cancel" in lines
    for var in ("nvmeof-tls-port", "nvmeof-tls-psk", "disk-nqn"):
        assert f"isset ${{{var}}} || goto failed" in lines
    assert "sanboot ${root-path} || goto failed" in lines
    assert "goto shell" in lines
    assert "goto start" in lines
