import datetime as _dt
import http.client
import json
import re
from dataclasses import dataclass
from pathlib import Path
import ssl
from typing import Any
from urllib.parse import urlencode

from ..core.config import settings
from ..core.netaddr import parse_http_url
from ..pki.common import COMPONENT_PREFIX
from ..pki.registries import load_pem_crls


def _check_crl(path: Path) -> None:
    """出站前确认 nodes CRL 包存在且每张都未过期：缺失/过期时 fail-closed。"""
    try:
        crls = load_pem_crls(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise AgentAPIError("-", 503, f"nodes CRL unavailable: {path}",
                            code="agent_config_error") from exc
    if not crls:
        raise AgentAPIError("-", 503, f"nodes CRL bundle is empty: {path}",
                            code="agent_config_error")
    now = _dt.datetime.now(_dt.timezone.utc)
    if any(crl.next_update_utc <= now for crl in crls):
        raise AgentAPIError("-", 503, f"nodes CRL expired: {path}",
                            code="agent_config_error")


class AgentAPIError(Exception):
    def __init__(self, agent_id: str, status_code: int, detail: str, *,
                 code: str = "agent_error", params: dict[str, Any] | None = None):
        super().__init__(detail)
        self.agent_id = agent_id
        self.status_code = status_code
        self.detail = detail
        self.code = code
        self.params = params or {}


def agent_error_detail(exc: AgentAPIError, *, agent: str | None = None) -> dict[str, Any]:
    """控制面统一 Agent 错误 envelope：保留人类 message，附稳定 code/params。"""
    detail: dict[str, Any] = {"agent": agent or exc.agent_id, "error": exc.detail, "code": exc.code}
    if exc.params:
        detail["params"] = exc.params
    return detail


class _AgentHTTPSConnection(http.client.HTTPSConnection):
    """在 TLS 握手后、发送请求前校验对端 serving 证书的 CN。

    SAN 只证明地址；base_url 由管理员维护，但不法节点仍可冒用他人地址。
    CN 绑定台账里的 agent 身份才能挡住这种冒用。
    """

    def __init__(self, host: str, port: int, *, context: ssl.SSLContext,
                 timeout: float, agent_id: str, pin_identity: bool = True):
        super().__init__(host, port, context=context, timeout=timeout)
        self.agent_id = agent_id
        self.expected_cn = (f"{COMPONENT_PREFIX['agent']}-{agent_id}"
                            if pin_identity else None)

    def connect(self) -> None:
        super().connect()
        peer = self.sock.getpeercert() if self.sock else None
        if not peer:
            self.close()
            raise AgentAPIError(self.agent_id, 503, "agent TLS session missing",
                                code="agent_tls_error")
        cn = next((value for rdn in peer.get("subject", ())
                   for key, value in rdn if key == "commonName"), "")
        problem = _agent_cn_error(cn, self.expected_cn)
        if problem:
            self.close()
            raise AgentAPIError(self.agent_id, 502, problem, code="agent_identity_mismatch")


def _agent_cn_error(cn: str, expected_cn: str | None) -> str | None:
    """校验对端 CN：给定 agent_id 时精确匹配；未给定时仍须是 agent-<12hex>。"""
    if expected_cn is None:
        if re.fullmatch(rf"{COMPONENT_PREFIX['agent']}-[0-9a-f]{{12}}", cn):
            return None
        return f"not an agent certificate: {cn!r}"
    if cn != expected_cn:
        return f"agent certificate cn mismatch: {cn!r} != {expected_cn!r}"
    return None


@dataclass(frozen=True)
class AgentConfig:
    id: str
    base_url: str
    role_disk: bool
    role_cd: bool
    storager_ip: str | None = None
    enabled: bool = True
    tags: tuple[str, ...] = ()
    remark: str = ""

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "base_url": self.base_url,
            "storager_ip": self.storager_ip,
            "role": {"disk": self.role_disk, "cd": self.role_cd},
            "enabled": self.enabled,
            "tags": list(self.tags),
            "remark": self.remark,
        }


