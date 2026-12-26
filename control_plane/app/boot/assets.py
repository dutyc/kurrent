"""引导链资产状态：UEFI 固件、引导脚本链与菜单是否可用。

只回答状态，不展开菜单项：固件是否就位且具备 boot.ipxe 依赖的命令、脚本链是否齐全、
菜单是否可解析。工具菜单（Memtest/WinPE）不属于 NVMe-oF 主路径，不检查。

固件能力按二进制中的命令/配置字符串判定——文件存在但缺 TPM 身份命令的 stock iPXE
同样无法完成设备认证，不能只看文件是否存在。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import time
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from ..core.models import MENU_ITEM_OPTIONS

_DNSMASQ_VALUE = r'(?:"([^"]*)"|([^,\s]+))'
_DNSMASQ_BOOT_RE = re.compile(rf"^dhcp-boot=tag:([A-Za-z0-9_-]+),{_DNSMASQ_VALUE}")
_DNSMASQ_BOOTFILE6_RE = re.compile(
    rf"^dhcp-option=((?:tag:[^,\s]+,\s*)*)option6:bootfile-url,{_DNSMASQ_VALUE}")
_VERSION_RE = re.compile(rb"\b\d+\.\d+\.\d+\+?(?: \(g[0-9a-f]+\))?")
_HTTPS_TFTP_RE = re.compile(r"^https?://[^/]+/tftp/(.+)$")
_IPXE_BOOT_ENDPOINT_RE = re.compile(r"^https?://[^/]+/boot/ipxe/?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ARTIFACT_ENTRY_FIELDS = ("file", "sha256", "size")

_FIRMWARE_TAGS = (("efi64", "UEFI"), ("full", "UEFI (all drivers)"))
_STAGE2_TAG = "ipxe"
_IPV6_FIRMWARE_TAGS = {
    "snponly.efi": ("default", "UEFI"),
    "ipxe.efi": ("full", "UEFI (all drivers)"),
}
_SECUREBOOT_REQUIRED_ARTIFACTS = ("snponly", "ipxe")
_FIRMWARE_MARKERS = {
    "https": ("HTTPS boot", b"HTTPS"),
    "nvs": ("NVS persistence", b"efi_nvs"),
    "akgen": ("TPM AK provisioning", b"Usage: akgen"),
    "akpub": ("AK public key export", b"Usage: akpub"),
    "quote": ("PCR quote", b"Usage: quote"),
    "sbenroll": ("Secure Boot key enrollment", b"Usage: sbenroll"),
    "tofu": ("TOFU pinning", b"Trusted server certificate fingerprint (TOFU)"),
}
_HOST_ROOT = "tftp"


def _strip_comment(line: str) -> str:
    """去掉引号外的 # 注释；引号内的 # 属于取值内容。"""
    quote = ""
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = ""
        elif char in ("'", '"'):
            quote = char
        elif char == "#":
            return line[:index].strip()
    return line.strip()


def _dnsmasq_value(match: re.Match[str]) -> str:
    quoted, plain = match.group(2), match.group(3)
    value = quoted if quoted is not None else plain
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1]
    return value


def _dnsmasq_boots(text: str) -> dict[str, str]:
    boots: dict[str, str] = {}
    for raw in text.splitlines():
        match = _DNSMASQ_BOOT_RE.match(_strip_comment(raw))
        value = _dnsmasq_value(match) if match else ""
        if value:
            boots.setdefault(match.group(1), value)
    return boots


def _dnsmasq_ipv6_bootfile_urls(text: str) -> list[dict]:
    """解析 DHCPv6 option 59 声明（多 tag 变体与未打标签行），按配置行序返回。"""
    urls: list[dict] = []
    for raw in text.splitlines():
        match = _DNSMASQ_BOOTFILE6_RE.match(_strip_comment(raw))
        value = _dnsmasq_value(match) if match else ""
        if not value:
            continue
        tags = [part.strip()[len("tag:"):]
                for part in (match.group(1) or "").split(",") if part.strip()]
        urls.append({"tags": tags, "url": value})
    return urls


