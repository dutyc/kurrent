"""引导链状态：UEFI 固件能力、引导脚本链与菜单可用性。"""

import hashlib
import json
import re
from pathlib import Path

import pytest

from control_plane.app.boot import assets as boot_assets
from control_plane.app.pki import boot as boot_pki
from control_plane.app.core import config

DNSMASQ = """\
dhcp-match=set:efi64,option:client-arch,7
dhcp-boot=tag:efi64,snponly.efi
dhcp-userclass=set:ipxe,iPXE
dhcp-boot=tag:ipxe,boot.ipxe
"""

BOOT_IPXE = """\
#!ipxe
set https-port 443
chain --autofree https://${next-server}:${https-port}/tftp/boot.ipxe.cfg ||
chain --replace --autofree ${menu-url} ||
"""

BOOT_CFG = """\
#!ipxe
set https-port 443
set https-url https://${controller_ip}:${https-port}/
set menu-url ${https-url}tftp/menu.ipxe
"""

FIRMWARE = (
    b"iPXE 2.0.0+ (ge6e51)\x00HTTPS\x00efi_nvs\x00"
    b"Usage: akgen\x00Usage: akpub\x00Usage: quote\x00Usage: sbenroll\x00"
    b"Trusted server certificate fingerprint (TOFU)\x00"
)

MENU = """\
#!ipxe
:start
menu iPXE boot menu for ${initiator-iqn}
item --key b boot-os    Boot ${os}
item --key c config     Configure settings

:boot-os
set root-path nvme://${storager-ip}:${port}/${disk-nqn}
sanboot ${root-path} || goto failed
"""


def _tree(tmp_path: Path) -> tuple[Path, Path]:
    tftp = tmp_path / "tftp"
    tftp.mkdir()
    (tftp / "snponly.efi").write_bytes(FIRMWARE)
    (tftp / "boot.ipxe").write_text(BOOT_IPXE, encoding="utf-8")
    (tftp / "boot.ipxe.cfg").write_text(BOOT_CFG, encoding="utf-8")
    (tftp / "menu.ipxe").write_text(MENU, encoding="utf-8")
    conf = tmp_path / "dnsmasq.conf"
    conf.write_text(DNSMASQ, encoding="utf-8")
    return conf, tftp


def test_inventory_reports_uefi_firmware_chain_and_menu(tmp_path):
    conf, tftp = _tree(tmp_path)
    data = boot_assets.inventory(conf, tftp)

    assert len(data["firmware"]) == 1
    firmware = data["firmware"][0]
    assert firmware["mode"] == "uefi"
    assert firmware["file"] == "snponly.efi"
    assert firmware["status"] == "ok"
    assert firmware["version"] == "2.0.0+ (ge6e51)"
    assert all(cap["present"] for cap in firmware["capabilities"])
    assert firmware["host_path"] == "tftp/snponly.efi"

    assert {item["file"] for item in data["stage2"]} == {"boot.ipxe", "boot.ipxe.cfg", "menu.ipxe"}
    assert all(item["status"] == "ok" for item in data["stage2"])
    assert data["menu"] == {"status": "ok", "items": 2, "options": [{"value": v, "label": v} for v in ("config", "shell", "reboot", "exit")]}


def test_inventory_finds_cfg_and_menu_after_conditional_chain(tmp_path):
    """Conditional chain lines (isset ... && chain ...) must still resolve cfg and menu."""
    conf, tftp = _tree(tmp_path)
    (tftp / "boot.ipxe").write_text(
        "#!ipxe\n"
        "isset ${https-port} || set https-port 443\n"
        "isset ${next-server} && chain --autofree https://${next-server}:${https-port}/tftp/boot.ipxe.cfg ||\n"
        "isset ${menu-url} && chain --replace --autofree ${menu-url} ||\n",
        encoding="utf-8",
    )

    data = boot_assets.inventory(conf, tftp)
    assert {item["file"] for item in data["stage2"]} == {"boot.ipxe", "boot.ipxe.cfg", "menu.ipxe"}
    assert data["menu"]["status"] == "ok"
    assert data["menu"]["items"] == 2


def test_repo_boot_script_cfg_and_menu_are_inventoried(tmp_path):
    root = Path(__file__).resolve().parents[2]
    conf, tftp = _tree(tmp_path)
    for name in ("boot.ipxe", "boot.ipxe.cfg", "menu.ipxe"):
        (tftp / name).write_text((root / "tftp" / name).read_text(encoding="utf-8"), encoding="utf-8")

    data = boot_assets.inventory(conf, tftp)
    assert {item["file"] for item in data["stage2"]} == {"boot.ipxe", "boot.ipxe.cfg", "menu.ipxe"}
    assert data["menu"]["status"] == "ok"
    assert data["menu"]["items"] >= 4


