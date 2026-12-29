"""控制面组装入口：装配共享存储、各域服务与 HTTP 路由。

业务逻辑按域分包：core/（配置、存储、工具、限流）、auth/（认证器链、会话、审计）、
pki/（CA、证书登记与 CRL）、trust/（注册窗口、TPM 证明）、boot/（引导资产与 DHCP 派生）、
fleet/（设备、Worker、Agent 与凭据调度）、admin/（设置与运维审计）。
本模块仅负责：创建 FastAPI 应用、按序挂载路由、启动时执行一次旧数据迁移与凭据自举。
"""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute

from . import pki
from .admin import routes_config as config_status
from .admin import routes_operations as operations
from .admin import routes_settings as settings
from .admin import routes_status as status
from .auth import (audit, bootstrap_exchange, cert_bootstrap, users)
from .auth import middleware
from .auth import routes_session as session
from .auth import routes_tokens as tokens
from .auth.principal import enforce_principal
from .boot import conf
from .boot import nginx_reload
from .boot import routes
from .boot import routes_assets
from .boot import routes_checks
from .boot.dnsmasq import DnsmasqHosts
from .core import (config, maintenance, runtime_status, utils)
from .storage import audit as audit_store
from .storage import db as storage_db
from .storage import retention
from .storage import devices as device_rows, workers as worker_rows
from .fleet import credentials as worker_credentials
from .fleet import routes_agents as agents
from .fleet import routes_credentials as credentials_routes
from .fleet import routes_devices as devices
from .fleet import routes_worker_disks as worker_disks
from .fleet import routes_storage_resources as storage_resources_routes
from .fleet import routes_workers as workers
from .fleet import storage_resources as storage_resources_service
from .pki import boot as boot_pki
from .pki import keyvault as pki_keyvault
from .pki import profile as pki_profile
from .pki import routes as certs
from .pki import routes_enroll as enroll

log = logging.getLogger("control-plane")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 凭据对账线程：控制面→Agent 推送的幂等重放（间隔 ≤0 禁用，测试环境用）
    worker_credentials.start_credential_reconciler()
    storage_resources_service.start_storage_reconciler()
    # CRL 定期重签：防止长跑超过 nextUpdate 后 nginx 拒绝全部客户端证书
    crl_stop = maintenance.start_crl_refresher()
    yield
    if crl_stop is not None:
        crl_stop.set()
    audit_store.stop()


app = FastAPI(
    title="Hexchora Control Plane",
    lifespan=lifespan,
    # 全路由主体类比对先于各路由的认证依赖执行（越类 403）
    dependencies=[Depends(enforce_principal)],
    # 生产不暴露 /openapi.json、/docs、/redoc：接口清单只对已认证管理面开放
    docs_url="/docs" if config.settings.openapi_enabled else None,
    redoc_url="/redoc" if config.settings.openapi_enabled else None,
    openapi_url="/openapi.json" if config.settings.openapi_enabled else None,
)

# 认证审计：每请求 allow/deny 事件（写失败 → 503）；引导链端点不在管理面审计范围
middleware.install(app)

# boot 域最先挂载：/devices/report、/devices/challenge 必须先于 devices 域 /devices/{mac} 匹配
app.include_router(routes.router)
app.include_router(routes_assets.router)
app.include_router(routes_checks.router)
app.include_router(devices.router)
app.include_router(settings.router)
app.include_router(agents.router)
app.include_router(workers.router)
app.include_router(worker_disks.router)
app.include_router(credentials_routes.router)
app.include_router(storage_resources_routes.router)
app.include_router(operations.router)
app.include_router(status.router)
app.include_router(tokens.router)
app.include_router(certs.router)
app.include_router(session.router)
app.include_router(enroll.router)
app.include_router(config_status.router)

# 默认拒绝的导入期校验：任何 APIRoute 没有 principal 声明就启动失败，
# 防止后续新增路由绕过主体类矩阵。
for _route in app.routes:
    if isinstance(_route, APIRoute) and not hasattr(_route, "principal"):
        raise RuntimeError(f"route {_route.path} missing principal declaration")

# 状态库与独立审计库初始化：建表（幂等）；审计写入由专用线程落盘
storage_db.initialize()
audit_store.initialize()

# 审计表滚动窗口：启动时先裁一次（行数 + 时间），重启后磁盘上界立即生效
try:
    retention.prune_all()
except Exception as exc:
    log.exception("retention: startup prune failed")
    audit.alarm("audit_retention_failed", detail=str(exc), route="startup")

# dhcp-hosts.conf 是台账的投影：启动时按 devices/workers 全量重建（丢失或漂移自愈）
try:
    DnsmasqHosts(config.settings.dnsmasq_hosts_file).rebuild_from(
        device_rows.load(), worker_rows.load())
except Exception as exc:
    log.exception("dnsmasq: failed to rebuild dhcp-hosts projection")
    runtime_status.record_error("failed to rebuild the dhcp-hosts projection", exc)

# 派生件按声明生成；失败记录到 runtime_status（/healthz 503 → hexchora init 回滚声明）
runtime_status.reset()