def _tftp_bootfile_name(url: str) -> str | None:
    """从 tftp:// URL 提取引导文件名；非 tftp 或路径非法返回 None。"""
    if not url.startswith("tftp://"):
        return None
    _, _, rest = url.partition("://")
    if "/" not in rest:
        return None
    path = rest.split("/", 1)[1]
    if not path or "/" in path or path in (".", ".."):
        return None
    return path


def _ipv6_ipxe_declared(urls: list[dict]) -> bool:
    return any(_IPXE_BOOT_ENDPOINT_RE.match(entry["url"]) for entry in urls)


def _ipxe_logical_lines(text: str) -> list[str]:
    """把 iPXE 脚本合成逻辑行：行尾反斜杠续行，跳过空行与注释行。"""
    lines: list[str] = []
    pending = ""
    for raw in text.splitlines():
        line = _strip_comment(raw)
        if not line:
            continue
        if line.endswith("\\"):
            pending = f"{pending} {line[:-1].rstrip()}".strip()
            continue
        combined = f"{pending} {line}".strip()
        pending = ""
        if combined:
            lines.append(combined)
    if pending:
        lines.append(pending)
    return lines


def _ipxe_tokens(line: str) -> list[str]:
    """引号感知分词：&&、||、; 作为独立分隔 token，${...} 原样保留。"""
    tokens: list[str] = []
    buf: list[str] = []
    started = False
    quote = ""
    index = 0
    while index < len(line):
        char = line[index]
        if quote:
            if char == quote:
                quote = ""
            elif char == "$" and line.startswith("${", index):
                end = line.find("}", index + 2)
                if end != -1:
                    buf.append(line[index:end + 1])
                    index = end + 1
                    continue
                buf.append(char)
            else:
                buf.append(char)
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            started = True
            index += 1
            continue
        if char == "$" and line.startswith("${", index):
            end = line.find("}", index + 2)
            if end != -1:
                buf.append(line[index:end + 1])
                started = True
                index = end + 1
                continue
        if char.isspace():
            if started:
                tokens.append("".join(buf))
                buf = []
                started = False
            index += 1
            continue
        if line.startswith("&&", index) or line.startswith("||", index):
            if started:
                tokens.append("".join(buf))
                buf = []
                started = False
            tokens.append(line[index:index + 2])
            index += 2
            continue
        if char == ";":
            if started:
                tokens.append("".join(buf))
                buf = []
                started = False
            tokens.append(";")
            index += 1
            continue
        buf.append(char)
        started = True
        index += 1
    if started:
        tokens.append("".join(buf))
    return tokens


def _ipxe_commands(text: str) -> list[list[str]]:
    """按 &&、||、; 与续行把脚本切成命令段，每段为 token 列表。"""
    commands: list[list[str]] = []
    for line in _ipxe_logical_lines(text):
        current: list[str] = []
        for token in _ipxe_tokens(line):
            if token in ("&&", "||", ";"):
                if current:
                    commands.append(current)
                    current = []
                continue
            current.append(token)
        if current:
            commands.append(current)
    return commands


def _inside(root: Path, target: Path) -> bool:
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def _record(root: Path, rel: str) -> dict:
    path = f"/tftp/{rel}"
    host_path = f"{_HOST_ROOT}/{rel}"
    resolved_root = root.resolve()
    target = (root / rel).resolve()
    if not rel or not _inside(resolved_root, target):
        return {"path": path, "host_path": host_path, "status": "rejected"}
    if not target.exists():
        return {"path": path, "host_path": host_path, "status": "missing"}
    if target.is_dir():
        return {"path": path, "host_path": host_path, "status": "rejected"}
    stat = target.stat()
    return {
        "path": path,
        "host_path": host_path,
        "status": "ok" if stat.st_size > 0 else "empty",
        "size": stat.st_size,
        "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
    }