def test_inventory_reports_all_first_hop_firmware(tmp_path):
    """efi64 与 full 两个 tag 都声明时，两份首跳固件都进 firmware[]，各自带 tag 与能力检查。"""
    conf, tftp = _tree(tmp_path)
    (tftp / "ipxe.efi").write_bytes(FIRMWARE)
    conf.write_text(
        "dhcp-match=set:efi64,option:client-arch,7\n"
        "dhcp-boot=tag:efi64,snponly.efi\n"
        "dhcp-boot=tag:full,ipxe.efi\n"
        "dhcp-userclass=set:ipxe,iPXE\n"
        "dhcp-boot=tag:ipxe,boot.ipxe\n",
        encoding="utf-8",
    )

    data = boot_assets.inventory(conf, tftp)
    by_tag = {item["tag"]: item for item in data["firmware"]}
    assert set(by_tag) == {"efi64", "full"}
    assert by_tag["efi64"]["file"] == "snponly.efi"
    assert by_tag["full"]["file"] == "ipxe.efi"
    assert by_tag["full"]["label"] == "UEFI (all drivers)"
    assert all(item["status"] == "ok" for item in by_tag.values())


def test_firmware_capability_gap_is_flagged(tmp_path):
    """文件存在但缺少 boot.ipxe 依赖的命令时必须标出来，不能只看文件在不在。"""
    conf, tftp = _tree(tmp_path)
    (tftp / "snponly.efi").write_bytes(FIRMWARE.replace(b"Usage: quote\x00", b""))

    uefi = boot_assets.inventory(conf, tftp)["firmware"][0]
    assert uefi["status"] == "incomplete"
    assert [cap["id"] for cap in uefi["capabilities"] if not cap["present"]] == ["quote"]


def test_sbenroll_capability_is_reported(tmp_path):
    """镜像需带 sbenroll：没有该命令就无法经网络写 Secure Boot 密钥。"""
    conf, tftp = _tree(tmp_path)
    caps = {cap["id"]: cap["present"] for cap in boot_assets.inventory(conf, tftp)["firmware"][0]["capabilities"]}
    assert caps["sbenroll"] is True

    (tftp / "snponly.efi").write_bytes(FIRMWARE.replace(b"Usage: sbenroll\x00", b""))
    uefi = boot_assets.inventory(conf, tftp)["firmware"][0]
    assert uefi["status"] == "incomplete"
    assert [cap["id"] for cap in uefi["capabilities"] if not cap["present"]] == ["sbenroll"]


def test_missing_firmware_and_empty_script_are_reported(tmp_path):
    conf, tftp = _tree(tmp_path)
    (tftp / "snponly.efi").unlink()
    (tftp / "boot.ipxe.cfg").write_bytes(b"")

    data = boot_assets.inventory(conf, tftp)
    assert data["firmware"][0]["status"] == "missing"
    chain = {item["file"]: item for item in data["stage2"]}
    assert chain["boot.ipxe.cfg"]["status"] == "empty"


def test_menu_unavailable_without_menu_file(tmp_path):
    conf, tftp = _tree(tmp_path)
    (tftp / "menu.ipxe").unlink()

    data = boot_assets.inventory(conf, tftp)
    assert data["menu"] == {"status": "unavailable", "items": 0, "options": [{"value": v, "label": v} for v in ("config", "shell", "reboot", "exit")]}
    assert {item["file"]: item["status"] for item in data["stage2"]}["menu.ipxe"] == "missing"


def test_escaping_paths_are_rejected_and_never_read(tmp_path):
    (tmp_path / "outside.ipxe").write_text(
        "menu leaked\nitem a Leaked\n", encoding="utf-8"
    )
    tftp = tmp_path / "tftp"
    tftp.mkdir()
    (tftp / "snponly.efi").write_bytes(FIRMWARE)
    (tftp / "boot.ipxe").write_text(
        "chain --autofree ../outside.cfg ||\n", encoding="utf-8"
    )
    conf = tmp_path / "dnsmasq.conf"
    conf.write_text(
        "dhcp-boot=tag:efi64,../outside.efi\n"
        "dhcp-boot=tag:ipxe,boot.ipxe\n",
        encoding="utf-8",
    )

    data = boot_assets.inventory(conf, tftp)
    assert data["firmware"][0]["status"] == "rejected"
    chain = {item["file"]: item["status"] for item in data["stage2"]}
    assert chain == {"boot.ipxe": "ok", "../outside.cfg": "rejected"}
    assert data["menu"] == {"status": "unavailable", "items": 0, "options": [{"value": v, "label": v} for v in ("config", "shell", "reboot", "exit")]}


def test_config_url_outside_tftp_is_not_read(tmp_path):
    conf, tftp = _tree(tmp_path)
    (tftp / "boot.ipxe").write_text(
        "#!ipxe\nchain --autofree https://evil.example/other.cfg ||\n",
        encoding="utf-8",
    )

    data = boot_assets.inventory(conf, tftp)
    assert {item["file"] for item in data["stage2"]} == {"boot.ipxe"}
    assert data["menu"] == {"status": "unavailable", "items": 0, "options": [{"value": v, "label": v} for v in ("config", "shell", "reboot", "exit")]}


def test_strip_comment_is_quote_aware():
    assert boot_assets._strip_comment('echo "a#b" # trailing') == 'echo "a#b"'
    assert boot_assets._strip_comment("set x 'a#b'") == "set x 'a#b'"
    assert boot_assets._strip_comment("set x 1 # comment") == "set x 1"


