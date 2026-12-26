"""引导链端点（不鉴权）：healthz / boot/phase / boot/ipxe / boot-vars / devices/report /
devices/enroll-report / devices/challenge 及注入投影逻辑。"""

import ipaddress
import logging
from typing import Any

from fastapi import HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

from ..auth import audit
from ..core import ratelimit
from ..core import runtime_status
from ..core.models import MENU_ITEMS
from ..auth.principal import PrincipalRouter, principal

from ..boot.dnsmasq import DnsmasqHosts
from ..core import config as core_config
from ..core.config import settings
from ..core.netaddr import parse_bare_ip, reserved_reason
from ..core.ops import record
from ..fleet.registry import registry as agents
from ..storage import credentials as credentials_repo
from ..storage.tx import tx
from ..storage import devices as devices_repo
from ..storage import settings as settings_repo
from ..storage import workers as workers_repo
from ..trust.trust import PLATFORM_ENROLLED_KEY, admission_allowed, compute_tpm_fingerprint, device_for_boot, issue_nonce, parse_ak_name, parse_ak_public, parse_fingerprint, verify_attestation, window_open
from ..core.utils import canonical_hostname, clean_str, client_host, client_source, default_disk_for, normalize_boot_mac, now_iso, parse_uint
from ..fleet.credentials import _base_nqn_from_target, _host_nqn_for

router = PrincipalRouter()
log = logging.getLogger("control-plane")
dnsmasq = DnsmasqHosts(settings.dnsmasq_hosts_file)


@router.get("/healthz")
@principal("anonymous")
def healthz():
    """进程存活 + 声明派生自检：启动期派生失败返回 503（详情只在已认证 GET /config）。"""
    if runtime_status.errors():
        return JSONResponse(status_code=503, content={"status": "degraded"})
    return {"status": "ok"}


def _enforce_rate(scope: str, request: Request, route: str = "") -> None:
    """匿名引导端点限速：超限 429 + 告警；按来源 IP（见 ratelimit 模块）。"""
    source = client_source(request)
    retry = ratelimit.check(scope, source)
    if retry is None:
        return
    audit.alarm("boot_rate_limited", severity="medium",
                detail=f"{scope} from {source}", route=route or f"/devices/{scope}",
                client_ip=source)
    raise HTTPException(status_code=429, detail="too many requests",
                        headers={"Retry-After": str(int(retry))})


@router.get("/boot/phase")
@principal("anonymous")
def boot_phase(request: Request):
    """平台密钥注册阶段脚本（不鉴权、限速）：部署注册窗口开启时下发 sbenroll，
    关闭时返回空脚本（#!ipxe 空体）继续引导。

    脚本不含重启：是否重启由 /devices/enroll-report 的返回决定，只有首次注册成功
    才重启（重启后固件验签进入生产），已注册设备继续引导，避免窗口期重复重启。
    """
    _enforce_rate("boot_phase", request, route="/boot/phase")
    if not window_open():
        return Response("#!ipxe\n", media_type="text/plain")
    script = (
        "#!ipxe\n"
        "sbenroll\n"
        "chain --autofree ${https-url}devices/enroll-report"
        "?mac=${netX/mac}&result=${sbenroll-result} ||\n"
    )
    return Response(script, media_type="text/plain")


@router.get("/boot/ipxe")
@principal("anonymous")
def boot_ipxe(request: Request):
    """IPv6 首跳引导脚本（不鉴权、限速）：地址与端口只来自声明与 KURRENT_HTTPS_PORT。

    由 DHCPv6 option 59 下发给 iPXE 用户类；预置 controller_ip（裸 IPv6）、
    https-port 与 https-url（[addr] 形式）后直接 chain boot.ipxe.cfg，不经过 TFTP
    的 boot.ipxe 指针。未配置 spec.networking.ipv6（含 bootServerIp）时返回 404。
    """
    _enforce_rate("boot_ipxe", request, route="/boot/ipxe")
    ipv6 = core_config.CONFIG.spec.networking.ipv6
    if ipv6 is None:
        raise HTTPException(404, "ipv6 boot is not configured")
    addr = _parse_ip_literal(getattr(ipv6, "boot_server_ip", None))
    if (addr is None or addr.version != 6
            or reserved_reason(addr) is not None):
        log.warning("boot: invalid ipv6.bootServerIp; refusing /boot/ipxe script")
        raise HTTPException(404, "ipv6 boot is not configured")
    port = settings.https_port
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        port = 443
    script = (
        "#!ipxe\n"
        f"set controller_ip {addr}\n"
        f"set https-port {port}\n"
        f"set https-url https://[{addr}]:{port}/\n"
        "chain --autofree ${https-url}tftp/boot.ipxe.cfg ||\n"
        "isset ${menu-url} && chain --replace --autofree ${menu-url} ||\n"
    )
    return Response(script, media_type="text/plain")