def _read_inside(root: Path, rel: str | None) -> str | None:
    """只读 tftp 根内的文本；引导脚本与菜单地址来自配置文件，不可信。"""
    if not rel:
        return None
    target = (root / rel).resolve()
    if not _inside(root.resolve(), target) or not target.is_file():
        return None
    try:
        return target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _firmware_meta(path: Path) -> dict:
    try:
        data = path.read_bytes()
    except OSError:
        return {"version": None, "capabilities": []}
    match = _VERSION_RE.search(data)
    return {
        "version": match.group(0).decode("ascii") if match else None,
        "capabilities": [
            {"id": key, "label": label, "present": marker in data}
            for key, (label, marker) in _FIRMWARE_MARKERS.items()
        ],
    }


def _local_rel(url: str | None) -> str | None:
    """把脚本里的配置/菜单地址映射回 tftp 根内的相对路径。

    支持 HTTPS 绝对地址、${https-url}tftp/ 前缀、/tftp/ 根路径与旧的 tftp:// 形式；
    地址不在 /tftp/ 下时返回 None（无法从本地判定，也不去读）。
    """
    if not url:
        return None
    value = url.strip().rstrip("\\")
    if not value:
        return None
    if value.startswith("${https-url}tftp/"):
        return value[len("${https-url}tftp/"):] or None
    if value.startswith("tftp://"):
        _, _, rest = value.partition("://")
        rel = rest.split("/", 1)[1] if "/" in rest else ""
        return rel or None
    match = _HTTPS_TFTP_RE.match(value)
    if match:
        return match.group(1) or None
    if value.startswith("/"):
        if not value.startswith("/tftp/"):
            return None
        rel = value[len("/tftp/"):]
        return rel if rel and not rel.startswith("/") else None
    if "://" in value:
        return None
    return value


def _find_cfg_name(boot_text: str) -> str | None:
    for command in _ipxe_commands(boot_text):
        if not command or command[0] != "chain":
            continue
        for arg in command[1:]:
            if arg.startswith("--"):
                continue
            value = arg.rstrip("\\")
            if not value.endswith(".cfg"):
                continue
            rel = _local_rel(value)
            if rel:
                return rel
    return None


def _find_set_value(text: str, name: str) -> str | None:
    """取脚本里 name 的最后一条有效 set 赋值（含条件命令里的 set）。"""
    value: str | None = None
    for command in _ipxe_commands(text):
        if len(command) < 3 or command[0] != "set" or command[1] != name:
            continue
        candidate = " ".join(command[2:]).strip()
        if candidate:
            value = candidate
    return value


def _menu_status(text: str) -> dict:
    menus = 0
    items = 0
    for raw in text.splitlines():
        line = _strip_comment(raw)
        if line.startswith("menu "):
            menus += 1
            continue
        if not line.startswith("item"):
            continue
        parts = line[4:].split()
        if not parts or "--gap" in parts:
            continue
        while parts and parts[0].startswith("--"):
            flag = parts.pop(0)
            if flag == "--key" and parts:
                parts.pop(0)
        if parts:
            items += 1
    return {
        "status": "ok" if menus and items else "unavailable",
        "items": items,
    }


def _firmware_record(tftp: Path, declared: str, tag: str, label: str) -> dict:
    record = _record(tftp, declared)
    record.update({"mode": "uefi", "label": label, "file": declared, "tag": tag})
    if record["status"] == "ok":
        record.update(_firmware_meta((tftp / declared).resolve()))
        if any(not cap["present"] for cap in record["capabilities"]):
            record["status"] = "incomplete"
    return record