def test_ipxe_logical_lines_join_continuations_and_skip_comments():
    text = (
        "#!ipxe\n"
        "# comment \\\n"
        "\n"
        "chain --autofree \\\n"
        "  https://host/tftp/boot.ipxe.cfg ||\n"
        "\n"
        "isset ${menu-url} || \\\n"
        "  set menu-url ${https-url}tftp/menu.ipxe\n"
    )
    assert boot_assets._ipxe_logical_lines(text) == [
        "chain --autofree https://host/tftp/boot.ipxe.cfg ||",
        "isset ${menu-url} || set menu-url ${https-url}tftp/menu.ipxe",
    ]


def test_ipxe_tokens_preserve_variables_and_split_quoted_args():
    assert boot_assets._ipxe_tokens(
        'isset ${menu-url} && chain --autofree '
        '"https://${next-server}:${https-port}/tftp/boot.ipxe.cfg" ||'
    ) == [
        "isset", "${menu-url}", "&&", "chain", "--autofree",
        "https://${next-server}:${https-port}/tftp/boot.ipxe.cfg", "||",
    ]
    assert boot_assets._ipxe_tokens(
        "chain 'a b.cfg' ; set menu-url ${https-url}tftp/menu.ipxe"
    ) == [
        "chain", "a b.cfg", ";", "set", "menu-url",
        "${https-url}tftp/menu.ipxe",
    ]


def test_ipxe_commands_split_on_separators_and_continuations():
    text = (
        "isset ${x} && chain --autofree \\\n"
        "  https://host/tftp/boot.ipxe.cfg || goto failed\n"
        "echo done ; set menu-url ${https-url}tftp/menu.ipxe\n"
    )
    assert boot_assets._ipxe_commands(text) == [
        ["isset", "${x}"],
        ["chain", "--autofree", "https://host/tftp/boot.ipxe.cfg"],
        ["goto", "failed"],
        ["echo", "done"],
        ["set", "menu-url", "${https-url}tftp/menu.ipxe"],
    ]


def test_find_cfg_name_handles_continuation_quotes_and_separators():
    assert boot_assets._find_cfg_name(
        "chain --autofree \\\n  https://host/tftp/boot.ipxe.cfg ||\n"
    ) == "boot.ipxe.cfg"
    assert boot_assets._find_cfg_name(
        'chain --autofree "https://host:443/tftp/other.cfg" ||\n'
    ) == "other.cfg"
    assert boot_assets._find_cfg_name(
        "isset ${x} ; chain --replace --autofree /tftp/semi.cfg\n"
    ) == "semi.cfg"
    assert boot_assets._find_cfg_name(
        "chain --autofree ${menu-url} || echo https://host/tftp/wrong.cfg\n"
    ) is None
    assert boot_assets._find_cfg_name(
        "echo chain https://host/tftp/wrong.cfg\n"
    ) is None


def test_find_set_value_handles_conditionals_quotes_and_last_assignment():
    text = (
        "isset ${menu-url} || set menu-url ${https-url}tftp/menu.ipxe\n"
        'set menu-url "https://host:443/tftp/menu.ipxe"\n'
        "set menu-url\n"
        'set menu-url ""\n'
    )
    assert boot_assets._find_set_value(text, "menu-url") == "https://host:443/tftp/menu.ipxe"
    assert boot_assets._find_set_value(
        "isset ${menu-url} || set menu-url ${https-url}tftp/menu.ipxe\n",
        "menu-url",
    ) == "${https-url}tftp/menu.ipxe"
    assert boot_assets._find_set_value("echo set menu-url wrong\n", "menu-url") is None
    assert boot_assets._find_set_value(
        "set os-label ${os} ${os-version}\n", "os-label"
    ) == "${os} ${os-version}"


def test_local_rel_maps_tftp_root_and_rejects_other_absolute_paths():
    assert boot_assets._local_rel("/tftp/menu.ipxe") == "menu.ipxe"
    assert boot_assets._local_rel("/tftp/") is None
    assert boot_assets._local_rel("/etc/passwd") is None
    assert boot_assets._local_rel("//etc/passwd") is None
    assert boot_assets._local_rel("boot.ipxe.cfg") == "boot.ipxe.cfg"
    assert boot_assets._local_rel("tftp://host/tftp/menu.ipxe") == "tftp/menu.ipxe"


def test_inventory_resolves_continued_and_absolute_tftp_paths(tmp_path):
    conf, tftp = _tree(tmp_path)
    (tftp / "boot.ipxe").write_text(
        "#!ipxe\n"
        "isset ${x} && chain --autofree \\\n"
        "  /tftp/boot.ipxe.cfg ||\n"
        "chain --replace --autofree ${menu-url} ||\n",
        encoding="utf-8",
    )
    (tftp / "boot.ipxe.cfg").write_text(
        "#!ipxe\n"
        "set https-url https://${controller_ip}:${https-port}/\n"
        "isset ${menu-url} || set menu-url ${https-url}tftp/menu.ipxe\n"
        'set menu-url "/tftp/menu.ipxe"\n',
        encoding="utf-8",
    )

    data = boot_assets.inventory(conf, tftp)
    assert {item["file"] for item in data["stage2"]} == {
        "boot.ipxe", "boot.ipxe.cfg", "menu.ipxe"}
    assert data["menu"]["status"] == "ok"


