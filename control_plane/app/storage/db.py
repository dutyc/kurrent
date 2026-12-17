"""SQLite 状态库：库文件初始化、schema 迁移与事务上下文。

所有仓储函数以 conn 为第一参数，事务边界由调用方通过 transaction() 控制：
跨领域写操作在同一个事务内完成，失败整体回滚。
"""

import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from ..core.config import settings

log = logging.getLogger("control-plane")

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS kv_settings (
  key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS session_epoch (
  id INTEGER PRIMARY KEY CHECK (id=1), epoch INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS workers (
  id TEXT PRIMARY KEY, hostname TEXT NOT NULL, arch TEXT NOT NULL, state TEXT NOT NULL,
  cd TEXT NOT NULL DEFAULT '', disks TEXT NOT NULL DEFAULT '[]', boot TEXT NOT NULL DEFAULT '{}',
  default_disk TEXT, menu_default TEXT);

CREATE TABLE IF NOT EXISTS devices (
  mac TEXT PRIMARY KEY, uuid TEXT, state TEXT NOT NULL,
  bound_worker_id TEXT REFERENCES workers(id) ON DELETE SET NULL,
  identity TEXT NOT NULL DEFAULT '{}', attestation TEXT NOT NULL DEFAULT '{}',
  source TEXT NOT NULL DEFAULT '', fingerprint TEXT NOT NULL DEFAULT '',
  boot_firmware TEXT NOT NULL DEFAULT 'snponly',
  first_seen TEXT, last_seen TEXT, pcr_baseline TEXT);
CREATE INDEX IF NOT EXISTS idx_devices_bound ON devices(bound_worker_id);
CREATE INDEX IF NOT EXISTS idx_devices_state ON devices(state);

CREATE TABLE IF NOT EXISTS agents (
  id TEXT PRIMARY KEY, base_url TEXT NOT NULL,
  role_disk INTEGER NOT NULL DEFAULT 0, role_cd INTEGER NOT NULL DEFAULT 0,
  storager_ip TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '[]',
  enabled INTEGER NOT NULL DEFAULT 1, remark TEXT NOT NULL DEFAULT '');

CREATE TABLE IF NOT EXISTS masters (
  agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
  name TEXT NOT NULL, os TEXT NOT NULL DEFAULT '', os_version TEXT NOT NULL DEFAULT '',
  remark TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (agent_id, name));

CREATE TABLE IF NOT EXISTS credentials (
  worker_id TEXT PRIMARY KEY REFERENCES workers(id) ON DELETE CASCADE,
  secret TEXT NOT NULL, secret_hash TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  rotated_at TEXT, generation INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS credential_generations (
  worker_id TEXT PRIMARY KEY, generation INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS credential_pushes (
  worker_id TEXT NOT NULL, agent_id TEXT NOT NULL,
  secret_hash TEXT NOT NULL DEFAULT '', generation INTEGER NOT NULL,
  result TEXT NOT NULL, updated_at TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (worker_id, agent_id));
CREATE INDEX IF NOT EXISTS idx_pushes_worker ON credential_pushes(worker_id);

CREATE TABLE IF NOT EXISTS sessions (
  key TEXT PRIMARY KEY, user TEXT NOT NULL,
  groups TEXT NOT NULL DEFAULT '[]', scopes TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL, last_seen TEXT NOT NULL,
  expires_at TEXT NOT NULL, cert_fp TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user);
CREATE INDEX IF NOT EXISTS idx_sessions_cert ON sessions(cert_fp);

CREATE TABLE IF NOT EXISTS users (cn TEXT PRIMARY KEY, groups TEXT NOT NULL DEFAULT '[]');

CREATE TABLE IF NOT EXISTS operations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, op TEXT NOT NULL,
  status TEXT NOT NULL, mac TEXT, actor TEXT, payload TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS idx_operations_mac ON operations(mac, id);
CREATE INDEX IF NOT EXISTS idx_operations_op ON operations(op, id);

"""

_SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS storage_resources (
  agent_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  resource_id TEXT NOT NULL,
  spec TEXT NOT NULL DEFAULT '{}',
  owner_kind TEXT NOT NULL DEFAULT 'operator',
  owner_ref TEXT NOT NULL DEFAULT '',
  generation INTEGER NOT NULL DEFAULT 1,
  deleted INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (agent_id, kind, resource_id)
);
CREATE INDEX IF NOT EXISTS idx_storage_resources_agent
  ON storage_resources(agent_id, kind);

CREATE TABLE IF NOT EXISTS storage_node_state (
  agent_id TEXT PRIMARY KEY,
  desired_revision INTEGER NOT NULL DEFAULT 0,
  observed_revision INTEGER NOT NULL DEFAULT 0,
  observed TEXT NOT NULL DEFAULT '{}',
  observed_at TEXT NOT NULL DEFAULT '',
  last_sync_at TEXT NOT NULL DEFAULT '',
  next_retry_at TEXT NOT NULL DEFAULT '',
  retry_count INTEGER NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  last_operation_id TEXT NOT NULL DEFAULT '',
  reachable INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS storage_host_credentials (
  agent_id TEXT NOT NULL,
  hostnqn TEXT NOT NULL,
  secret TEXT NOT NULL,
  secret_hash TEXT NOT NULL,
  generation INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (agent_id, hostnqn)
);
ALTER TABLE operations ADD COLUMN operation_id TEXT;
ALTER TABLE operations ADD COLUMN agent_id TEXT;
ALTER TABLE operations ADD COLUMN resource_kind TEXT;
ALTER TABLE operations ADD COLUMN resource_id TEXT;
"""

_MIGRATIONS: dict[int, str] = {1: _SCHEMA_V1, 2: _SCHEMA_V2}


def db_path() -> Path:
    return settings.db_file


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _apply_migrations(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    applied = {row["version"] for row in conn.execute("SELECT version FROM schema_migrations")}
    for version in sorted(_MIGRATIONS):
        if version in applied:
            continue
        # executescript 会先隐式提交当前事务，逐条执行才能与迁移标记同事务
        for statement in (s.strip() for s in _MIGRATIONS[version].split(";")):
            if statement:
                conn.execute(statement)
        conn.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, datetime('now'))",
            (version,),
        )


def initialize() -> None:
    """建库建表（幂等）；库文件 0600。"""
    path = db_path()
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _apply_migrations(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    path.chmod(0o600)


@contextmanager
def transaction(path: Path | None = None):
    """短事务：BEGIN IMMEDIATE 串行化写者，退出时 commit/rollback 并关闭连接。"""
    conn = connect(Path(path) if path is not None else db_path())
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