def inventory(dnsmasq_conf: str | Path, tftp_dir: str | Path, *,
              secureboot_dir: str | Path | None = None,
              boot_ca_path: str | Path | None = None,
              boot_https_port: int = 4443,
              declared_boot_ips=None) -> dict:
    conf = Path(dnsmasq_conf).read_text(encoding="utf-8")
    tftp = Path(tftp_dir)
    boots = _dnsmasq_boots(conf)
    ipv6_urls = _dnsmasq_ipv6_bootfile_urls(conf)

    firmware = []
    seen_files: set[str] = set()

    def add_firmware(declared: str, tag: str, label: str) -> None:
        if not declared or declared in seen_files:
            return
        seen_files.add(declared)
        firmware.append(_firmware_record(tftp, declared, tag, label))

    for tag, label in _FIRMWARE_TAGS:
        add_firmware(boots.get(tag), tag, label)
    for entry in ipv6_urls:
        filename = _tftp_bootfile_name(entry["url"])
        if not filename or not filename.endswith(".efi"):
            continue
        tag, label = _IPV6_FIRMWARE_TAGS.get(filename, ("ipv6", "UEFI"))
        add_firmware(filename, tag, label)

    boot_script = boots.get(_STAGE2_TAG)
    if boot_script:
        boot_text = _read_inside(tftp, boot_script) or ""
        cfg_name = _find_cfg_name(boot_text)
    else:
        cfg_name = "boot.ipxe.cfg" if _ipv6_ipxe_declared(ipv6_urls) else None
    cfg_text = _read_inside(tftp, cfg_name) or ""
    menu_url = _find_set_value(cfg_text, "menu-url")
    menu_rel = _local_rel(menu_url)
    menu_text = _read_inside(tftp, menu_rel) or ""

    stage2 = []
    for name in [boot_script] if boot_script else []:
        record = _record(tftp, name)
        record["file"] = name
        stage2.append(record)
    for name in (cfg_name, menu_rel):
        if not name:
            continue
        record = _record(tftp, name)
        record["file"] = name
        stage2.append(record)

    menu = _menu_status(menu_text) if menu_text else {"status": "unavailable", "items": 0}
    menu["options"] = [dict(option) for option in MENU_ITEM_OPTIONS]
    return {
        "firmware": firmware,
        "stage2": stage2,
        "menu": menu,
        "ipv6": {"bootfile_urls": ipv6_urls},
        "secureboot": secureboot_status(
            secureboot_dir if secureboot_dir is not None else tftp / "secureboot",
            boot_ca_path,
            boot_https_port,
            declared_boot_ips=declared_boot_ips,
        ),
    }