def test_tftp_absolute_path_traversal_is_rejected_and_not_read(tmp_path):
    (tmp_path / "outside.ipxe").write_text(
        "menu leaked\nitem a Leaked\n", encoding="utf-8"
    )
    conf, tftp = _tree(tmp_path)
    (tftp / "boot.ipxe").write_text(
        "chain --autofree /tftp/../outside.cfg ||\n", encoding="utf-8"
    )

    data = boot_assets.inventory(conf, tftp)
    chain = {item["file"]: item["status"] for item in data["stage2"]}
    assert chain["../outside.cfg"] == "rejected"
    assert data["menu"]["status"] == "unavailable"


def test_dnsmasq_quoted_boot_and_ipv6_values_are_parsed(tmp_path):
    conf, tftp = _tree(tmp_path)
    conf.write_text(
        'dhcp-boot=tag:efi64,"snponly.efi"\n'
        'dhcp-boot=tag:ipxe,"boot.ipxe"\n'
        'dhcp-option=tag:!ipxe,option6:bootfile-url,"tftp://[fd00:80::2]/snponly.efi"\n'
        'dhcp-option=option6:bootfile-url,"https://[fd00:80::2]:443/boot/ipxe"\n',
        encoding="utf-8",
    )

    data = boot_assets.inventory(conf, tftp)
    assert data["firmware"][0]["file"] == "snponly.efi"
    assert data["firmware"][0]["status"] == "ok"
    assert {item["file"] for item in data["stage2"]} == {
        "boot.ipxe", "boot.ipxe.cfg", "menu.ipxe"}
    assert data["ipv6"] == {"bootfile_urls": [
        {"tags": ["!ipxe"], "url": "tftp://[fd00:80::2]/snponly.efi"},
        {"tags": [], "url": "https://[fd00:80::2]:443/boot/ipxe"},
    ]}


def test_dnsmasq_first_boot_entry_per_tag_wins(tmp_path):
    conf, tftp = _tree(tmp_path)
    conf.write_text(
        'dhcp-boot=tag:ipxe,"boot.ipxe"\n'
        "dhcp-boot=tag:ipxe,other.ipxe\n",
        encoding="utf-8",
    )

    data = boot_assets.inventory(conf, tftp)
    assert {item["file"] for item in data["stage2"]} == {
        "boot.ipxe", "boot.ipxe.cfg", "menu.ipxe"}
    assert data["menu"]["status"] == "ok"


def test_inventory_reports_ipv6_bootfile_urls(tmp_path):
    """解析 DHCPv6 option 59：非 iPXE 与 iPXE/tag 两类取值按配置行序暴露。"""
    conf, tftp = _tree(tmp_path)
    conf.write_text(
        DNSMASQ
        + "dhcp-option=tag:!ipxe,option6:bootfile-url,tftp://[fd00:80::2]/snponly.efi\n"
        + "dhcp-option=tag:ipxe,option6:bootfile-url,https://[fd00:80::2]:443/boot/ipxe\n",
        encoding="utf-8",
    )
    data = boot_assets.inventory(conf, tftp)
    assert data["ipv6"] == {"bootfile_urls": [
        {"tags": ["!ipxe"], "url": "tftp://[fd00:80::2]/snponly.efi"},
        {"tags": ["ipxe"], "url": "https://[fd00:80::2]:443/boot/ipxe"},
    ]}
    assert not data["ipv6"]["bootfile_urls"][0]["url"].startswith("/")
    # 现有 IPv4 字段语义不变
    assert data["firmware"][0]["file"] == "snponly.efi"
    assert {item["file"] for item in data["stage2"]} == {
        "boot.ipxe", "boot.ipxe.cfg", "menu.ipxe"}


def test_inventory_ipv6_bootfile_urls_empty_for_ipv4_only_and_supports_untagged(tmp_path):
    conf, tftp = _tree(tmp_path)
    assert boot_assets.inventory(conf, tftp)["ipv6"] == {"bootfile_urls": []}

    conf.write_text(
        DNSMASQ
        + "dhcp-option=option6:bootfile-url,tftp://[fd00:80::2]/snponly.efi # UEFI\n",
        encoding="utf-8",
    )
    assert boot_assets.inventory(conf, tftp)["ipv6"] == {"bootfile_urls": [
        {"tags": [], "url": "tftp://[fd00:80::2]/snponly.efi"},
    ]}


def test_repo_menu_uses_uri_host_and_family_gateway():
    root = Path(__file__).resolve().parents[2]
    menu = (root / "tftp/menu.ipxe").read_text(encoding="utf-8")
    code = "\n".join(line.split("#", 1)[0] for line in menu.splitlines())

    assert "isset ${data-plane-adrfam} || set data-plane-adrfam ipv4" in code
    assert "isset ${storager-uri-host} || set storager-uri-host ${storager-ip}" in code
    assert "iseq ${data-plane-adrfam} ipv6 || set netX/gateway ${storager-ip}" in code
    assert "\nset netX/gateway" not in code
    assert "set root-path nvme://${storager-uri-host}:${nvmeof-tls-port}/${disk-nqn}" in code