@router.get("/boot-vars")
@principal("anonymous")
def boot_vars(
    request: Request,
    mac: str | None = None,
    hostname: str | None = None,
    nonce: str | None = None,
    quote: str | None = None,
    quote_sig: str | None = None,
    attestation: str | None = None,
    output_format: str = Query("ipxe", alias="format"),
):
    _enforce_rate("boot_vars", request, route="/boot-vars")
    if output_format not in {"ipxe", "json"}:
        raise HTTPException(400, "format must be ipxe or json")
    payload = _boot_vars_payload(mac=mac, hostname=hostname, nonce=nonce,
                                 quote=quote, quote_sig=quote_sig,
                                 attestation=attestation)
    if output_format == "json":
        return JSONResponse(_boot_vars_json(payload))
    return Response(_boot_vars_ipxe(payload), media_type="text/plain")


@router.get("/devices/report")
@principal("anonymous")
def device_report(
    request: Request,
    mac: str,
    uuid: str | None = Query(None),
    manufacturer: str | None = Query(None),
    product: str | None = Query(None),
    serial: str | None = Query(None),
    cpumodel: str | None = Query(None),
    mem_total: str | None = Query(None, alias="mem-total"),
    mem_type: str | None = Query(None, alias="mem-type"),
    mem_speed: str | None = Query(None, alias="mem-speed"),
    chip: str | None = Query(None),
    busid: str | None = Query(None),
    ak_public: str | None = Query(None),
    ak_name: str | None = Query(None),
    ak_type: str | None = Query(None),
    ek_public_fingerprint: str | None = Query(None),
    ek_cert_fingerprint: str | None = Query(None),
    sb: str | None = Query(None),
):
    """iPXE 设备信息上报（不鉴权）：11 字段指纹 + TPM AK 身份（ak_public/ak_name/ak_type）、
    EK 公钥指纹（ek_public_fingerprint）与可选 EK 证书指纹（ek_cert_fingerprint）、
    Secure Boot 状态（sb=1/0），宽松解析，更新指纹 + last_seen。
    注册只在部署注册窗口期：未知 MAC 仅在窗口开启、额度未用尽、AK 有效、指纹完整且
    sb=1 时入池；存量设备窗口期内带 AK 与指纹上报 = 身份认领（不占放行额度）；
    首次认领时固定 tpm_fingerprint，之后指纹/证书指纹变化拒绝且不覆盖。
    返回空响应（chain 无脚本副作用）。"""
    _enforce_rate("report", request)
    normalized = normalize_boot_mac(mac)
    if not normalized:
        return Response("#!ipxe\n", media_type="text/plain", status_code=200)  # 非法 MAC 忽略，不阻断引导
    fingerprint = {k: v for k, v in {
        "manufacturer": clean_str(manufacturer),
        "product": clean_str(product),
        "serial": clean_str(serial),
        "cpumodel": clean_str(cpumodel),
        "mem_total": parse_uint(mem_total),
        "mem_type": clean_str(mem_type),
        "mem_speed": parse_uint(mem_speed),
        "chip": clean_str(chip),
        "busid": clean_str(busid),
    }.items() if v is not None}
    now = now_iso()
    ak_type_norm = clean_str(ak_type)
    ak_hex = parse_ak_public(ak_public, ak_type_norm)
    ak_name_hex = parse_ak_name(ak_name)
    ek_pub_fp, ek_pub_ok = parse_fingerprint(ek_public_fingerprint)
    ek_cert_fp, ek_cert_ok = parse_fingerprint(ek_cert_fingerprint)
    fingerprint_error = None
    if not ek_pub_ok or not ek_cert_ok:
        fingerprint_error = "invalid_tpm_fingerprint"
    identity = None
    if ak_hex and ak_name_hex:
        identity = {
            "kind": "tpm_ak",
            "ak_public": ak_hex,
            "ak_name": ak_name_hex,
            "ak_type": ak_type_norm,
        }
    tpm_fingerprint = None
    identity_full = None
    if identity and ek_pub_fp:
        tpm_fingerprint = compute_tpm_fingerprint(ek_pub_fp, ak_hex, ak_name_hex)
        identity_full = {
            **identity,
            "ek_public_fingerprint": ek_pub_fp,
            "tpm_fingerprint": tpm_fingerprint,
            "fingerprint_pinned_at": now,
        }
        if ek_cert_fp:
            identity_full["ek_cert_fingerprint"] = ek_cert_fp
    sb_ok = clean_str(sb) == "1"
    window_open_ = window_open()  # AK 认领条件：只看窗口期，不看额度
    updated = False
    claimed = False
    with tx() as conn:
        devs = devices_repo.load(conn)
        existing = devs.get(normalized)
        if existing:
            if existing.get("state") == "revoked":
                return Response("#!ipxe\n", media_type="text/plain", status_code=200)  # 吊销设备不更新、不复活
            existing.setdefault("fingerprint", {}).update(fingerprint)
            # 无鉴权上报只能补空：已有 UUID 是绑定比对依据，不允许被自报值覆盖
            clean_uuid = clean_str(uuid)
            if clean_uuid and not existing.get("uuid"):
                existing["uuid"] = clean_uuid
            existing["last_seen"] = now
            existing_identity = existing.get("identity") or {}
            old_ak = existing_identity.get("ak_public")
            old_ak_name = existing_identity.get("ak_name")
            old_fp = existing_identity.get("tpm_fingerprint")
            old_ek_pub = existing_identity.get("ek_public_fingerprint")
            old_ek_cert = existing_identity.get("ek_cert_fingerprint")
            if identity and old_ak:
                # 已固定身份的再次上报：AK 与所有指纹字段都必须一致，不一致只审计不覆盖
                if old_ak != ak_hex or (old_ak_name and old_ak_name != ak_name_hex):
                    record("device.claim", "rejected", mac=normalized, reason="ak_mismatch")
                elif not old_fp or not old_ek_pub:
                    record("device.claim", "rejected", mac=normalized, reason="fingerprint_unpinned")
                elif fingerprint_error:
                    record("device.claim", "rejected", mac=normalized, reason=fingerprint_error)
                elif not ek_pub_fp:
                    record("device.claim", "rejected", mac=normalized,
                           reason="missing_tpm_fingerprint")
                elif (old_fp != tpm_fingerprint or old_ek_pub != ek_pub_fp
                      or old_ek_cert != ek_cert_fp):
                    record("device.claim", "rejected", mac=normalized,
                           reason="tpm_fingerprint_mismatch")
            elif window_open_ and identity:
                if not sb_ok:
                    # 与入池口径对齐：认领同样要求 sb=1（自报值，仅一致性门禁）
                    record("device.claim", "rejected", mac=normalized, reason="sb_disabled")
                elif existing.get("state") != "pooled":
                    # 状态门禁：匿名认领只对池中设备开放；已绑定/已吊销设备身份
                    # 不可被网络上报改写（绑定即授权，identity 须在绑定前建立）
                    record("device.claim", "rejected", mac=normalized, reason="not_pooled")
                elif fingerprint_error:
                    record("device.claim", "rejected", mac=normalized, reason=fingerprint_error)
                elif not identity_full:
                    record("device.claim", "rejected", mac=normalized,
                           reason="missing_tpm_fingerprint")
                else:
                    existing["identity"] = identity_full
                    existing["attestation"] = {
                        "state": "unproven", "last_at": None, "last_reason": None,
                    }
                    claimed = True
            devices_repo.upsert(existing, conn)
            updated = True
        else:
            # 入池放行：窗口期 + 额度未用尽 + 有效 AK + 完整指纹 + Secure Boot 开启。
            # 额度在锁内以本次加载的台账复核，避免并发上报各自读到余量 1 而超额放行。
            reason = None
            if not identity:
                reason = "no_tpm"
            elif fingerprint_error:
                reason = fingerprint_error
            elif not identity_full:
                reason = "missing_tpm_fingerprint"
            elif not sb_ok:
                reason = "sb_disabled"
            elif not admission_allowed(devs):
                reason = "window_closed"
            if reason:
                record("device.register", "rejected", mac=normalized, reason=reason,
                       client=client_host(request))
                return Response("#!ipxe\n", media_type="text/plain", status_code=200)
            devices_repo.upsert({
                "mac": normalized,
                "uuid": clean_str(uuid),
                "state": "pooled",
                "bound_worker_id": None,
                "identity": identity_full,
                "attestation": {
                    "state": "unproven", "last_at": None, "last_reason": None,
                },
                "source": "ipxe",
                "fingerprint": fingerprint,
                "first_seen": now,
                "last_seen": now,
            }, conn)
            updated = False
    if not updated:
        try:
            dnsmasq.unblock(normalized)  # 清除历史遗留的 DHCP 封禁（清退后重新登记）
        except Exception:
            record("device.dhcp_unblock", "error", mac=normalized)
    if updated:
        record("device.report", "ok", mac=normalized, client=client_host(request), updated=True)
        if claimed:
            record("device.claim", "ok", mac=normalized)
            record("device.ak.register", "ok", mac=normalized)
    else:
        record("device.register", "ok", mac=normalized, source="ipxe", client=client_host(request))
        record("device.ak.register", "ok", mac=normalized)
    return Response("#!ipxe\n", media_type="text/plain", status_code=200)