def _sha256_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _boot_ca_sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    try:
        cert = x509.load_pem_x509_certificate(raw)
    except ValueError:
        try:
            cert = x509.load_der_x509_certificate(raw)
        except ValueError:
            return None
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def _as_port(value) -> int | None:
    """manifest 里的端口可能是字符串或非法值；无法判定即 None，不猜。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value.isascii() or not value.isdigit():
            return None
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 0 < port <= 65535 else None


def _declared_boot_ips() -> set[str]:
    """当前声明的引导地址：ipv6.bootServerIp 与生效服务器证书 IP SAN。"""
    from ..core import config as core_config
    from ..core.config_schema import effective_cert_san, parse_san_entries

    cfg = core_config.CONFIG
    ips: set[str] = set()
    ipv6 = cfg.spec.networking.ipv6
    if ipv6 is not None:
        ips.add(str(ipaddress.ip_address(ipv6.boot_server_ip)))
    for kind, value in parse_san_entries(effective_cert_san(cfg)):
        if kind == "IP":
            ips.add(str(ipaddress.ip_address(value)))
    return ips


def _normalize_ip_set(values) -> set[str]:
    result: set[str] = set()
    for value in values or ():
        try:
            addr = ipaddress.ip_address(str(value))
        except ValueError:
            continue
        if addr.version == 6 and addr.ipv4_mapped is not None:
            continue
        result.add(str(addr))
    return result


def _safe_artifact_name(value) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    if value in (".", "..") or "/" in value or "\\" in value:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        return None
    return value


def _artifact_record(directory: Path, raw, fallback: str) -> dict:
    raw_file = raw.get("file") if isinstance(raw, dict) else None
    if isinstance(raw, dict):
        safe_name = _safe_artifact_name(raw_file)
    else:
        safe_name = _safe_artifact_name(fallback)
    display_name = raw_file if isinstance(raw_file, str) and raw_file else fallback
    expected_sha = None
    expected_size = None
    schema_valid = (
        isinstance(raw, dict)
        and set(raw) == set(_ARTIFACT_ENTRY_FIELDS)
        and safe_name is not None
        and isinstance(raw.get("sha256"), str)
        and bool(_SHA256_RE.fullmatch(raw["sha256"].lower()))
        and isinstance(raw.get("size"), int)
        and not isinstance(raw.get("size"), bool)
        and raw["size"] >= 0
    )
    if schema_valid:
        expected_sha = raw["sha256"].lower()
        expected_size = raw["size"]
    present = False
    actual_sha = None
    actual_size = None
    path = None
    if safe_name is not None:
        target = directory / safe_name
        resolved_root = directory.resolve()
        resolved_target = target.resolve()
        path = f"/tftp/secureboot/{safe_name}"
        if _inside(resolved_root, resolved_target) and target.is_file():
            present = True
            actual_sha = _sha256_file(target)
            actual_size = target.stat().st_size
    sha_matches = bool(schema_valid and present and actual_sha == expected_sha)
    size_matches = bool(schema_valid and present and actual_size == expected_size)
    return {
        "file": display_name,
        "path": path,
        "present": present,
        "sha256": actual_sha,
        "size": actual_size,
        "sha256_matches": sha_matches,
        "size_matches": size_matches,
        "matches": bool(schema_valid and present and sha_matches and size_matches),
    }


_MANIFEST_REQUIRED_KEYS = {
    "profile", "upstream_commit", "boot_https_port", "controller_source",
    "controller", "controller_url_host", "artifacts", "signer",
    "boot_ca_sha256", "built_at", "tofu",
}
_MANIFEST_OPTIONAL_KEYS = {"noshell_artifacts"}
_MANIFEST_ALLOWED_KEYS = _MANIFEST_REQUIRED_KEYS | _MANIFEST_OPTIONAL_KEYS


def _manifest_controller(controller_source, raw_controller, raw_host,
                         declared_ips: set[str]) -> tuple[bool, str | None, str | None]:
    controller = raw_controller if isinstance(raw_controller, str) else None
    url_host = raw_host if isinstance(raw_host, str) else None
    if controller_source == "dynamic":
        return (raw_controller is None and raw_host is None), controller, url_host
    if controller_source != "fixed":
        return False, controller, url_host
    if not isinstance(raw_controller, str) or not isinstance(raw_host, str):
        return False, controller, url_host
    try:
        from ..core.netaddr import ensure_address_not_reserved, parse_bare_ip

        addr = parse_bare_ip(raw_controller, field="manifest controller")
        ensure_address_not_reserved(addr, field="manifest controller", value=raw_controller)
    except ValueError:
        return False, controller, url_host
    normalized = str(addr)
    if raw_controller != normalized:
        return False, controller, url_host
    expected_host = f"[{normalized}]" if addr.version == 6 else normalized
    if raw_host != expected_host:
        return False, controller, url_host
    return normalized in declared_ips, controller, url_host


def secureboot_status(
    secureboot_dir: str | Path,
    boot_ca_path: str | Path | None = None,
    configured_port: int = 4443,
    *,
    declared_boot_ips=None,
) -> dict:
    """可选 Secure Boot 产物状态：双签名镜像 + manifest v2 + CA + 端口 + 控制器。"""
    directory = Path(secureboot_dir)
    manifest_path = directory / "manifest.json"
    ca_path = Path(boot_ca_path) if boot_ca_path else None
    ca_sha256 = _boot_ca_sha256(ca_path)
    declared_ips = (_normalize_ip_set(declared_boot_ips) if declared_boot_ips is not None
                    else _declared_boot_ips())

    manifest = None
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            manifest = loaded

    artifacts_block = manifest.get("artifacts") if isinstance(manifest, dict) else None
    artifact_inputs = artifacts_block if isinstance(artifacts_block, dict) else {}
    artifacts = {
        key: _artifact_record(directory, artifact_inputs.get(key), f"{key}-sb.efi")
        for key in _SECUREBOOT_REQUIRED_ARTIFACTS
    }
    noshell_block = manifest.get("noshell_artifacts") if isinstance(manifest, dict) else None
    noshell_inputs = noshell_block if isinstance(noshell_block, dict) else {}
    noshell_artifacts = {
        key: _artifact_record(directory, value, f"{key}-sb-noshell.efi")
        for key, value in noshell_inputs.items()
        if key in _SECUREBOOT_REQUIRED_ARTIFACTS
    }

    present = manifest_path.is_file() or any(item["present"] for item in artifacts.values())
    record = {
        "present": present,
        "status": "missing",
        "manifest_present": manifest_path.is_file(),
        "manifest_matches": False,
        "noshell_matches": False,
        "signer": None,
        "signer_present": False,
        "built_at": None,
        "upstream_commit": None,
        "tofu": None,
        "boot_https_port": configured_port,
        "port_matches": False,
        "boot_ca_present": ca_sha256 is not None,
        "boot_ca_sha256": ca_sha256,
        "boot_ca_matches": False,
        "controller_source": None,
        "controller": None,
        "controller_url_host": None,
        "controller_matches": False,
        "declared_boot_ips": sorted(declared_ips),
        "artifacts": artifacts,
        "noshell_artifacts": noshell_artifacts,
    }
    if not present:
        return record

    if isinstance(manifest, dict):
        keys_ok = (
            _MANIFEST_REQUIRED_KEYS <= set(manifest) <= _MANIFEST_ALLOWED_KEYS
        )
        profile_ok = manifest.get("profile") == "secureboot"
        upstream = manifest.get("upstream_commit")
        built_at = manifest.get("built_at")
        metadata_ok = (
            isinstance(upstream, str) and bool(upstream.strip())
            and isinstance(built_at, str) and bool(built_at.strip())
            and isinstance(manifest.get("tofu"), bool)
        )
        artifacts_shape_ok = (
            isinstance(artifacts_block, dict)
            and set(artifacts_block) == set(_SECUREBOOT_REQUIRED_ARTIFACTS)
        )
        noshell_shape_ok = (
            "noshell_artifacts" not in manifest
            or (
                isinstance(noshell_block, dict)
                and set(noshell_block) <= set(_SECUREBOOT_REQUIRED_ARTIFACTS)
            )
        )
        record["upstream_commit"] = upstream if isinstance(upstream, str) else None
        record["built_at"] = built_at if isinstance(built_at, str) else None
        record["tofu"] = manifest.get("tofu") if isinstance(manifest.get("tofu"), bool) else None
        signer = manifest.get("signer")
        record["signer"] = signer if isinstance(signer, str) and signer.strip() else None
        record["signer_present"] = bool(record["signer"])

        manifest_ca = manifest.get("boot_ca_sha256")
        manifest_ca_valid = isinstance(manifest_ca, str) and bool(_SHA256_RE.fullmatch(manifest_ca.lower()))
        record["boot_ca_matches"] = bool(
            manifest_ca_valid and ca_sha256 and manifest_ca.lower() == ca_sha256.lower()
        )
        manifest_port = _as_port(manifest.get("boot_https_port"))
        record["boot_https_port"] = manifest_port or configured_port
        record["port_matches"] = manifest_port is not None and manifest_port == configured_port

        controller_source = manifest.get("controller_source")
        record["controller_source"] = controller_source if isinstance(controller_source, str) else None
        controller_ok, controller, url_host = _manifest_controller(
            controller_source, manifest.get("controller"),
            manifest.get("controller_url_host"), declared_ips)
        record["controller"] = controller
        record["controller_url_host"] = url_host
        record["controller_matches"] = controller_ok

        shape_ok = keys_ok and profile_ok and metadata_ok and artifacts_shape_ok and noshell_shape_ok
        record["manifest_matches"] = bool(
            shape_ok
            and all(item["matches"] for item in artifacts.values())
        )
        record["noshell_matches"] = bool(
            shape_ok and all(item["matches"] for item in noshell_artifacts.values())
        )
    record["status"] = (
        "ok"
        if record["manifest_matches"]
        and record["noshell_matches"]
        and record["signer_present"]
        and record["port_matches"]
        and record["boot_ca_present"] and record["boot_ca_matches"]
        and record["controller_matches"]
        else "incomplete"
    )
    return record