def test_repo_boot_chain_keeps_tftp_to_pointer():
    root = Path(__file__).resolve().parents[2]
    boot = (root / "tftp/boot.ipxe").read_text(encoding="utf-8")
    cfg = (root / "tftp/boot.ipxe.cfg").read_text(encoding="utf-8")
    boot_code = "\n".join(line.split("#", 1)[0] for line in boot.splitlines())
    cfg_code = "\n".join(line.split("#", 1)[0] for line in cfg.splitlines())

    assert "tftp://" not in boot_code
    assert "https://${next-server}:${https-port}/tftp/boot.ipxe.cfg" in boot_code
    assert "boot-url" not in cfg_code
    assert "boot-dir" not in cfg_code
    assert "set https-port 443" in boot_code
    assert "set https-port 443" in cfg_code

    # 设备身份随引导脚本一起交付：缺任一步都会让设备拿不到凭据
    for token in ("akgen", "akpub", "quote ${nonce}",
                  "ak_public=${q-ak-public:uristring}", "ak_name=${q-ak-name:uristring}",
                  "sb=${q-sb:uristring}",
                  "attestation=${attestation:uristring}",
                  '"version":2', '"pcr":{"bank":"sha256","selection":[0,2,4,7]}'):
        assert token in cfg_code, token
    # v2 信封是唯一生产格式：v1 的 quote/quote_sig 请求参数不再出现
    for stale in ("keygen", "sign ${nonce}", "sig=${sig}",
                  "quote=${quote}", "quote_sig=${quote-sig}"):
        assert stale not in cfg_code, stale

    # 无 TPM 也要上报（控制面记 no_tpm），但不带 AK 参数
    assert ":report-fingerprint" in cfg_code
    reports = [line for line in cfg_code.splitlines() if "devices/report?" in line]
    assert len(reports) == 2
    assert "ak_public=" in reports[0]
    assert "ak_public=" not in reports[1]
    assert "sb=${q-sb:uristring}" in reports[1]


def test_repo_boot_chain_stages_typed_settings_before_uri_encoding():
    """iPXE 的 :uristring 会覆盖原设置类型：非字符串设置须先 set 成字符串再编码。"""
    root = Path(__file__).resolve().parents[2]
    cfg = (root / "tftp/boot.ipxe.cfg").read_text(encoding="utf-8")
    cfg_code = "\n".join(line.split("#", 1)[0] for line in cfg.splitlines())

    snapshots = {
        "q-mac": "${netX/mac}",
        "q-net-mac": "${netX/mac}",
        "q-uuid": "${uuid}",
        "q-manufacturer": "${manufacturer}",
        "q-product": "${product}",
        "q-serial": "${serial}",
        "q-cpumodel": "${cpumodel}",
        "q-mem-total": "${mem-total}",
        "q-mem-type": "${mem-type}",
        "q-mem-speed": "${mem-speed}",
        "q-chip": "${netX/chip}",
        "q-busid": "${netX/busid}",
        "q-hostname": "${hostname}",
        "q-sb": "${sb}",
        "q-ak-public": "${ak-public}",
        "q-ak-name": "${ak-name}",
        "q-ak-type": "${ak-type}",
        "q-ek-public": "${ek-public-fingerprint}",
        "q-ek-cert": "${ek-cert-fingerprint}",
        "q-nonce": "${nonce}",
    }
    for var, source in snapshots.items():
        assert f"set {var} {source}" in cfg_code, var
        assert f"${{{var}:uristring}}" in cfg_code, var
        assert f"{source[:-1]}:uristring}}" not in cfg_code, source


def test_repo_boot_chain_stages_sb_after_akpub():
    """sb 由 akpub 读取并写入设置，快照必须在 akpub 之后且覆盖两条上报分支。"""
    root = Path(__file__).resolve().parents[2]
    cfg = (root / "tftp/boot.ipxe.cfg").read_text(encoding="utf-8")
    cfg_code = "\n".join(line.split("#", 1)[0] for line in cfg.splitlines())

    assert cfg_code.count("set q-sb ${sb}") == 2
    akpub = cfg_code.index("akpub || goto report-fingerprint")
    report = cfg_code.index("devices/report?")
    no_tpm = cfg_code.index(":report-fingerprint")
    assert akpub < cfg_code.index("set q-sb ${sb}") < report
    assert no_tpm < cfg_code.index("set q-sb ${sb}", no_tpm) < cfg_code.index("devices/report?", no_tpm)


def test_repo_boot_chain_uri_encodes_all_query_values():
    root = Path(__file__).resolve().parents[2]
    cfg = (root / "tftp/boot.ipxe.cfg").read_text(encoding="utf-8")
    cfg_code = "\n".join(line.split("#", 1)[0] for line in cfg.splitlines())

    query_lines = [line for line in cfg_code.splitlines()
                   if "chain " in line and "?" in line]
    assert len(query_lines) == 6
    prebuilt_fragments = {"ek-report-params"}
    for line in query_lines:
        query = line.split("?", 1)[1].split(" ", 1)[0]
        for name in re.findall(r"\$\{([^}]+)\}", query):
            if name in prebuilt_fragments:
                continue
            assert name.endswith(":uristring"), (line, name)

    fragment_lines = [line for line in cfg_code.splitlines()
                      if "set ek-report-params" in line]
    assert len(fragment_lines) == 2
    for line in fragment_lines:
        fragment = line.split("set ek-report-params", 1)[1]
        for name in re.findall(r"\$\{([^}]+)\}", fragment):
            if name in prebuilt_fragments:
                continue
            assert name.endswith(":uristring"), (line, name)