@router.get("/devices/enroll-report")
@principal("anonymous")
def device_enroll_report(request: Request, mac: str, result: str):
    """平台密钥注册结果上报（不鉴权、限速）：记审计并登记已完成注册的 MAC。

    result 取值 ok / foreign / failed（固件 sbenroll 命令的结果）。首次 ok 记录台账并
    返回 reboot 脚本（重启后固件验签进入生产）；重复上报或非 ok 返回空脚本继续引导。
    登记不代表授权：设备身份与准入仍由 AK、Secure Boot 状态与注册窗口决定。
    """
    _enforce_rate("enroll_report", request, route="/devices/enroll-report")
    normalized = normalize_boot_mac(mac)
    if not normalized or result not in {"ok", "foreign", "failed"}:
        return Response("#!ipxe\n", media_type="text/plain")
    record("platform.enroll", "ok" if result == "ok" else "failed",
           mac=normalized, result=result, client=client_host(request))
    if result != "ok":
        return Response("#!ipxe\n", media_type="text/plain")
    # 窗口门禁：只有部署注册窗口开启时才受理「注册成功」并写台账。
    # 否则匿名上报可在任意时刻把 MAC 标成已注册，污染清单并抑制真机首次
    # 注册后的重启（该重启是进入 Secure Boot 强制模式的保险）。
    if not window_open():
        record("platform.enroll", "rejected", mac=normalized, reason="window_closed",
               client=client_host(request))
        return Response("#!ipxe\n", media_type="text/plain")
    reboot = False
    with tx() as conn:
        enrolled = settings_repo.get(PLATFORM_ENROLLED_KEY, conn=conn)
        enrolled = enrolled if isinstance(enrolled, dict) else {}
        if normalized not in enrolled:
            enrolled[normalized] = {"at": now_iso()}
            settings_repo.set(PLATFORM_ENROLLED_KEY, enrolled, conn=conn)
            reboot = True
    return Response("#!ipxe\nreboot\n" if reboot else "#!ipxe\n", media_type="text/plain")


