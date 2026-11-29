"""设备台账：绑定关系唯一权威为 devices.bound_worker_id。"""

import json

from .models import Device
from .tx import tx


def _row(row) -> dict:
    return {
        "mac": row["mac"],
        "uuid": row["uuid"],
        "state": row["state"],
        "bound_worker_id": row["bound_worker_id"],
        "identity": json.loads(row["identity"]),
        "attestation": json.loads(row["attestation"]),
        "source": row["source"],
        "fingerprint": json.loads(row["fingerprint"] or "{}"),
        "boot_firmware": row["boot_firmware"],
        "first_seen": row["first_seen"],
        "last_seen": row["last_seen"],
        "pcr_baseline": json.loads(row["pcr_baseline"]) if row["pcr_baseline"] else None,
    }


def load(conn=None) -> dict[str, Device]:
    with tx(conn) as c:
        rows = c.execute("SELECT * FROM devices").fetchall()
    return {row["mac"]: _row(row) for row in rows}


def get(mac: str, conn=None) -> Device | None:
    with tx(conn) as c:
        row = c.execute("SELECT * FROM devices WHERE mac=?", (mac,)).fetchone()
    return _row(row) if row is not None else None


def upsert(device: Device, conn=None) -> None:
    with tx(conn) as c:
        _upsert(c, device)


def _upsert(c, device: Device) -> None:
    c.execute(
        "INSERT INTO devices(mac, uuid, state, bound_worker_id, identity, attestation, source, "
        "fingerprint, boot_firmware, first_seen, last_seen, pcr_baseline) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(mac) DO UPDATE SET uuid=excluded.uuid, state=excluded.state, "
        "bound_worker_id=excluded.bound_worker_id, identity=excluded.identity, "
        "attestation=excluded.attestation, source=excluded.source, "
        "fingerprint=excluded.fingerprint, boot_firmware=excluded.boot_firmware, "
        "first_seen=excluded.first_seen, last_seen=excluded.last_seen, "
        "pcr_baseline=excluded.pcr_baseline",
        (
            device["mac"],
            device.get("uuid"),
            device.get("state", ""),
            device.get("bound_worker_id"),
            json.dumps(device.get("identity", {}), ensure_ascii=False),
            json.dumps(device.get("attestation", {}), ensure_ascii=False),
            device.get("source", ""),
            json.dumps(device.get("fingerprint") or {}, ensure_ascii=False),
            device.get("boot_firmware", "snponly"),
            device.get("first_seen"),
            device.get("last_seen"),
            json.dumps(device["pcr_baseline"], ensure_ascii=False)
            if device.get("pcr_baseline") else None,
        ),
    )


def delete(mac: str, conn=None) -> None:
    with tx(conn) as c:
        c.execute("DELETE FROM devices WHERE mac=?", (mac,))


def unbind_worker(worker_id: str, conn=None) -> None:
    with tx(conn) as c:
        c.execute("UPDATE devices SET bound_worker_id=NULL WHERE bound_worker_id=?", (worker_id,))


def save(data: dict[str, dict], conn=None) -> None:
    with tx(conn) as c:
        for device in data.values():
            _upsert(c, device)
        macs = list(data)
        if macs:
            placeholders = ",".join("?" for _ in macs)
            c.execute(f"DELETE FROM devices WHERE mac NOT IN ({placeholders})", macs)
        else:
            c.execute("DELETE FROM devices")