class AgentClient:
    """控制面 → Agent 的 mTLS 客户端（控制面持自身客户端证书访问 Agent）。

    身份 = 控制面组件证书（CN=control-plane，control CA 签发）；对端 agent /
    nvmet-host 以 uvicorn ssl_cert_reqs=2 + ssl_ca_certs=ca-control.crt 校验，
    control 域之外无任何证书可用。缺证书材料时拒绝连接（不降级明文）。
    """

    def __init__(self, agent: AgentConfig, timeout: float, *,
                 ca_cert: Path | None = None,
                 client_cert: Path | None = None,
                 client_key: Path | None = None,
                 pin_identity: bool = True):
        self.agent = agent
        self.timeout = timeout
        self.pin_identity = pin_identity
        comp_dir = settings.pki_dir / "components" / settings.control_plane_component
        self.ca_cert = ca_cert or settings.pki_dir / "nginx" / "trust-nodes.pem"
        self.crl = settings.pki_dir / "nginx" / "nodes.crl"
        self.client_cert = client_cert or comp_dir / "client.crt"
        self.client_key = client_key or comp_dir / "client.key"
        self._tls_context = None

    def _mtls_context(self) -> ssl.SSLContext:
        """mTLS 上下文：固定信任 nodes CA（节点 serving 证书）+ 本组件 client cert。

        强制 TLS1.2：docker-proxy（userland proxy）对 TLS1.3 客户端证书握手有
        兼容问题（经宿主端口映射的连接会 Broken pipe），且项目 TLS ≤ 1.2 约束
        （nginx 443 同，iPXE mbedTLS 封顶）。
        """
        _check_crl(self.crl)
        ctx = ssl.create_default_context(cafile=str(self.ca_cert))
        ctx.load_verify_locations(str(self.crl))
        ctx.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(self.client_cert), str(self.client_key))
        return ctx

    def _get_object(self, path: str, label: str) -> dict[str, Any]:
        payload = self._request("GET", path)
        if not isinstance(payload, dict):
            raise AgentAPIError(self.agent.id, 502,
                                f"agent {label} response must be a JSON object",
                                code="agent_invalid_response")
        return payload

    def healthz(self) -> dict[str, Any]:
        return self._get_object("/healthz", "healthz")

    def capabilities(self) -> dict[str, Any]:
        return self._get_object("/capabilities", "capabilities")

    def create_disk(self, iqn: str, filename: str, *, master: str | None = None, size: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"iqn": iqn, "filename": filename}
        if master:
            payload["master"] = master
        if size:
            payload["size"] = size
        return self._request("POST", "/lun/disk", json=payload)

    def create_cd(self, iso: str, iqn: str) -> dict[str, Any]:
        return self._request("POST", "/lun/cd", json={"iso": iso, "iqn": iqn})

    def delete_lun(self, iqn: str, delete_file: bool = False) -> dict[str, Any]:
        return self._request("DELETE", "/lun", params={"iqn": iqn, "delete_file": str(delete_file).lower()})

    def scan(self) -> dict[str, Any]:
        """触发 Agent 扫描镜像目录，为缺失文件重建 target。"""
        return self._request("POST", "/lun/scan")

    def list_luns(self) -> list[dict[str, Any]]:
        return self._request("GET", "/lun")

    def disk_status(self) -> list[dict[str, Any]]:
        """逐盘运行时状态（导出在线/凭据在位/活跃会话/盘占用）。"""
        return (self._request("GET", "/lun/status") or {}).get("targets", [])

    def list_masters(self) -> dict[str, Any]:
        """列出 Agent 上可用母盘（后台扫描缓存的 *_tpl_* 文件清单）。"""
        return self._request("GET", "/masters")

    def nvmeof_state(self) -> dict[str, Any]:
        return self._request("GET", "/nvmeof/state") or {}

    def nvmeof_apply(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", "/nvmeof/desired", json=snapshot) or {}

    def nvmeof_action(self, action: str, *, operation_id: str = "",
                      subsystem: str = "", payload: dict | None = None) -> dict[str, Any]:
        return self._request("POST", "/nvmeof/actions", json={
            "action": action, "operation_id": operation_id,
            "subsystem": subsystem or None, "payload": payload or {},
        }) or {}

    def set_credential(self, worker_id: str, secret: str | None, sub_nqns: list[str],
                       host_nqns: list[str], tls_psk: str | None = None,
                       generation: int = 0) -> dict[str, Any]:
        """推送 NVMe-oF 凭据期望状态给 Agent（控制面驱动，Agent 转调宿主服务同步 hosts 矩阵
        + 目标端 TLS-PSK keyring）。secret=None 吊销该 worker；sub_nqns = 盘子系统 NQN，
        host_nqns = 绑定设备派生 NQN；tls_psk = 派生自认证密钥的 TLS-PSK（见 _derive_tls_psk）。"""
        return self._request("POST", "/credential", json={
            "worker_id": worker_id, "secret": secret,
            "sub_nqns": sub_nqns, "host_nqns": host_nqns, "tls_psk": tls_psk,
            "generation": generation,
        })

    def credential_status(self, worker_id: str, sub_nqns: list[str],
                          host_nqns: list[str]) -> dict[str, Any]:
        """查询目标端 PSK 是否在位（重启后 keyring 清空检测）。"""
        return self._request("POST", "/credential/status", json={
            "worker_id": worker_id, "sub_nqns": sub_nqns, "host_nqns": host_nqns,
        })

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        if not (self.ca_cert.exists() and self.client_cert.exists() and self.client_key.exists()):
            raise AgentAPIError(self.agent.id, 503,
                                f"control plane client cert missing: {self.client_cert.parent}",
                                code="agent_config_error")
        if self._tls_context is None:
            self._tls_context = self._mtls_context()
        try:
            parsed = parse_http_url(self.agent.base_url, field="agent base_url")
        except ValueError as exc:
            raise AgentAPIError(self.agent.id, 503, str(exc),
                                code="agent_config_error") from exc
        if parsed.scheme != "https":
            raise AgentAPIError(self.agent.id, 503,
                                f"agent base_url must be https: {self.agent.base_url}",
                                code="agent_config_error")
        base_path = parsed.path.rstrip("/")
        target = f"{base_path}{path}"
        headers = {**kwargs.pop("headers", {})}
        data = None
        payload = kwargs.pop("json", None)
        params = kwargs.pop("params", None)
        if params:
            target += ("&" if "?" in target else "?") + urlencode(params)
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        conn = _AgentHTTPSConnection(parsed.host, parsed.port or 443,
                                     context=self._tls_context,
                                     timeout=self.timeout,
                                     agent_id=self.agent.id,
                                     pin_identity=self.pin_identity)
        try:
            conn.request(method, target, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        except AgentAPIError:
            raise
        except TimeoutError as exc:
            raise AgentAPIError(self.agent.id, 503, f"agent request failed: {exc}",
                                code="agent_timeout") from exc
        except ssl.SSLError as exc:
            raise AgentAPIError(self.agent.id, 503, f"agent request failed: {exc}",
                                code="agent_tls_error") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise AgentAPIError(self.agent.id, 503, f"agent request failed: {exc}",
                                code="agent_unreachable") from exc
        finally:
            conn.close()
        if response.status >= 400:
            raise AgentAPIError(self.agent.id, response.status, _response_detail(raw),
                                code="agent_http_error", params={"status": response.status})
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise AgentAPIError(self.agent.id, 502,
                                f"agent returned invalid JSON: {exc}",
                                code="agent_invalid_response") from exc

def _response_detail(raw: bytes) -> str:
    try:
        payload = json.loads(raw)
    except ValueError:
        return raw.decode(errors="replace")
    if isinstance(payload, dict) and "detail" in payload:
        return str(payload["detail"])
    return str(payload)