@router.get("/devices/challenge")
@principal("anonymous")
def device_challenge(mac: str, request: Request):
    """挑战端点（不鉴权）：一次性 nonce，短 TTL、绑定 mac。nonce 本身无秘密，仅防重放。
    设备不存在/未认领/已吊销 → 404（吊销设备不得进入证明链路，也不给 nonce）。
    响应 #!ipxe 脚本体 set nonce <64hex>（iPXE chain 直接消费为 ${nonce}）。"""
    _enforce_rate("challenge", request)
    normalized = normalize_boot_mac(mac)
    if not normalized:
        raise HTTPException(400, "invalid mac")
    device = device_for_boot(normalized)
    identity = (device or {}).get("identity") or {}
    if not device or not identity.get("ak_public") or device.get("state") == "revoked":
        raise HTTPException(404, "device not registered or not claimed")
    nonce = issue_nonce(normalized)
    return Response(f"#!ipxe\nset nonce {nonce}\n", media_type="text/plain")


def _boot_vars_payload(
    mac: str | None,
    hostname: str | None,
    nonce: str | None = None,
    quote: str | None = None,
    quote_sig: str | None = None,
    attestation: str | None = None,
) -> dict[str, Any]:
    """启动变量投影。识别链：mac→设备台账→绑定 worker；hostname 仅作回退。
    防冒领（D2）：带 mac 的请求须来自该 worker 绑定的设备（绑定即认证），不符 → 拒绝下发空脚本。
    注入四条件第 4 条：TPM 证明——开关默认开启，无 AK / 无 quote / 证明失败 / PCR 不符 /
    重放一律拒绝（已绑定也不放行）；显式关闭仅用于过渡/排障，无 AK 设备照现状放行（防冒领）。
    注册语义：注册只在窗口期（走 /devices/report），boot-vars 无写副作用、无注册通道。"""
    match = _find_worker_for_boot(mac=mac, hostname=hostname)
    if match:
        if _boot_binding_ok(match[0], mac):
            allowed, verified = verify_attestation(mac, nonce, quote, quote_sig, match[0],
                                                   attestation=attestation)
            if not allowed:
                return {}  # 第 4 条不通过 → 拒绝下发
            payload = _worker_boot_payload(match, include_credentials=verified)
            # NVMe-oF 凭据注入审计（C2，不记密钥本体，只记 injected/verified 布尔）
            injected = bool(payload.get("nvmeof_secret"))
            record("boot_vars.credential", "ok", mac=mac or "", hostname=hostname or "",
                   worker_id=match[0], injected=injected, verified=verified)
            audit.boot_credential_observed(injected=injected, verified=verified,
                                           worker_id=match[0], mac=mac or "")
            return payload
        return {}  # 冒领/未绑定设备请求 → 拒绝下发
    device = device_for_boot(mac)
    if device:
        # 池中未绑定：reboot 循环等待绑定；吊销/异常态：空脚本（绑定设备必然命中 dnsmasq → worker）
        if device.get("state") == "pooled":
            return _reboot_boot_payload()
        return {}
    return {}  # 未注册：无注册通道（注册只在窗口期，走 report）


