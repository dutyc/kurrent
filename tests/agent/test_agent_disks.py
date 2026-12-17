"""Agent 盘布局探测与 nvmet 资源执行器卷创建校验测试。"""

import os

import pytest


def _write_gpt(path: str, offset: int) -> None:
    with open(path, "wb") as f:
        f.seek(offset)
        f.write(b"EFI PART")


def test_disk_gpt_layout(tmp_path):
    from app.nvmet import disk_gpt_layout

    p512 = tmp_path / "m512.img"
    _write_gpt(str(p512), 512)
    assert disk_gpt_layout(str(p512)) == "512"
    p4k = tmp_path / "m4k.img"
    _write_gpt(str(p4k), 4096)
    assert disk_gpt_layout(str(p4k)) == "4k"
    praw = tmp_path / "raw.img"
    praw.write_bytes(b"x" * 8192)
    assert disk_gpt_layout(str(praw)) == "none"
    assert disk_gpt_layout(str(tmp_path / "missing.img")) == "none"


def test_backend_validate_disk_file(backend, tmp_path):
    from fastapi import HTTPException

    b, _, _ = backend
    p512 = tmp_path / "m512.img"
    _write_gpt(str(p512), 512)
    with pytest.raises(HTTPException) as exc_info:
        b.validate_disk_file(str(p512))
    assert exc_info.value.status_code == 400
    assert "4096-byte sectors" in exc_info.value.detail
    p4k = tmp_path / "m4k.img"
    _write_gpt(str(p4k), 4096)
    b.validate_disk_file(str(p4k))


def test_executor_clone_rejects_512_gpt_master(backend):
    b, ex, calls = backend
    _write_gpt(os.path.join(b.disk_dir, "_tpl_win10.img"), 512)
    snap = {
        "revision": 1, "operation_id": "op",
        "ports": [], "subsystems": [], "namespaces": [], "hosts": [],
        "grants": [], "port_links": [],
        "volumes": [{"name": "worker-01.ubuntu.img", "master": "_tpl_win10.img",
                     "size": "", "deleted": False}],
    }
    res = b.apply(snap)
    assert res["status"] == "partial"
    assert any(s["kind"] == "volume" and s["status"] == "failed" and
               "512-byte-sector" in s["error"] for s in res["steps"])
    assert not os.path.exists(os.path.join(b.disk_dir, "worker-01.ubuntu.img"))
    assert not calls


def test_executor_clone_accepts_4k_gpt_master(backend):
    b, ex, calls = backend
    _write_gpt(os.path.join(b.disk_dir, "_tpl_ubuntu.img"), 4096)
    snap = {
        "revision": 1, "operation_id": "op",
        "ports": [], "subsystems": [], "namespaces": [], "hosts": [],
        "grants": [], "port_links": [],
        "volumes": [{"name": "worker-01.ubuntu.img", "master": "_tpl_ubuntu.img",
                     "size": "", "deleted": False}],
    }
    res = b.apply(snap)
    assert res["status"] == "ok", res
    assert os.path.exists(os.path.join(b.disk_dir, "worker-01.ubuntu.img"))


def test_executor_volume_name_traversal_rejected(agent_client):
    client, b, calls = agent_client
    for bad in ("../../etc/passwd", "sub/x.img", ".."):
        res = client.put("/nvmeof/desired", json={
            "revision": 1, "operation_id": "op",
            "ports": [], "subsystems": [], "namespaces": [], "hosts": [],
            "grants": [], "port_links": [],
            "volumes": [{"name": bad, "size": "1M", "master": "", "deleted": False}],
        })
        assert res.status_code == 400, bad
    assert not calls


def test_executor_host_nqn_traversal_rejected(agent_client):
    client, b, calls = agent_client
    res = client.put("/nvmeof/desired", json={
        "revision": 1, "operation_id": "op",
        "ports": [], "volumes": [], "subsystems": [], "namespaces": [],
        "grants": [], "port_links": [],
        "hosts": [{"hostnqn": "nqn.2026-07.com.test:../../probe",
                   "secret": "s", "tls_psk": "ab" * 32, "generation": 1, "deleted": False}],
    })
    assert res.status_code == 400
    assert not calls
