"""节点配置 schema parity：agent 与 nvmet-host 镜像内两份同构模型不得漂移。

两个镜像的构建上下文相互隔离，模型各自维护；本用例按文件路径加载两份 schema，
锁定 JSON Schema 与一组样本的校验结果（成功 / 错误路径）完全一致。
"""

import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
AGENT_SCHEMA = ROOT / "storager" / "agent" / "app" / "config_schema.py"
NVMET_CONFIG = ROOT / "storager" / "nvmeof" / "nvmet-host" / "app" / "config.py"


def _load_module(path: Path, package: str):
    """按文件路径加载为 <package>.<stem>；父目录注册为命名空间包以解析模块内相对导入。"""
    if package not in sys.modules:
        pkg = types.ModuleType(package)
        pkg.__path__ = [str(path.parent)]
        sys.modules[package] = pkg
    name = f"{package}.{path.stem}"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _valid_node() -> dict:
    return {
        "apiVersion": "hexchora.io/v1",
        "kind": "NodeConfiguration",
        "spec": {
            "agent": {
                "backend": "nvmet",
                "storagerIp": "192.168.1.10",
                "advertiseUrl": "https://10.0.0.1:4840",
                "diskDir": "/data/storager_img",
                "nqnBase": "nqn.2026-12.com.hexchora",
            },
            "controlPlane": {"url": "https://10.0.0.1"},
        },
    }


CORPUS = [
    _valid_node(),
    {**_valid_node(), "apiVersion": "hexchora.io/v2"},
    {**_valid_node(), "kind": "Other"},
    {**_valid_node(), "metadata": {"name": "3f2a9c1d8b7e"}},
    {**_valid_node(), "metadata": {"remark": "production storage"}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "192.168.1.10",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "192.168.1.10",
                                        "diskDir": "relative", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "192.168.1.10",
                                        "diskDir": "/x", "nqnBase": "bad"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "192.168.1.10",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x",
                                        "unknownField": 1},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "192.168.1.10",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "ftp://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "host.docker.internal",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"backend": "stgt", "diskDir": "/x",
                                        "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"backend": "lio", "diskDir": "/x",
                                        "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "fe80::1%eth0",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "::ffff:192.168.1.10",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "2001:db8::10",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "fd00::10",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "::",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "::1",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "fe80::1",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
    {**_valid_node(), "spec": {"agent": {"storagerIp": "ff02::1",
                                        "diskDir": "/x", "nqnBase": "nqn.2026-12.com.x"},
                              "controlPlane": {"url": "https://10.0.0.1"}}},
]

for _bad_url in (
    "https://[fd00:80::2]:",
    "https://host?x=1", "https://host#frag",
    "https://bad_host!", "https://0.0.0.0", "https://224.0.0.1",
):
    _node = _valid_node()
    _node["spec"]["controlPlane"]["url"] = _bad_url
    CORPUS.append(_node)
    _node = _valid_node()
    _node["spec"]["agent"]["advertiseUrl"] = _bad_url
    CORPUS.append(_node)


def _outcome(model, data: dict):
    try:
        model.model_validate(data)
        return ("ok", [])
    except ValidationError as exc:
        return ("invalid", [tuple(err["loc"]) for err in exc.errors()])


@pytest.fixture(scope="module")
def schemas(tmp_path_factory):
    agent = _load_module(AGENT_SCHEMA, "hexchora_parity_agent")
    state = tmp_path_factory.mktemp("node")
    config_file = state / "hexchora.yaml"
    config_file.write_text(yaml.safe_dump(_valid_node(), allow_unicode=True), encoding="utf-8")
    node_id_file = state / "agent.id"
    node_id_file.write_text("3f2a9c1d8b7e\n", encoding="utf-8")
    old_config = os.environ.get("HEXCHORA_CONFIG_FILE")
    old_id = os.environ.get("HEXCHORA_NODE_ID_FILE")
    os.environ["HEXCHORA_CONFIG_FILE"] = str(config_file)
    os.environ["HEXCHORA_NODE_ID_FILE"] = str(node_id_file)
    try:
        nvmet = _load_module(NVMET_CONFIG, "hexchora_parity_nvmet")
    finally:
        if old_config is None:
            os.environ.pop("HEXCHORA_CONFIG_FILE", None)
        else:
            os.environ["HEXCHORA_CONFIG_FILE"] = old_config
        if old_id is None:
            os.environ.pop("HEXCHORA_NODE_ID_FILE", None)
        else:
            os.environ["HEXCHORA_NODE_ID_FILE"] = old_id
    return agent, nvmet


def test_json_schema_identical(schemas):
    agent, nvmet = schemas
    assert agent.NodeConfiguration.model_json_schema() == \
        nvmet.NodeConfiguration.model_json_schema()


def test_validation_outcomes_identical(schemas):
    agent, nvmet = schemas
    for data in CORPUS:
        assert _outcome(agent.NodeConfiguration, data) == \
            _outcome(nvmet.NodeConfiguration, data), data


def test_node_and_control_plane_yaml_examples_validate(schemas):
    agent, nvmet = schemas
    node_doc = yaml.safe_load((ROOT / "storager" / "hexchora.yaml.example").read_text(encoding="utf-8"))
    assert _outcome(agent.NodeConfiguration, node_doc) == ("ok", [])
    assert _outcome(nvmet.NodeConfiguration, node_doc) == ("ok", [])

    from control_plane.app.core.config_schema import ControlPlaneConfiguration
    cp_doc = yaml.safe_load(
        (ROOT / "control_plane" / "hexchora.yaml.example").read_text(encoding="utf-8"))
    cp = ControlPlaneConfiguration.model_validate(cp_doc)
    assert cp.spec.networking.interface == "enp3s0"
    assert cp.spec.networking.ipv4 is not None
    assert cp.spec.networking.ipv6 is None

    cp_doc["spec"]["networking"]["ipv6"] = {
        "subnet": "fd00:80::/64",
        "dhcpRange": " fd00:80::100 , fd00:80::200\n",
        "dns": "fd00:80::1",
        "bootServerIp": "fd00:80::2",
    }
    dual = ControlPlaneConfiguration.model_validate(cp_doc)
    assert dual.spec.networking.ipv6 is not None
    assert dual.spec.networking.ipv6.dhcp_range == "fd00:80::100,fd00:80::200"

    cp_doc["spec"]["networking"].pop("ipv4")
    ipv6_only = ControlPlaneConfiguration.model_validate(cp_doc)
    assert ipv6_only.spec.networking.ipv4 is None

    cp_doc["spec"]["networking"]["interface"] = " enp3s0 "
    with pytest.raises(ValidationError):
        ControlPlaneConfiguration.model_validate(cp_doc)