def _worker_boot_payload(
    match: tuple[str, dict[str, Any]],
    *,
    include_credentials: bool,
    record_denials: bool = True,
    denials: list[str] | None = None,
) -> dict[str, Any]:
    """按已识别 worker 投影启动变量。凭据仅在设备 TPM 证明通过后注入。

    后端探测失败或未知时 fail-closed：不投影任何引导变量、不注入凭据。
    record_denials=False 供已认证的诊断投影复用同一判定而不产生匿名拒绝审计。"""
    worker_id, record_ = match

    def deny(reason: str, kind: str | None = None, **fields: Any) -> str:
        if denials is not None:
            denials.append(reason)
        if record_denials and kind:
            record(kind, "denied", worker_id=worker_id, reason=reason, **fields)
        return reason

    disk = default_disk_for(record_)
    agent_id = disk.get("agent") if disk else None
    boot = record_.get("boot") or {}
    menu_default = _menu_default_for(record_)
    if menu_default == "reboot":
        # 未配置默认启动：短超时快速重启，等待管理员建盘/设默认系统
        menu_timeout = settings.auto_boot_timeout_ms
    else:
        menu_timeout = boot.get("menu_timeout")
        if menu_timeout is None:
            menu_timeout = boot.get("menu-timeout")
        if menu_timeout is None:
            menu_timeout = settings.boot_menu_timeout
    payload: dict[str, Any] = {
        "worker_id": worker_id,
        "menu_default": str(menu_default),
        "menu_timeout": int(menu_timeout),
    }
    # 系统标识投影（2026-08-30 MAIN MENU 动态化）：menu.ipxe 通用 OS 项只消费
    # ${os} / ${os-version} 做展示；盘 NQN 由 disk-nqn 原样下发，不再由固件重拼后缀。
    # 无盘（default_disk_for 返回 None）时不投影，reboot 循环等待建盘。
    if disk and disk.get("os"):
        payload["os"] = str(disk["os"]).lower()
        # os_version 为备注（'' = 无版本）：空值不下发，menu 侧 os-label 拼接自适应
        if disk.get("os_version"):
            payload["os_version"] = str(disk["os_version"]).lower()
    # 后端类型实时查询一次，供连接符与 TLS 两处共用；None = 查询失败/取值非法。
    # 有盘却无法确认后端时拒绝下发：未知后端不能绕过 nvmet 资源/TLS 门禁仍注入密钥。
    backend = _backend_for(agent_id) if agent_id else None
    if agent_id and backend is None:
        deny("backend_unavailable", "boot_vars.backend", agent=agent_id)
        return {}
    if agent_id:
        # disk-nqn：盘记录里的完整 NQN 权威值，由固件原样拼进 root-path。
        # 不在客户端用 hostname/os/os-tag 重拼——DHCP hostname 滞后或缺省不应影响数据面。
        nqn = disk.get("nqn")
        base_nqn = _base_nqn_from_target(nqn)
        # base-iqn 投影保持 iSCSI 形态：来源 = 盘 IQN（由盘 NQN 派生）前缀，供固件派生 initiator-iqn
        base_iqn = _base_iqn_from_target(disk.get("iqn"))
        try:
            storager_ip = agents.storager_ip_for(agent_id)
        except Exception:
            deny("agent_unavailable", "boot_vars.backend", agent=agent_id)
            return {}
        # 只投影 iSCSI root 连接符（差异点），root-path 拼装由 iPXE 侧完成：
        # stgt 需 `:::1:`（lun 占位 1），LIO 需 `::::`（空占位）；
        # nvmet 后端无 iSCSI target，不下发该键。
        if nqn:
            payload["disk_nqn"] = str(nqn)
        payload["base_iqn"] = base_iqn
        payload["storager_ip"] = storager_ip
        if backend in {"stgt", "lio"}:
            payload["iscsi_sep"] = ":::1:" if backend == "stgt" else "::::"
            projection = _storager_ip_projection(storager_ip)
            if projection is not None:
                payload["data_plane_adrfam"], payload["storager_uri_host"] = projection
        # Host NQN 注入：nvmet 从系统归属资源解析 host/grant/port_link；
        # stgt/lio 继续按盘 NQN 前缀派生。
        if backend == "nvmet" and nqn:
            hostnqn = _nvmet_system_hostnqn(agent_id, worker_id, str(nqn))
            if not hostnqn:
                deny("system_resources_unavailable", "boot_vars.resources",
                     agent=agent_id, resource_id=str(nqn))
                return {}
            payload["hostnqn"] = hostnqn
        elif base_nqn:
            payload["hostnqn"] = _host_nqn_for(base_nqn, worker_id)
    # NVMe-oF 认证密钥注入（C2，按 Worker 跟盘裁定）：绑定 worker 在密钥库有条目时注入。
    # 固件侧消费：menu 拼 nvme://...?secret=${nvmeof-secret}（C3 已启用，secret 条件化拼装）；
    # 无条目 → 不注入，固件走明文连接（兼容未启用认证的 target）。
    secret = _credential_secret_for(worker_id) if include_credentials else None
    if secret:
        payload["nvmeof_secret"] = secret
    # NVMe/TCP 传输加密（默认全链路，无明文回退）：PSK 是认证密钥的纯函数
    # （workers._derive_tls_psk 域分离派生，轮换认证密钥即同时轮换 PSK，故此处现算，
    # 不新增存储字段）；端口取 Agent 上报的数据面端口（能力即真相，与 _backend_for 同源）。
    # nvmet 后端必须同时具备认证密钥与就绪的数据面端口——任一缺失即拒绝下发引导变量
    # （记审计），因为明文口已撤除，放行只会得到一条连不上的 root-path。
    if backend == "nvmet":
        if not include_credentials:
            deny("unverified", "boot_vars.encryption")
            return {}
        projection = _storager_ip_projection(storager_ip)
        if projection is None:
            deny("invalid_storager_ip", "boot_vars.encryption")
            return {}
        adrfam, uri_host = projection
        port = _nvmet_data_port_info_for(agent_id)
        if not (secret and port):
            deny("no_credential" if not secret else "port_not_ready", "boot_vars.encryption")
            return {}
        if port["adrfam"] != adrfam:
            deny("data_plane_family_mismatch", "boot_vars.encryption")
            return {}
        from ..fleet.credentials import _derive_tls_psk

        payload["data_plane_adrfam"] = adrfam
        payload["storager_uri_host"] = uri_host
        payload["nvmeof_tls_psk"] = _derive_tls_psk(secret)
        payload["nvmeof_tls_port"] = port["trsvcid"]
    return payload


