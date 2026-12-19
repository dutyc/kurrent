"""LIO 后端启动行为：目标由容器启动 targetctl restore 恢复，Agent 不在启动时扫描盘目录。"""


def _lio_with_exec(monkeypatch, disk_dir, exec_impl):
    from app import backends

    monkeypatch.setattr(backends, "DISK_DIR", str(disk_dir))
    monkeypatch.setattr(backends, "IQN_BASE", "iqn.2026-07.com.test")
    lio = object.__new__(backends.LioBackend)
    lio._exec = exec_impl
    return lio


def test_lio_startup_does_not_resurrect_leftover_disk_images(monkeypatch, tmp_path):
    disk_dir = tmp_path / "disks"
    disk_dir.mkdir()
    (disk_dir / "worker-01.img").write_bytes(b"deleted-but-file-kept")
    commands = []
    lio = _lio_with_exec(monkeypatch, disk_dir, lambda cmd: commands.append(cmd) or "")

    def fail_scan():
        raise AssertionError("startup must not scan disk images")

    lio.scan = fail_scan
    assert lio.startup() is None
    assert commands == []


def test_lio_scan_creates_missing_targets(monkeypatch, tmp_path):
    disk_dir = tmp_path / "disks"
    disk_dir.mkdir()
    (disk_dir / "worker-01.img").write_bytes(b"disk")
    (disk_dir / "skip.iso").write_bytes(b"iso")
    (disk_dir / "_tpl_ubuntu.img").write_bytes(b"master")
    commands = []
    lio = _lio_with_exec(monkeypatch, disk_dir, lambda cmd: commands.append(cmd) or "")
    result = lio.scan()
    expected_iqn = "iqn.2026-07.com.test:worker-01"
    assert result == {
        "created": [{"iqn": expected_iqn, "cd": False}],
        "skipped": ["iqn.2026-07.com.test:skip.iso"],
    }
    assert f"targetcli /iscsi create {expected_iqn}" in commands
    assert "targetcli saveconfig" in commands


def test_lio_scan_keeps_targets_restored_from_saveconfig(monkeypatch, tmp_path):
    disk_dir = tmp_path / "disks"
    disk_dir.mkdir()
    (disk_dir / "worker-01.img").write_bytes(b"disk")
    restored = "o- iqn.2026-07.com.test:worker-01 ...... [gen-acls, no-auth]\n"
    commands = []

    def fake_exec(cmd):
        commands.append(cmd)
        return restored if cmd == "targetcli ls /iscsi" else ""

    lio = _lio_with_exec(monkeypatch, disk_dir, fake_exec)
    result = lio.scan()
    assert result == {
        "created": [],
        "skipped": ["iqn.2026-07.com.test:worker-01"],
    }
    assert commands == ["targetcli ls /iscsi"]
