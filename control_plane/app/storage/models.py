"""行级实体模型（repository 的返回边界）。

行形状以列名为键；JSON 文本列在 repository 边界解析为对象。
表结构见 storage/db.py，列即权威。
"""

from typing import Any, TypedDict


class Worker(TypedDict, total=False):
    hostname: str
    arch: str
    state: str
    cd: str
    disks: list[dict[str, Any]]
    boot: dict[str, Any]
    default_disk: str | None
    menu_default: str | None


class Device(TypedDict, total=False):
    mac: str
    uuid: str | None
    state: str
    bound_worker_id: str | None
    identity: dict[str, Any]
    attestation: dict[str, Any]
    source: str
    fingerprint: str
    boot_firmware: str
    first_seen: str | None
    last_seen: str | None
    pcr_baseline: str | None


class Agent(TypedDict, total=False):
    base_url: str
    role: dict[str, bool]
    storager_ip: str
    tags: list[str]
    enabled: bool
    remark: str


class Credential(TypedDict, total=False):
    secret: str
    secret_hash: str
    created_at: str
    updated_at: str
    rotated_at: str | None
    generation: int


class CredentialPush(TypedDict, total=False):
    worker_id: str
    agent_id: str
    secret_hash: str
    generation: int
    result: str
    updated_at: str
    error: str


class MasterTag(TypedDict, total=False):
    os: str
    os_version: str
    remark: str


class User(TypedDict, total=False):
    cn: str
    groups: list[str]


class Session(TypedDict, total=False):
    user: str
    groups: list[str]
    scopes: list[str]
    created_at: str
    last_seen: str
    expires_at: str
    cert_fp: str
