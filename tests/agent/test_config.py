"""节点声明式配置（hexchora.yaml）加载与校验测试（pydantic v2）。

覆盖：合法加载、默认值注入、未知字段拒绝（extra="forbid"）、必填缺失报错、
bad backend 拒绝、文件缺失/坏 yaml 阻断启动。conftest 已生成合法 hexchora.yaml
并经 HEXCHORA_CONFIG_FILE 指向（import app.config 的模块级 CONFIG 即消费该文件）。
"""

import yaml
import pytest

from app.config import load_config


def _dump(data: dict) -> str:
    return yaml.safe_dump(data, allow_unicode=True)


def _valid() -> dict:
    return {
        "apiVersion": "hexchora.io/v1",
        "kind": "NodeConfiguration",
        "spec": {
            "agent": {"storagerIp": "192.168.1.10", "diskDir": "/tmp/disks",
                      "nqnBase": "nqn.2026-12.com.test"},
            "controlPlane": {"url": "https://127.0.0.1"},
        },
    }


def _load(tmp_path, data: dict):
    path = tmp_path / "hexchora.yaml"
    path.write_text(_dump(data), encoding="utf-8")
    return load_config(str(path))


def test_load_valid(tmp_path):
    node = _load(tmp_path, _valid())
    assert "metadata" not in node.model_dump()
    assert node.spec.agent.disk_dir == "/tmp/disks"
    assert node.spec.agent.nqn_base == "nqn.2026-12.com.test"
    assert node.spec.control_plane.url == "https://127.0.0.1"


def test_defaults_injected(tmp_path):
    """缺省字段注入默认值：backend 默认 nvmet、advertiseUrl 默认空。

    容器内路径/监听/内部通讯/一次性 token（pki/cp-ca/日志/缓存/nvmetHostUrl/nvmetHost/
bootstrap）属部署清单 compose 职责，不在 yml 声明。"""
    spec = _load(tmp_path, _valid()).spec
    assert spec.agent.backend == "nvmet"
    assert spec.agent.advertise_url == ""
    assert spec.agent.storager_ip == "192.168.1.10"


def test_storager_ip_accepts_address(tmp_path):
    data = _valid()
    data["spec"]["agent"]["storagerIp"] = "192.168.1.10"
    assert _load(tmp_path, data).spec.agent.storager_ip == "192.168.1.10"


def test_storager_ip_accepts_ipv6_address(tmp_path):
    data = _valid()
    data["spec"]["agent"]["storagerIp"] = "2001:db8::10"
    assert _load(tmp_path, data).spec.agent.storager_ip == "2001:db8::10"


def test_storager_ip_rejects_hostname(tmp_path):
    """数据面地址必须可路由：主机名在声明阶段就拒绝。"""
    data = _valid()
    data["spec"]["agent"]["storagerIp"] = "host.docker.internal"
    with pytest.raises(RuntimeError, match="storagerIp must be an IPv4 or IPv6 address literal"):
        _load(tmp_path, data)


def test_storager_ip_rejects_zone_id_and_mapped_ipv6(tmp_path):
    for bad in ("fe80::1%eth0", "::ffff:192.168.1.10"):
        data = _valid()
        data["spec"]["agent"]["storagerIp"] = bad
        with pytest.raises(RuntimeError, match="invalid node configuration"):
            _load(tmp_path, data)


def test_storager_ip_rejects_special_ipv6(tmp_path):
    """数据面 IPv6 地址不得是未指定、回环、链路本地或组播地址。"""
    for bad in ("::", "::1", "fe80::1", "ff02::1"):
        data = _valid()
        data["spec"]["agent"]["storagerIp"] = bad
        with pytest.raises(RuntimeError, match="invalid node configuration"):
            _load(tmp_path, data)


def test_storager_ip_rejects_reserved_ipv4(tmp_path):
    """数据面 IPv4 地址同样不得是未指定、回环、链路本地或组播地址。"""
    for bad in ("0.0.0.0", "127.0.0.1", "169.254.1.1", "224.0.0.1"):
        data = _valid()
        data["spec"]["agent"]["storagerIp"] = bad
        with pytest.raises(RuntimeError, match="invalid node configuration"):
            _load(tmp_path, data)


