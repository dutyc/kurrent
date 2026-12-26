---
title: "Control Plane Status"
---

# Control Plane Status

A read-only aggregate snapshot endpoint for management interfaces, CLIs and automation clients to poll with standard HTTP.

## GET /status

### Description

Returns a snapshot of the control plane’s current state: Workers, device pool, Agents (including live probing), boot-chain assets, deployment enrollment window and the latest 10 operations. The endpoint is read-only: it writes no ledgers and records no operation audit entries; Agent entries use the existing query semantics and contact registered, enabled Agents (`/healthz` and `/capabilities`).

Requires management-plane authentication with principal class `human` or `automation` (same as `/config` and `/settings/*`).

- When an individual component query fails, that field is `null` and the reason is placed in `errors`; other components are still returned, with no fabricated defaults.
- The response carries `ETag` (a stable content-derived version identifier, formatted as the quoted `revision`) and `Cache-Control: private, no-cache`.
- When a request includes `If-None-Match` matching the current `ETag`, the server returns `304 Not Modified` with an empty body; the client reuses its previous snapshot. Weak prefixes (`W/`), comma-separated lists and `*` are supported.
- `revision` excludes `observed_at` and per-second countdown fields such as `enrollment_window.remaining_seconds`; while a window is open the response still includes `remaining_seconds`, and unchanged content keeps returning `304`.
- This is a standard REST conditional-query contract. Clients poll at a fixed interval (the WebUI uses 15 seconds); no WebSocket/SSE or frontend-specific message protocol is involved.

### curl

```bash
curl -s -D - "$BASE_URL/status" \
  -H "Authorization: Bearer $TOKEN"
```

Save the `ETag` response header and send a conditional request:

```bash
curl -s -D - "$BASE_URL/status" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'If-None-Match: "<revision>"'
```

When the content is unchanged, the server returns `304` with no body.

### Successful Response

```json
{
  "observed_at": "2026-12-19T10:00:00+00:00",
  "revision": "3f2c...",
  "workers": [
    {
      "hostname": "",
      "arch": "x86_64",
      "state": "registered",
      "cd": "",
      "disks": [],
      "boot": {},
      "default_disk": null,
      "menu_default": null,
      "worker_id": "0a1b2c3d4e5f",
      "mac": null,
      "bound_device": null,
      "readiness": "idle"
    }
  ],
  "devices": [
    {
      "mac": "00:0c:29:b9:8b:2d",
      "uuid": null,
      "state": "pooled",
      "bound_worker_id": null,
      "identity": null,
      "attestation": {"state": "unproven", "last_at": null, "last_reason": null},
      "source": "manual",
      "fingerprint": {},
      "boot_firmware": "snponly",
      "first_seen": "2026-12-19T09:58:00+00:00",
      "last_seen": null,
      "pcr_baseline": null
    }
  ],
  "agents": [
    {
      "id": "a1b2c3d4e5f6",
      "base_url": "https://192.168.80.3:4840",
      "enabled": true,
      "role": {"disk": true, "cd": false},
      "tags": ["storage"],
      "health": "ok",
      "capabilities": {"backend": "nvmet"}
    }
  ],
  "boot_assets": {
    "firmware": [
      {
        "path": "/tftp/snponly.efi",
        "host_path": "tftp/snponly.efi",
        "status": "missing",
        "mode": "uefi",
        "label": "UEFI",
        "file": "snponly.efi",
        "tag": "efi64"
      }
    ],
    "stage2": [
      {"path": "/tftp/boot.ipxe", "host_path": "tftp/boot.ipxe", "status": "missing", "file": "boot.ipxe"}
    ],
    "menu": {"status": "unavailable", "items": 0},
    "ipv6": {"bootfile_urls": []},
    "secureboot": {
      "present": false,
      "status": "missing",
      "manifest_present": false,
      "manifest_matches": false,
      "noshell_matches": false,
      "signer": null,
      "signer_present": false,
      "built_at": null,
      "upstream_commit": null,
      "tofu": null,
      "boot_https_port": 4443,
      "port_matches": false,
      "boot_ca_present": true,
      "boot_ca_sha256": "<sha256>",
      "boot_ca_matches": false,
      "controller_source": null,
      "controller": null,
      "controller_url_host": null,
      "controller_matches": false,
      "declared_boot_ips": ["127.0.0.1"],
      "artifacts": {
        "snponly": {"file": "snponly-sb.efi", "path": "/tftp/secureboot/snponly-sb.efi", "present": false, "sha256": null, "size": null, "sha256_matches": false, "size_matches": false, "matches": false},
        "ipxe": {"file": "ipxe-sb.efi", "path": "/tftp/secureboot/ipxe-sb.efi", "present": false, "sha256": null, "size": null, "sha256_matches": false, "size_matches": false, "matches": false}
      },
      "noshell_artifacts": {}
    }
  },
  "enrollment_window": {
    "open": false,
    "opened_at": null,
    "ttl_minutes": null,
    "closes_at": null,
    "remaining_seconds": 0,
    "max_devices": null,
    "admitted": 0,
    "remaining_devices": null,
    "quota_exhausted": false,
    "platform_enrolled": [],
    "limits": {"ttl_minutes_min": 1, "ttl_minutes_max": 60, "max_devices": 1000}
  },
  "recent_operations": [
    {"id": 2, "ts": "2026-12-19T09:59:00+00:00", "op": "workers.write", "status": "ok"}
  ],
  "errors": {}
}
```

### Field Reference

| Field | Description |
|---|---|
| `observed_at` | Snapshot generation time (ISO 8601); absent from `304` responses, where the client keeps its previous timestamp |
| `revision` | SHA-256 of the canonical JSON of the snapshot content (excluding `observed_at` and `enrollment_window.remaining_seconds`); equal to the unquoted `ETag` value |
| `workers` | Worker list (same projection as `GET /workers`); `null` on failure |
| `devices` | Full device-pool list (same projection as `GET /devices?state=all`); `null` on failure |
| `agents` | Agent list with live probing (same projection as `GET /agents?live=true`; per-Agent probe failures remain in each entry’s `health` / `error`); `null` on failure |
| `boot_assets` | Boot-chain asset inventory (same projection as `GET /boot-assets`); `null` on failure |
| `enrollment_window` | Deployment enrollment window status (same projection as `GET /settings/enrollment-window`, including dynamic fields such as `remaining_seconds`); `null` on failure |
| `recent_operations` | Latest 10 operation entries (newest `id` first; same projection as `entries` from `GET /operations?limit=10&order=desc`); `null` on failure |
| `errors` | Component-name to error-message map; keys are `workers` / `devices` / `agents` / `boot_assets` / `enrollment_window` / `recent_operations`; empty object when nothing failed |

### Common Errors

| HTTP Status | Common Causes |
|---:|---|
| `304` | `If-None-Match` matches the current `ETag`; content unchanged, empty body |
| `401` | Missing or invalid credentials |
| `403` | Principal-class mismatch or unauthorized access |

Individual component failures do not return 5xx; the component is `null` and explained in `errors`.
