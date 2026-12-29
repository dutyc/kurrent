"""崩溃一致性：未提交事务在进程猝死后不落盘，库仍可打开。"""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from control_plane.app.core.config import settings
from control_plane.app.storage import db

_CRASH_SCRIPT = """
import os, sys
sys.path.insert(0, {root!r})
import control_plane.app.core.config as cfg
cfg.DEFAULT_DB_FILE = sys.argv[1]
from control_plane.app.storage import db
db.initialize()
conn = db.connect(db.db_path())
conn.execute("BEGIN IMMEDIATE")
conn.execute(
    "INSERT INTO operations(ts, op, status, payload) VALUES ('t', 'crash.op', 'ok', '{{}}')"
)
os._exit(9)
"""


@pytest.fixture(autouse=True)
def fresh_db():
    for path in (settings.db_file, Path(f"{settings.db_file}-wal"), Path(f"{settings.db_file}-shm")):
        path.unlink(missing_ok=True)
    db.initialize()


def test_uncommitted_write_does_not_survive_crash(tmp_path):
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    conf = tmp_path / "hexchora.yaml"
    conf.write_text(
        "apiVersion: hexchora.io/v1\nkind: ControlPlaneConfiguration\nmetadata:\n  name: db-test\n"
        "spec:\n  networking:\n    interface: eth-test0\n    ipv4:\n"
        "      subnet: 192.168.80.0/24\n"
        "      dhcpRange: 192.168.80.50,192.168.80.100\n      gateway: 192.168.80.2\n"
        "      dns: 223.5.5.5\n",
        encoding="utf-8",
    )
    env = {**os.environ, "HEXCHORA_CONFIG_FILE": str(conf)}
    proc = subprocess.run(
        [sys.executable, "-c", _CRASH_SCRIPT.format(root=root), str(settings.db_file)],
        check=False, capture_output=True, text=True, timeout=30, env=env,
    )
    assert proc.returncode == 9, proc.stderr
    conn = sqlite3.connect(settings.db_file)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute(
            "SELECT count(*) FROM operations WHERE op='crash.op'"
        ).fetchone()[0] == 0
    finally:
        conn.close()