def test_urls_accept_bracketed_ipv6(tmp_path):
    """controlPlane.url 与 advertiseUrl 接受方括号 IPv6（含端口/路径）。"""
    data = _valid()
    data["spec"]["controlPlane"]["url"] = "https://[fd00:80::2]:443/api/cp"
    data["spec"]["agent"]["advertiseUrl"] = "https://[fd00:80::10]:4840"
    node = _load(tmp_path, data)
    assert node.spec.control_plane.url == "https://[fd00:80::2]:443/api/cp"
    assert node.spec.agent.advertise_url == "https://[fd00:80::10]:4840"


@pytest.mark.parametrize("bad_url,needle", [
    ("https://fd00:80::2", "bracket"),
    ("https://fd00:80::2:4840", "bracket"),
    ("https://[fe80::1%eth0]", "zone id"),
    ("https://[::ffff:192.168.1.10]", "IPv4-mapped"),
    ("https://user:pass@host", "userinfo"),
    ("https://host:notaport", "port"),
    ("https://[fd00:80::2]:", "port"),
    ("https://host:", "port"),
    ("https://host:/x", "port"),
    ("https://192.168.1.10:", "port"),
    ("https://host?x=1", "query"),
    ("https://host#frag", "fragment"),
    ("https://bad_host!", "host"),
    ("https://0.0.0.0", "unspecified"),
    ("https://224.0.0.1", "multicast"),
    ("https://[192.168.1.10]", "IPv6 hosts must be bracketed"),
])
def test_urls_reject_invalid_host_syntax(tmp_path, bad_url, needle):
    for path in ("controlPlane.url", "agent.advertiseUrl"):
        data = _valid()
        if path == "controlPlane.url":
            data["spec"]["controlPlane"]["url"] = bad_url
        else:
            data["spec"]["agent"]["advertiseUrl"] = bad_url
        with pytest.raises(RuntimeError, match="invalid node configuration") as exc:
            _load(tmp_path, data)
        assert needle in str(exc.value), (path, bad_url, str(exc.value))


def test_nvmet_requires_storager_ip(tmp_path):
    data = _valid()
    del data["spec"]["agent"]["storagerIp"]
    with pytest.raises(RuntimeError, match="storagerIp is required when backend is nvmet"):
        _load(tmp_path, data)


def test_iscsi_backend_allows_empty_storager_ip(tmp_path):
    for backend in ("stgt", "lio"):
        data = _valid()
        data["spec"]["agent"]["backend"] = backend
        del data["spec"]["agent"]["storagerIp"]
        assert _load(tmp_path, data).spec.agent.storager_ip == ""


def test_metadata_rejected(tmp_path):
    """身份与昵称都不在声明里：metadata 出现即拒绝（extra="forbid"）。"""
    data = _valid()
    data["metadata"] = {"name": "0123456789ad", "remark": "production storage"}
    with pytest.raises(RuntimeError, match="metadata"):
        _load(tmp_path, data)


def test_container_path_keys_rejected(tmp_path):
    """容器内路径/监听/内部通讯/一次性 token 键不在 yml 声明（分层职责）：出现即拒绝。"""
    for path in [("spec", "agent", "logFile"),
                 ("spec", "agent", "nvmetCacheFile"),
                 ("spec", "agent", "iscsiContainer"),
                 ("spec", "agent", "nvmetHostUrl"),
                 ("spec", "nvmetHost"),
                 ("spec", "controlPlane", "caFile"),
                 ("spec", "pki"),
                 ("spec", "bootstrap")]:
        data = _valid()
        node = data["spec"]
        for key in path[1:-1]:
            node = node[key]
        node[path[-1]] = "oops"
        with pytest.raises(RuntimeError, match="invalid node configuration"):
            _load(tmp_path, data)


def test_unknown_field_rejected(tmp_path):
    """未知字段拒绝（extra="forbid"）：spec.agent 塞未知键 → 启动即失败。"""
    data = _valid()
    data["spec"]["agent"]["unknownField"] = "oops"
    with pytest.raises(RuntimeError, match="invalid node configuration"):
        _load(tmp_path, data)


def test_unknown_top_level_rejected(tmp_path):
    """spec 顶层未知块同样拒绝。"""
    data = _valid()
    data["spec"]["unexpected"] = 1
    with pytest.raises(RuntimeError, match="invalid node configuration"):
        _load(tmp_path, data)


def test_missing_required_rejected(tmp_path):
    """必填缺失报错：diskDir（宿主存储路径）缺失即失败（默认值不注入）。"""
    data = _valid()
    del data["spec"]["agent"]["diskDir"]
    with pytest.raises(RuntimeError, match="invalid node configuration"):
        _load(tmp_path, data)


