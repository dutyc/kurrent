"""pytest 根配置：路径注入 + 测试状态隔离。

控制面声明式配置写为临时 hexchora.yaml 并经 HEXCHORA_CONFIG_FILE 指向
（config.py 顶层 import 即加载）；容器内路径常量在 import 后重定向到临时目录——
Settings 属性动态读常量，重定向即生效（不再读 HEXCHORA_CP_* 业务 env）。
"""

import os
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

# 测试状态目录：每个 pytest 进程一个临时目录，互不污染、退出后由系统清理
_STATE_DIR = Path(tempfile.mkdtemp(prefix="ipxe-cp-test-"))

# 控制面声明式配置（测试 spec：networking 必填，其余键走默认值）
_CONF_FILE = _STATE_DIR / "hexchora.yaml"
_CONF_FILE.write_text(
    """apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: test-cp
spec:
  networking:
    interface: eth-test0
    ipv4:
      subnet: 192.168.80.0/24
      dhcpRange: 192.168.80.50,192.168.80.100
      gateway: 192.168.80.2
      dns: 223.5.5.5
""",
    encoding="utf-8",
)
os.environ["HEXCHORA_CONFIG_FILE"] = str(_CONF_FILE)

import control_plane.app.core.config as cp_cfg  # noqa: E402
# 容器内路径常量重定向到测试状态目录（Settings 属性动态读常量，无需重建实例）
cp_cfg.DEFAULT_CERT_DIR = str(_STATE_DIR / "certs")
cp_cfg.DEFAULT_DNSMASQ_HOSTS_FILE = str(_STATE_DIR / "dhcp-hosts.conf")
cp_cfg.DEFAULT_DNSMASQ_CONF = str(_STATE_DIR / "dnsmasq.conf")
cp_cfg.DEFAULT_TFTP_DIR = str(_STATE_DIR / "tftp")
cp_cfg.DEFAULT_PKI_DIR = str(_STATE_DIR / "pki")
cp_cfg.DEFAULT_DB_FILE = str(_STATE_DIR / "hexchora.db")
cp_cfg.DEFAULT_AUDIT_DB_FILE = str(_STATE_DIR / "audit.db")
cp_cfg.DEFAULT_ADMIN_CONF = str(_STATE_DIR / "admin.conf")
cp_cfg.DEFAULT_BOOTSTRAP_DIR = str(_STATE_DIR / "bootstrap")
cp_cfg.DEFAULT_SESSION_KEY_FILE = str(_STATE_DIR / "session.key")
_MASTER_KEY_FILE = _STATE_DIR / "ca-master.key"
_MASTER_KEY_FILE.write_bytes(os.urandom(32))
_MASTER_KEY_FILE.chmod(0o400)
cp_cfg.DEFAULT_CA_MASTER_KEY_FILE = str(_MASTER_KEY_FILE)
# 测试环境不触达真实 dnsmasq 容器（dnsmasq 自己监听 dhcp-hostsfile，控制面不通知）
# 控制面认证：测试统一走开发模式放行（HEXCHORA_CP_INSECURE=1）；认证器链行为由
# tests/control_plane/test_auth.py 以隔离 env 单独覆盖
os.environ["HEXCHORA_CP_INSECURE"] = "1"
# 凭据对账线程禁用（测试直接调用 reconcile_credentials_once()，避免后台线程与夹具竞态）
os.environ["HEXCHORA_CP_CREDENTIAL_RECONCILE_INTERVAL"] = "0"
# CRL 定期重签线程禁用（单元测试直接调用 refresh_crl_once）
os.environ["HEXCHORA_CP_CRL_REFRESH_INTERVAL"] = "0"
