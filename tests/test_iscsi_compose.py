"""iSCSI LIO 容器编排：运行态写入状态根，启动时显式恢复 saveconfig。"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "storager" / "iscsi" / "docker-compose.yml"


def test_lio_compose_mounts_state_root_saveconfig_file():
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    service = doc["services"]["storager-iscsi"]
    volumes = service["volumes"]
    target_mounts = [
        v for v in volumes
        if v.endswith(":/etc/rtslib-fb-target/saveconfig.json")
    ]
    assert len(target_mounts) == 1
    assert target_mounts[0].startswith("${HEXCHORA_NODE_STATE_DIR")
    assert target_mounts[0].endswith("/lio-target/saveconfig.json:/etc/rtslib-fb-target/saveconfig.json")
    assert not any(v.endswith(":/etc/rtslib-fb-target") for v in volumes)
    assert not any("./lio/etc/target" in v for v in volumes)
    assert not (ROOT / "storager" / "iscsi" / "lio" / "etc").exists()


def test_lio_compose_restores_before_targetclid():
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    command = doc["services"]["storager-iscsi"]["command"]
    script = command[-1] if isinstance(command, list) else command
    lines = [line.split("#", 1)[0].strip() for line in script.splitlines()]
    lines = [line for line in lines if line]
    assert lines[0] == "set -eu"
    cleanup = lines.index("rm -f /run/dbus/pid /run/dbus/system_bus_socket")
    bus = lines.index("dbus-daemon --system --fork")
    restore = lines.index("targetctl restore")
    daemon = lines.index("exec targetclid")
    assert cleanup < bus < restore < daemon
    assert "sleep infinity" not in script