def test_missing_control_plane_rejected(tmp_path):
    """controlPlane 块缺失即失败（url 必填）。"""
    data = _valid()
    del data["spec"]["controlPlane"]
    with pytest.raises(RuntimeError, match="invalid node configuration"):
        _load(tmp_path, data)


def test_bad_backend_rejected(tmp_path):
    """backend 非 Literal["nvmet","stgt","lio"] 拒绝。"""
    data = _valid()
    data["spec"]["agent"]["backend"] = "hacker"
    with pytest.raises(RuntimeError, match="invalid node configuration"):
        _load(tmp_path, data)


def test_missing_file_rejected(tmp_path):
    """文件缺失 → RuntimeError 阻断启动（提示先跑 hexchora join）。"""
    with pytest.raises(RuntimeError, match="missing node configuration"):
        load_config(str(tmp_path / "nope.yaml"))


def test_bad_yaml_rejected(tmp_path):
    """坏 yaml（语法错误）同样阻断启动。"""
    path = tmp_path / "hexchora.yaml"
    path.write_text("spec: [unclosed\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="invalid node configuration"):
        load_config(str(path))


def test_join_generated_shape(tmp_path):
    """hexchora join 渲染的完整配置形态可加载（仅节点级业务键；token 在独立凭据文件）。"""
    data = {
        "apiVersion": "hexchora.io/v1",
        "kind": "NodeConfiguration",
        "spec": {
            "agent": {
                "backend": "nvmet",
                "storagerIp": "10.0.0.1",
                "advertiseUrl": "https://10.0.0.1:4840",
                "diskDir": "/data/storager_img",
                "nqnBase": "nqn.2026-12.com.hexchora",
            },
            "controlPlane": {"url": "https://10.0.0.1"},
        },
    }
    node = _load(tmp_path, data)
    assert node.spec.agent.disk_dir == "/data/storager_img"
    assert node.spec.control_plane.url == "https://10.0.0.1"


# ── 声明期语义校验（join/config validate 在写盘前暴露）──

@pytest.mark.parametrize("mutate,needle", [
    (lambda d: d.update(apiVersion="hexchora.io/v2"), "apiVersion"),
    (lambda d: d.update(kind="OtherConfiguration"), "kind"),
    (lambda d: d["spec"]["agent"].update(diskDir="relative/path"), "absolute"),
    (lambda d: d["spec"]["agent"].update(nqnBase="nqn.not-a-date"), "nqnBase"),
    (lambda d: d["spec"]["agent"].update(advertiseUrl="ftp://host:4840"), "http(s)"),
    (lambda d: d["spec"]["controlPlane"].update(url="not-a-url"), "http(s)"),
])
def test_semantic_validation_rejected(tmp_path, mutate, needle):
    data = _valid()
    mutate(data)
    with pytest.raises(RuntimeError, match="invalid node configuration") as exc:
        _load(tmp_path, data)
    assert needle in str(exc.value)


def test_config_tool_validate_and_show(tmp_path, capsys):
    from app import config_tool

    raw = _dump(_valid())
    assert config_tool.run("validate", raw) == 0
    assert "backend=nvmet" in capsys.readouterr().out
    assert config_tool.run("show", raw) == 0
    shown = yaml.safe_load(capsys.readouterr().out)
    assert shown["spec"]["agent"]["backend"] == "nvmet"
    assert shown["spec"]["controlPlane"]["url"] == "https://127.0.0.1"


def test_config_tool_reports_unknown_field(capsys):
    from app import config_tool

    data = _valid()
    data["spec"]["agent"]["unknownField"] = 1
    assert config_tool.run("validate", _dump(data)) == 2
    assert "unknownField" in capsys.readouterr().err


def test_renew_threshold_policy_file(tmp_path):
    """控制面下发的轮换阈值落盘后参与 ready() 判定（缺失回落 0.2）。"""
    from app import pki_client

    assert pki_client._renew_threshold(tmp_path) == pki_client.RENEW_THRESHOLD
    (tmp_path / pki_client.POLICY_FILENAME).write_text('{"renew_threshold": 0.5}\n')
    assert pki_client._renew_threshold(tmp_path) == 0.5
    (tmp_path / pki_client.POLICY_FILENAME).write_text('{"renew_threshold": 7}\n')
    assert pki_client._renew_threshold(tmp_path) == pki_client.RENEW_THRESHOLD