_REDACTED = "<redacted>"


def worker_boot_diagnostic(worker_id: str, record_: dict[str, Any]) -> dict[str, Any]:
    """已认证的引导变量诊断投影：与 /boot-vars 同一判定，密钥只给存在标志与占位符。"""
    denials: list[str] = []
    payload = _worker_boot_payload((worker_id, record_), include_credentials=True,
                                   record_denials=False, denials=denials)
    has_secret = bool(payload.get("nvmeof_secret"))
    has_psk = bool(payload.get("nvmeof_tls_psk"))
    redacted = dict(payload)
    if has_secret:
        redacted["nvmeof_secret"] = _REDACTED
    if has_psk:
        redacted["nvmeof_tls_psk"] = _REDACTED
    result = dict(redacted)
    result["available"] = bool(payload)
    result["denial_reason"] = denials[-1] if denials else None
    result["nvmeof_secret_configured"] = has_secret
    result["nvmeof_tls_psk_configured"] = has_psk
    result["ipxe"] = (_boot_vars_ipxe(redacted) if payload
                      else "#!ipxe\n# no per-worker boot vars found\n")
    return result


def _reboot_boot_payload() -> dict[str, Any]:
    """池中未绑定/已注册未配置：reboot 循环（短超时），等待绑定或配置完成。"""
    return {"menu_default": "reboot", "menu_timeout": settings.auto_boot_timeout_ms}


def _backend_for(agent_id: str) -> str | None:
    """返回 Agent 的存储后端类型（stgt | lio | nvmet）；查询失败返回 None。

    一律实时查询 Agent `/capabilities` 的 `backend` 字段（节点自报，能力即真相）：
    后端类型是节点的运行事实，不由控制面登记信息推导——`agents 表` 的 `tags` 只作人工
    标签，不参与本判定（标签与实况漂移时会拼出错误的 iSCSI 连接符，且标签优先会盖掉实况）。

    未登记、查询异常或取值非法时返回 None 并记 warning，不按 stgt 回退——查询失败
    与真实 stgt 必须区分，调用方据此跳过后端相关投影（iSCSI 连接符、nvmet TLS）。
    """
    try:
        agent = agents.get(agent_id)
    except KeyError:
        log.warning("boot: agent %s not registered; storage backend unknown", agent_id)
        return None
    try:
        backend = str(agents.client(agent).capabilities().get("backend", "")).lower()
    except Exception as err:
        log.warning("boot: agent %s capabilities query failed; storage backend unknown: %s",
                    agent_id, err)
        return None
    if backend in {"stgt", "lio", "nvmet"}:
        return backend
    log.warning("boot: agent %s reported invalid storage backend %r; treating as unknown",
                agent_id, backend)
    return None



def _nvmet_system_hostnqn(agent_id: str, worker_id: str, nqn: str) -> str:
    """由系统盘资源组合解析 hostnqn，并确认子系统/grant/端口挂载仍处于期望状态。"""
    from ..storage import storage_resources as repo
    rows = [r for r in repo.list_resources(agent_id) if not r["deleted"]]
    sub = next((r for r in rows if r["kind"] == "subsystem"
                and r["resource_id"] == nqn), None)
    if not sub or sub["owner_kind"] != "system" or sub["owner_ref"] != worker_id:
        return ""
    hosts = [r for r in rows if r["kind"] == "host" and r["owner_kind"] == "system"
             and r["owner_ref"] == worker_id
             and r["spec"].get("credential_source") == f"worker:{worker_id}"]
    if len(hosts) != 1:
        return ""
    hostnqn = hosts[0]["resource_id"]
    if not any(r["kind"] == "grant" and r["spec"].get("nqn") == nqn
               and r["spec"].get("hostnqn") == hostnqn for r in rows):
        return ""
    if not any(r["kind"] == "port_link" and r["spec"].get("nqn") == nqn for r in rows):
        return ""
    return hostnqn


