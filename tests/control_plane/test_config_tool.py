"""config_tool（容器内 validate/show）与运行时声明状态端点。"""

import yaml

from control_plane.app.core import config
from control_plane.app.core import config_tool
from control_plane.app.core import runtime_status


MINIMAL = """apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: test-cp
spec:
  networking:
    interface: enp3s0
    ipv4:
      subnet: 192.168.80.0/24
      dhcpRange: 192.168.80.50,192.168.80.100
      gateway: 192.168.80.2
      dns: 223.5.5.5
"""


def test_validate_ok_prints_hash(capsys):
    assert config_tool.run("validate", MINIMAL) == 0
    out = capsys.readouterr().out
    assert out.startswith("ok: test-cp")
    assert "configHash=" in out


def test_validate_reports_field_level_errors(capsys):
    assert config_tool.run("validate", MINIMAL.replace("192.168.80.0/24", "192.168.80.0")) == 2
    err = capsys.readouterr().err
    assert "subnet" in err


def test_validate_reports_unknown_field(capsys):
    bad = MINIMAL + "  unknownBlock: 1\n"
    assert config_tool.run("validate", bad) == 2
    assert "unknownBlock" in capsys.readouterr().err


def test_show_dumps_defaults(capsys):
    assert config_tool.run("show", MINIMAL) == 0
    data = yaml.safe_load(capsys.readouterr().out)
    assert data["apiVersion"] == "hexchora.io/v1"
    assert data["spec"]["auth"]["sessionTtlHours"] == 12
    assert data["spec"]["serverCert"]["rotateOnChange"] is False
    assert data["spec"]["crypto"]["tls"]["management"]["minVersion"] == "1.2"
    assert data["spec"]["crypto"]["signatures"]["leafKeys"] == ["rsa-2048", "ecdsa-p256"]


def test_show_rejects_bad_yaml(capsys):
    assert config_tool.run("show", "spec: [unclosed\n") == 2
    assert "invalid YAML" in capsys.readouterr().err


def test_config_status_reports_effective_declaration(client, auth_headers):
    res = client.get("/config", headers=auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["apiVersion"] == "hexchora.io/v1"
    assert body["kind"] == "ControlPlaneConfiguration"
    assert body["spec"]["networking"]["interface"] == "eth-test0"
    assert body["spec"]["auth"]["sessionTtlHours"] == 12
    assert body["configHash"] == config.config_hash(config.CONFIG)
    assert body["derived"]["serverCert"]["rotateOnChange"] is False
    for face in ("management", "boot"):
        assert body["derived"]["crypto"]["tls"][face]["matchesDeclaration"] is True
    assert body["derived"]["crypto"]["deprecationWarnings"] == []
    assert body["startup"]["errors"] == []
    assert "PRIVATE KEY" not in res.text


def test_config_status_matches_dnsmasq_conf_with_ipv6(client, auth_headers, monkeypatch):
    from control_plane.app.boot.conf import render_dnsmasq_conf
    from control_plane.app.core.config import settings
    from control_plane.app.core.config_schema import Ipv6NetworkingSpec

    net = config.CONFIG.spec.networking
    monkeypatch.setattr(net, "ipv6", Ipv6NetworkingSpec.model_validate({
        "subnet": "fd00:80::/64",
        "dhcpRange": "fd00:80::100,fd00:80::200",
        "dns": "fd00:80::1",
        "bootServerIp": "fd00:80::2",
    }))
    settings.dnsmasq_conf.write_text(render_dnsmasq_conf(
        net.interface, ipv4=net.ipv4, ipv6=net.ipv6), encoding="utf-8")
    res = client.get("/config", headers=auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["derived"]["dnsmasqConf"]["matchesDeclaration"] is True
    assert body["spec"]["networking"]["ipv6"] == {
        "subnet": "fd00:80::/64",
        "dhcpRange": "fd00:80::100,fd00:80::200",
        "dns": "fd00:80::1",
        "bootServerIp": "fd00:80::2",
    }


def test_config_status_surfaces_certificate_drift(client, auth_headers, monkeypatch):
    monkeypatch.setattr(config.CONFIG.spec.server_cert, "san", "IP:10.9.9.9,DNS:localhost")
    body = client.get("/config", headers=auth_headers).json()
    assert "san" in body["derived"]["serverCert"]["drift"]


def test_config_status_surfaces_dnsmasq_conf_mismatch(client, auth_headers, tmp_path, monkeypatch):
    conf = tmp_path / "dnsmasq.conf"
    conf.write_text("# stale\n", encoding="utf-8")
    monkeypatch.setattr(config, "DEFAULT_DNSMASQ_CONF", str(conf))
    body = client.get("/config", headers=auth_headers).json()
    assert body["derived"]["dnsmasqConf"]["matchesDeclaration"] is False


def test_config_status_surfaces_tls_snippet_drift(client, auth_headers):
    from control_plane.app.core.config import settings
    path = settings.pki_dir / "nginx" / "tls-management.conf"
    path.write_text("# stale\n", encoding="utf-8")
    body = client.get("/config", headers=auth_headers).json()
    assert body["derived"]["crypto"]["tls"]["management"]["matchesDeclaration"] is False
    assert body["derived"]["crypto"]["tls"]["boot"]["matchesDeclaration"] is True


def test_startup_errors_degrade_health_but_detail_stays_authenticated(client, auth_headers):
    runtime_status.reset()
    runtime_status.record_error("failed to render dnsmasq.conf", RuntimeError("read-only"))
    try:
        assert client.get("/healthz").status_code == 503
        body = client.get("/config", headers=auth_headers).json()
        assert any("dnsmasq.conf" in item for item in body["startup"]["errors"])
    finally:
        runtime_status.reset()
    assert client.get("/healthz").status_code == 200