def test_boot_assets_endpoint(tmp_path, client, auth_headers, monkeypatch):
    conf, tftp = _tree(tmp_path)
    monkeypatch.setattr(config, "DEFAULT_DNSMASQ_CONF", str(conf))
    monkeypatch.setattr(config, "DEFAULT_TFTP_DIR", str(tftp))

    res = client.get("/boot-assets", headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert body["firmware"][0]["file"] == "snponly.efi"
    assert body["menu"]["status"] == "ok"


def test_boot_assets_endpoint_reports_missing_sources(tmp_path, client, auth_headers, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_DNSMASQ_CONF", str(tmp_path / "nope.conf"))
    monkeypatch.setattr(config, "DEFAULT_TFTP_DIR", str(tmp_path))

    res = client.get("/boot-assets", headers=auth_headers)
    assert res.status_code == 404


def _secureboot_tree(tmp_path: Path, *, hash_match: bool = True,
                     ipxe_hash_match: bool = True, with_ca: bool = True,
                     controller_source: str = "dynamic",
                     controller=None, controller_url_host=None,
                     noshell: dict[str, bytes] | None = None) -> tuple:
    pki, certs = tmp_path / "pki", tmp_path / "certs"
    status = boot_pki.ensure_boot_pki(pki, certs, "IP:127.0.0.1")
    sb = tmp_path / "secureboot"
    sb.mkdir(parents=True)
    snponly = b"signed-snponly"
    ipxe = b"signed-ipxe"
    (sb / "snponly-sb.efi").write_bytes(snponly)
    (sb / "ipxe-sb.efi").write_bytes(ipxe)
    manifest = {
        "profile": "secureboot",
        "upstream_commit": "0123456789abcdef",
        "boot_https_port": 4443,
        "controller_source": controller_source,
        "controller": controller,
        "controller_url_host": controller_url_host,
        "artifacts": {
            "snponly": {
                "file": "snponly-sb.efi",
                "sha256": (hashlib.sha256(snponly).hexdigest()
                           if hash_match else "0" * 64),
                "size": len(snponly),
            },
            "ipxe": {
                "file": "ipxe-sb.efi",
                "sha256": (hashlib.sha256(ipxe).hexdigest()
                           if ipxe_hash_match else "0" * 64),
                "size": len(ipxe),
            },
        },
        "signer": "CN=Test Signer",
        "boot_ca_sha256": status["ca_sha256"],
        "built_at": "2026-10-24T00:00:00+00:00",
        "tofu": False,
    }
    if noshell is not None:
        block = {}
        for key, data in noshell.items():
            name = f"{key}-sb-noshell.efi"
            (sb / name).write_bytes(data)
            block[key] = {"file": name, "sha256": hashlib.sha256(data).hexdigest(),
                          "size": len(data)}
        manifest["noshell_artifacts"] = block
    (sb / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return sb, (status["ca_path"] if with_ca else None), manifest


def test_secureboot_status_reports_both_signed_artifacts(tmp_path):
    sb, ca_path, _ = _secureboot_tree(tmp_path)
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=["127.0.0.1"])
    assert data["present"] is True
    assert data["status"] == "ok"
    assert set(data["artifacts"]) == {"snponly", "ipxe"}
    assert data["artifacts"]["snponly"]["file"] == "snponly-sb.efi"
    assert data["artifacts"]["snponly"]["path"] == "/tftp/secureboot/snponly-sb.efi"
    assert data["artifacts"]["snponly"]["sha256"] == hashlib.sha256(b"signed-snponly").hexdigest()
    assert data["artifacts"]["ipxe"]["file"] == "ipxe-sb.efi"
    assert data["artifacts"]["ipxe"]["sha256"] == hashlib.sha256(b"signed-ipxe").hexdigest()
    assert all(item["matches"] for item in data["artifacts"].values())
    assert data["manifest_matches"] is True
    assert data["noshell_matches"] is True
    assert data["noshell_artifacts"] == {}
    assert data["port_matches"] is True
    assert data["boot_https_port"] == 4443
    assert data["boot_ca_present"] is True
    assert data["boot_ca_matches"] is True
    assert data["signer"] == "CN=Test Signer"
    assert data["signer_present"] is True
    assert data["controller_source"] == "dynamic"
    assert data["controller"] is None and data["controller_url_host"] is None
    assert data["controller_matches"] is True
    assert data["declared_boot_ips"] == ["127.0.0.1"]


def test_secureboot_status_requires_manifest_hash_and_ca(tmp_path):
    sb, ca_path, _ = _secureboot_tree(tmp_path / "bad-hash", hash_match=False)
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    assert data["manifest_matches"] is False
    assert data["artifacts"]["snponly"]["matches"] is False
    assert data["status"] == "incomplete"

    sb, ca_path, _ = _secureboot_tree(tmp_path / "bad-ipxe", ipxe_hash_match=False)
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    assert data["manifest_matches"] is False
    assert data["artifacts"]["ipxe"]["matches"] is False
    assert data["status"] == "incomplete"

    sb, ca_path, _ = _secureboot_tree(tmp_path / "no-ca", with_ca=False)
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    assert data["boot_ca_present"] is False
    assert data["status"] == "incomplete"

    sb, ca_path, _ = _secureboot_tree(tmp_path / "other-ca")
    manifest_path = sb / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["boot_ca_sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    assert data["boot_ca_present"] is True
    assert data["boot_ca_matches"] is False
    assert data["status"] == "incomplete"


def test_secureboot_status_requires_matching_boot_port(tmp_path):
    """端口烘在签名镜像里：与部署端口不一致时固件拨错端口，等同于不可用。"""
    sb, ca_path, _ = _secureboot_tree(tmp_path / "port-drift")
    manifest_path = sb / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["boot_https_port"] = 8443
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    assert data["manifest_matches"] is True
    assert data["boot_ca_matches"] is True
    assert data["port_matches"] is False
    assert data["boot_https_port"] == 8443  # 展示固件里内嵌的端口，不是部署端口
    assert data["status"] == "incomplete"

    # manifest 端口写成字符串也要能判定一致（构建脚本以外的人工编辑）
    manifest["boot_https_port"] = "4443"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert boot_assets.secureboot_status(
        sb, ca_path, 4443, declared_boot_ips=[])["status"] == "ok"

    # 端口非法/缺失 → 无法判定，不判 ok
    manifest["boot_https_port"] = "not-a-port"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    assert data["port_matches"] is False
    assert data["boot_https_port"] == 4443
    assert data["status"] == "incomplete"


def test_secureboot_status_requires_signature_and_artifact_set(tmp_path):
    sb, ca_path, manifest = _secureboot_tree(tmp_path / "no-signer")
    manifest_path = sb / "manifest.json"
    manifest["signer"] = ""
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    assert data["signer_present"] is False
    assert data["status"] == "incomplete"

    sb, ca_path, manifest = _secureboot_tree(tmp_path / "missing-ipxe")
    (sb / "ipxe-sb.efi").unlink()
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    assert data["artifacts"]["ipxe"]["present"] is False
    assert data["status"] == "incomplete"

    sb, ca_path, manifest = _secureboot_tree(tmp_path / "legacy-manifest")
    manifest_path = sb / "manifest.json"
    manifest_path.write_text(json.dumps({
        "artifact_sha256": hashlib.sha256(b"signed-snponly").hexdigest(),
        "signer": "CN=Test Signer",
        "built_at": "2026-10-24T00:00:00+00:00",
        "boot_https_port": 4443,
        "boot_ca_sha256": manifest["boot_ca_sha256"],
    }), encoding="utf-8")
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    assert data["manifest_matches"] is False
    assert data["status"] == "incomplete"


def test_secureboot_status_validates_noshell_artifacts(tmp_path):
    sb, ca_path, _ = _secureboot_tree(
        tmp_path / "noshell", noshell={"snponly": b"noshell-signed"})
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    assert data["noshell_matches"] is True
    assert "snponly" in data["noshell_artifacts"]
    assert data["noshell_artifacts"]["snponly"]["matches"] is True
    assert data["status"] == "ok"

    (sb / "snponly-sb-noshell.efi").write_bytes(b"tampered")
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    assert data["noshell_matches"] is False
    assert data["status"] == "incomplete"


@pytest.mark.parametrize("file_value", [None, "", "../snponly-sb.efi", "snponly-sb.efi\n"])
def test_secureboot_status_rejects_invalid_artifact_file_name(tmp_path, file_value):
    sb, ca_path, manifest = _secureboot_tree(tmp_path / "bad-file")
    manifest["artifacts"]["snponly"]["file"] = file_value
    (sb / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    data = boot_assets.secureboot_status(sb, ca_path, 4443, declared_boot_ips=[])
    snponly = data["artifacts"]["snponly"]
    assert snponly["matches"] is False
    assert snponly["present"] is False
    assert snponly["path"] is None
    assert data["manifest_matches"] is False
    assert data["status"] == "incomplete"


def test_secureboot_status_validates_fixed_controller_against_declared_ips(tmp_path):
    sb, ca_path, _ = _secureboot_tree(
        tmp_path / "fixed-ok", controller_source="fixed",
        controller="fd00:80::2", controller_url_host="[fd00:80::2]")
    data = boot_assets.secureboot_status(
        sb, ca_path, 4443, declared_boot_ips=["127.0.0.1", "fd00:80::2"])
    assert data["controller_matches"] is True
    assert data["status"] == "ok"

    sb, ca_path, _ = _secureboot_tree(
        tmp_path / "fixed-other", controller_source="fixed",
        controller="fd00:80::9", controller_url_host="[fd00:80::9]")
    data = boot_assets.secureboot_status(
        sb, ca_path, 4443, declared_boot_ips=["127.0.0.1", "fd00:80::2"])
    assert data["controller_matches"] is False
    assert data["status"] == "incomplete"

    sb, ca_path, _ = _secureboot_tree(
        tmp_path / "fixed-badhost", controller_source="fixed",
        controller="fd00:80::2", controller_url_host="fd00:80::2")
    data = boot_assets.secureboot_status(
        sb, ca_path, 4443, declared_boot_ips=["fd00:80::2"])
    assert data["controller_matches"] is False
    assert data["status"] == "incomplete"

    sb, ca_path, _ = _secureboot_tree(
        tmp_path / "dynamic-with-controller", controller_source="dynamic",
        controller="fd00:80::2", controller_url_host="[fd00:80::2]")
    data = boot_assets.secureboot_status(
        sb, ca_path, 4443, declared_boot_ips=["fd00:80::2"])
    assert data["controller_matches"] is False
    assert data["status"] == "incomplete"


def test_secureboot_status_uses_declared_boot_ips_from_config(tmp_path):
    sb, ca_path, _ = _secureboot_tree(
        tmp_path / "fixed-config", controller_source="fixed",
        controller="fd00:80::2", controller_url_host="[fd00:80::2]")
    data = boot_assets.secureboot_status(sb, ca_path, 4443)
    assert data["declared_boot_ips"] == ["127.0.0.1"]
    assert data["controller_matches"] is False
    assert data["status"] == "incomplete"


def test_secureboot_status_missing_artifact(tmp_path):
    data = boot_assets.secureboot_status(
        tmp_path / "absent", None, 4443, declared_boot_ips=[])
    assert data["present"] is False
    assert data["status"] == "missing"
    assert data["manifest_present"] is False
    assert data["manifest_matches"] is False
    assert data["controller_matches"] is False
    assert data["boot_https_port"] == 4443
    assert data["boot_ca_present"] is False
    assert data["boot_ca_sha256"] is None
    assert data["artifacts"] == {
        "snponly": {
            "file": "snponly-sb.efi", "path": "/tftp/secureboot/snponly-sb.efi",
            "present": False, "sha256": None, "size": None,
            "sha256_matches": False, "size_matches": False, "matches": False,
        },
        "ipxe": {
            "file": "ipxe-sb.efi", "path": "/tftp/secureboot/ipxe-sb.efi",
            "present": False, "sha256": None, "size": None,
            "sha256_matches": False, "size_matches": False, "matches": False,
        },
    }


def test_inventory_defaults_secureboot_to_tftp_subdir(tmp_path):
    conf, tftp = _tree(tmp_path)
    (tftp / "secureboot").mkdir()
    data = boot_assets.inventory(conf, tftp)
    assert data["secureboot"]["present"] is False
    assert data["secureboot"]["status"] == "missing"


def test_inventory_ipv6_only_parses_firmware_and_stage2_without_ipv4_assets(tmp_path):
    """IPv6-only：无 dhcp-boot/boot.ipxe 也能从 option 59 与 tftp cfg 解析固件与菜单。"""
    tftp = tmp_path / "tftp"
    tftp.mkdir()
    (tftp / "snponly.efi").write_bytes(FIRMWARE)
    (tftp / "ipxe.efi").write_bytes(FIRMWARE)
    (tftp / "boot.ipxe.cfg").write_text(BOOT_CFG, encoding="utf-8")
    (tftp / "menu.ipxe").write_text(MENU, encoding="utf-8")
    conf = tmp_path / "dnsmasq.conf"
    conf.write_text(
        "enable-ra\n"
        "dhcp-range=fd00:80::50,fd00:80::100,64,12h\n"
        "dhcp-option=option6:dns-server,[fd00:80::53]\n"
        "dhcp-userclass=set:ipxe,iPXE\n"
        "dhcp-option=tag:!ipxe,tag:!full,option6:bootfile-url,tftp://[fd00:80::2]/snponly.efi\n"
        "dhcp-option=tag:!ipxe,tag:full,option6:bootfile-url,tftp://[fd00:80::2]/ipxe.efi\n"
        "dhcp-option=tag:ipxe,option6:bootfile-url,https://[fd00:80::2]:443/boot/ipxe\n",
        encoding="utf-8",
    )
    data = boot_assets.inventory(conf, tftp)
    by_file = {item["file"]: item for item in data["firmware"]}
    assert set(by_file) == {"snponly.efi", "ipxe.efi"}
    assert by_file["snponly.efi"]["tag"] == "default"
    assert by_file["snponly.efi"]["status"] == "ok"
    assert by_file["ipxe.efi"]["tag"] == "full"
    assert by_file["ipxe.efi"]["label"] == "UEFI (all drivers)"
    assert by_file["ipxe.efi"]["status"] == "ok"
    # boot.ipxe 未提供也不阻断：cfg 与菜单直接由 /boot/ipxe 契约解析
    assert {item["file"] for item in data["stage2"]} == {"boot.ipxe.cfg", "menu.ipxe"}
    assert all(item["status"] == "ok" for item in data["stage2"])
    assert data["menu"]["status"] == "ok"
    assert data["ipv6"]["bootfile_urls"] == [
        {"tags": ["!ipxe", "!full"], "url": "tftp://[fd00:80::2]/snponly.efi"},
        {"tags": ["!ipxe", "full"], "url": "tftp://[fd00:80::2]/ipxe.efi"},
        {"tags": ["ipxe"], "url": "https://[fd00:80::2]:443/boot/ipxe"},
    ]