# 启动时按 spec.networking 生成 dnsmasq.conf（yml 是权威，conf 为派生物）
try:
    conf.ensure_dnsmasq_conf(config.DEFAULT_DNSMASQ_CONF)
except Exception as exc:
    log.exception("dnsmasq: failed to render dnsmasq.conf")
    runtime_status.record_error("failed to render dnsmasq.conf", exc)

# 启动时幂等生成 TOFU 引导链服务器证书；声明漂移默认只报告，rotateOnChange=true 时重签
try:
    cert_result = cert_bootstrap.ensure_server_cert(
        config.settings.cert_dir, config.settings.cert_san,
        config.settings.cert_days, config.settings.cert_rotate_on_change)
    if cert_result.get("rotated"):
        try:
            nginx_reload.reload_nginx()
        except Exception as exc:
            log.exception("cert: rotated but nginx reload failed")
            runtime_status.record_warning("server certificate rotated but nginx reload failed", exc)
except Exception as exc:
    log.exception("cert: failed to ensure server certificate")
    runtime_status.record_error("failed to ensure the server certificate", exc)

# 启动时幂等生成组件 PKI：三分根（users/nodes/control）+ 控制面自身 client cert +
# 管理凭据（admin 证书/admin.conf/会话密钥）——CLI 自动发现 admin.conf 走 443 mTLS。
# CA 私钥经主密钥加密落盘（解密失败记录启动错误并 healthz 503）；管理证书与
# control 证书按 issuer 检测后重签。nginx 只读挂载 nginx/ca-bundle.pem（users + nodes）。
try:
    pki_keyvault.validate_master_key()
    ca_set = pki.ensure_ca_set(config.settings.pki_dir)
    users.ensure_admin(config.settings.admin_cn)
    pki.ensure_control_plane_client_cert(
        config.settings.pki_dir, *ca_set["control"], config.settings.control_plane_component,
    )
    pki.ensure_admin_credentials(
        config.settings.pki_dir, *ca_set["users"], config.settings.admin_conf,
    )
    # TLS 协议/组由 spec.crypto 渲染；nginx 只读挂载该目录（启动前等待文件就绪）。
    pki.write_tls_snippets(config.settings.pki_dir)
    pki.write_http_redirect_snippet(config.settings.pki_dir)
    pki_profile.write_listen_snippets(config.settings.pki_dir)
    for warning in pki.deprecation_warnings():
        log.warning("crypto: %s", warning)
    pki.write_nginx_trust_bundle(config.settings.pki_dir)
    # CRL 缺失会让 nginx 启动失败（ssl_crl 引用该文件）：启动时无条件重签
    # clients.crl（users + nodes），即使尚无吊销条目。
    pki.write_nginx_crl(config.settings.pki_dir)
    pki.ensure_session_key(config.settings.session_key_file)
    # 容器以 root 运行：把本轮新建的目录/文件属主对齐宿主状态根所有者（目录 0700 也要修，
    # 否则宿主用户无法进入子目录做备份/迁移）。状态根内的单文件与数据库由容器 root 创建，
    # 需显式以状态根为参考对齐宿主属主。
    state_root = Path(config.settings.pki_dir).parent
    for root in (state_root, Path(config.DEFAULT_DNSMASQ_CONF).parent, config.settings.bootstrap_dir):
        utils.align_tree(root)
    utils.align_owner(config.settings.db_file, ref=state_root)
    utils.align_owner(config.settings.audit_db_file, ref=state_root)
except Exception as exc:
    log.exception("pki: failed to ensure component PKI")
    audit.alarm("pki_initialization_failed", detail=str(exc), route="startup")
    runtime_status.record_error("failed to initialize the component PKI", exc)

# 首次部署的管理凭据交换：交换目录存在 request 时发布 admin.conf 副本与 ready
# 清单（含 SHA-256），CLI 安装并自检后删除。失败进入 runtime_status（/healthz 503）。
try:
    bootstrap_exchange.publish_requested_bundle(
        config.settings.bootstrap_dir, config.settings.admin_conf,
    )
except Exception as exc:
    log.exception("bootstrap exchange: failed to publish management credentials")
    runtime_status.record_error("failed to publish the management credential exchange", exc)

# 启动时幂等生成 Secure Boot 引导 PKI（boot CA 10 年 + 4443 叶证书 1 年）。
# 与组件三分根完全分离；失败会让 4443 引导入口与 TPM 准入不可用，不影响 443 管理面。
try:
    pki_keyvault.validate_master_key()
    boot_result = boot_pki.ensure_boot_pki(
        config.settings.pki_dir, config.settings.cert_dir, config.settings.cert_san,
    )
    if boot_result.get("cert_reissued"):
        try:
            nginx_reload.reload_nginx()
        except Exception as exc:
            log.exception("boot-pki: reissued leaf but nginx reload failed")
            runtime_status.record_warning("boot leaf certificate reissued but nginx reload failed", exc)
except Exception as exc:
    log.exception("boot-pki: failed to ensure Secure Boot PKI")
    audit.alarm("boot_pki_initialization_failed", detail=str(exc), route="startup")
    runtime_status.record_error("failed to initialize the Secure Boot PKI", exc)