def _parse_ip_literal(value: Any) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """解析裸 IPv4/IPv6 字面量；拒绝主机名、方括号、空白、CIDR、zone id 与 mapped。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        return parse_bare_ip(value, field="address")
    except ValueError:
        return None


def _storager_ip_projection(storager_ip: str) -> tuple[str, str] | None:
    """由裸 IP 地址推导 (data_plane_adrfam, storager_uri_host)；保留地址返回 None。

    IPv4 主机为 str(ip)；IPv6 主机为方括号形式 [str(ip)]，供 nvme:// URI 拼装。
    """
    ip = _parse_ip_literal(storager_ip)
    if ip is None or reserved_reason(ip) is not None:
        return None
    if ip.version == 4:
        return "ipv4", str(ip)
    return "ipv6", f"[{ip}]"


def _nvmet_data_port_info_for(agent_id: str) -> dict[str, str] | None:
    """返回 Agent 上报的 NVMe/TCP 数据面端口信息（trsvcid/adrfam/traddr）。

    数据面端口即 TLS 1.3 端口（默认全链路加密，无明文口）。与 `_backend_for` 同源
    （能力即真相）：端口是节点运行事实，不从登记信息推导。端口未启用/未就绪
    （`ready` 为假）、trsvcid 非法、adrfam 缺失或 traddr 非 IP 字面量，或查询失败
    → 返回 None，调用方据此拒绝引导。
    """
    try:
        agent = agents.get(agent_id)
    except KeyError:
        return None
    try:
        caps = agents.client(agent).capabilities()
    except Exception:
        return None
    port = caps.get("port") or {}
    if not isinstance(port, dict) or not port.get("ready"):
        return None
    raw = str(port.get("trsvcid") or "").strip()
    # 端口直接进 iPXE 的 `set nvmeof-tls-port`：只接受 ASCII 十进制数字，且落在 1..65535
    if not (raw.isascii() and raw.isdigit() and 1 <= int(raw) <= 65535):
        log.warning("boot: agent %s reported invalid trsvcid %r; refusing boot projection",
                    agent_id, raw)
        return None
    raw_adrfam = port.get("adrfam")
    adrfam = raw_adrfam.strip().lower() if isinstance(raw_adrfam, str) else ""
    traddr_ip = _parse_ip_literal(port.get("traddr"))
    expected_version = {"ipv4": 4, "ipv6": 6}.get(adrfam)
    if expected_version is None or traddr_ip is None or traddr_ip.version != expected_version:
        log.warning("boot: agent %s reported invalid nvmet data port address "
                    "adrfam=%r traddr=%r; refusing boot projection",
                    agent_id, raw_adrfam, port.get("traddr"))
        return None
    return {"trsvcid": raw, "adrfam": adrfam, "traddr": str(traddr_ip)}


def _boot_vars_ipxe(payload: dict[str, Any]) -> str:
    lines = ["#!ipxe"]
    if not payload:
        lines.append("# no per-worker boot vars found")
        return "\n".join(lines) + "\n"
    # reboot 循环 payload(池中未绑定)无 worker_id,统一用 unbound 标识
    lines.append(f"# boot vars for {payload.get('worker_id', 'unbound')}")
    if payload.get("disk_nqn"):
        lines.append(f"set disk-nqn {payload['disk_nqn']}")
    if payload.get("base_iqn"):
        lines.append(f"set base-iqn {payload['base_iqn']}")
    if payload.get("storager_ip"):
        lines.append(f"set storager-ip {payload['storager_ip']}")
    if payload.get("data_plane_adrfam"):
        lines.append(f"set data-plane-adrfam {payload['data_plane_adrfam']}")
    if payload.get("storager_uri_host"):
        lines.append(f"set storager-uri-host {payload['storager_uri_host']}")
    if payload.get("iscsi_sep"):
        lines.append(f"set iscsi-sep {payload['iscsi_sep']}")
    if payload.get("nvmeof_secret"):
        lines.append(f"set nvmeof-secret {payload['nvmeof_secret']}")
    if payload.get("nvmeof_tls_psk"):
        lines.append(f"set nvmeof-tls-psk {payload['nvmeof_tls_psk']}")
    if payload.get("nvmeof_tls_port"):
        lines.append(f"set nvmeof-tls-port {payload['nvmeof_tls_port']}")
    if payload.get("hostnqn"):
        lines.append(f"set hostnqn {payload['hostnqn']}")
    if payload.get("os"):
        lines.append(f"set os {payload['os']}")
    if payload.get("os_version"):
        lines.append(f"set os-version {payload['os_version']}")
    lines.extend(
        [
            f"set menu-default {payload['menu_default']}",
            f"set menu-timeout {payload['menu_timeout']}",
        ]
    )
    return "\n".join(lines) + "\n"


def _boot_vars_json(payload: dict[str, Any]) -> dict[str, Any]:
    if not payload:
        return {}
    result: dict[str, Any] = {}
    if payload.get("worker_id"):
        result["worker_id"] = payload["worker_id"]
    result["menu_default"] = payload["menu_default"]
    result["menu_timeout"] = payload["menu_timeout"]
    if payload.get("disk_nqn"):
        result["disk_nqn"] = payload["disk_nqn"]
    if payload.get("base_iqn"):
        result["base_iqn"] = payload["base_iqn"]
    if payload.get("storager_ip"):
        result["storager_ip"] = payload["storager_ip"]
    if payload.get("data_plane_adrfam"):
        result["data_plane_adrfam"] = payload["data_plane_adrfam"]
    if payload.get("storager_uri_host"):
        result["storager_uri_host"] = payload["storager_uri_host"]
    if payload.get("iscsi_sep"):
        result["iscsi_sep"] = payload["iscsi_sep"]
    if payload.get("nvmeof_secret"):
        result["nvmeof_secret"] = payload["nvmeof_secret"]
    if payload.get("nvmeof_tls_psk"):
        result["nvmeof_tls_psk"] = payload["nvmeof_tls_psk"]
    if payload.get("nvmeof_tls_port"):
        result["nvmeof_tls_port"] = payload["nvmeof_tls_port"]
    if payload.get("hostnqn"):
        result["hostnqn"] = payload["hostnqn"]
    if payload.get("os"):
        result["os"] = payload["os"]
    if payload.get("os_version"):
        result["os_version"] = payload["os_version"]
    return result


def _base_iqn_from_target(iqn: str | None) -> str:
    if iqn and ":" in iqn:
        return iqn.rsplit(":", 1)[0]
    return "iqn.2026-07.com.controller"


def _credential_secret_for(worker_id: str) -> str | None:
    """按 Worker 跟盘：返回该 worker 的 DHHC-1 密钥（无条目 → None，不注入）。"""
    entry = credentials_repo.get(worker_id)
    return entry.get("secret") if entry else None


def _find_worker_for_boot(mac: str | None, hostname: str | None) -> tuple[str, dict[str, Any]] | None:
    """身份识别：设备台账的绑定（mac → bound_worker_id）是唯一权威，优先于 hostname。

    dnsmasq 的 MAC → hostname 只是绑定操作的投影（写文件 + HUP），更新可能滞后：
    若先按 hostname 识别，陈旧投影会把请求导向旧 Worker 或触发「未绑定」拒绝。
    故顺序为：mac → 设备台账 → hostname → dnsmasq 投影（仅用于存量/无台账场景）。"""
    workers = workers_repo.load()
    normalized_mac = normalize_boot_mac(mac) if mac else None
    if normalized_mac:
        device = device_for_boot(normalized_mac)
        if device and device.get("state") == "bound":
            worker_id = device.get("bound_worker_id") or ""
            record_ = workers.get(worker_id) if worker_id else None
            if record_:
                return worker_id, record_
    if hostname:
        try:
            found = _find_worker_by_hostname(workers, canonical_hostname(hostname))
            if found:
                return found
        except HTTPException:
            pass
    if normalized_mac:
        for binding in dnsmasq.list_bindings():
            if binding.mac == normalized_mac:
                found = _find_worker_by_hostname(workers, binding.hostname)
                if found:
                    return found
    return None


def _find_worker_by_hostname(workers: dict[str, Any], hostname: str) -> tuple[str, dict[str, Any]] | None:
    if not hostname:
        return None
    for worker_id, record_ in workers.items():
        if record_.get("hostname") == hostname:
            return worker_id, record_
    return None


def _menu_default_for(record_: dict[str, Any]) -> str:
    """默认启动项：boot.menu_default（显式覆盖）> default_disk > reboot。"""
    boot = record_.get("boot") or {}
    menu_default = boot.get("menu_default") or boot.get("menu-default")
    if menu_default:
        value = str(menu_default).strip().lower()
        if value in MENU_ITEMS:
            return value
        log.warning("boot: ignoring invalid menu_default %r", menu_default)
    if record_.get("default_disk"):
        return "boot-os"
    return "reboot"


def _boot_binding_ok(worker_id: str, mac: str | None) -> bool:
    """防冒领（D2）：带 mac 的启动请求须来自该 worker 绑定的设备（绑定即认证）；
    未带 mac（仅 hostname）无法校验身份，保持兼容放行。"""
    if not mac:
        return True
    device = device_for_boot(mac)
    return bool(device and device.get("state") == "bound" and device.get("bound_worker_id") == worker_id)
