---
title: "Operations and Verification"
---

# Operations and Verification

The operation log endpoint is listed below, followed by a call sequence from health checks through disk creation to boot.

## GET /operations

### Description

Reads the Control Plane operation audit log. This endpoint provides an incremental query interface over the `operations` table in `state/kurrent.db`.

### Query Parameters

| Parameter | Required | Default | Description |
|---|---:|---|---|
| `since` | No | `0` | Only return records with `id > since`. |
| `before` | No | — | Only return records with `id < before`; used with `order=desc` to read an older page. |
| `limit` | No | `1000` | Maximum number of records to return. |
| `mac` | No | — | Only return operations of this device (MAC, normalized then filtered by the `mac` field before `limit` is applied); used for viewing device binding history. |
| `op` | No | — | Only return the given operation type (e.g. `platform.enroll`, `storage.resource.create.namespace`), filtered before `limit` is applied. |
| `operation_id` | No | — | Filter by operation ID to correlate pending and final records of one change across resources. |
| `agent_id` | No | — | Filter by storage-node Agent. |
| `resource_kind` | No | — | Filter by storage resource kind (`volume` / `port` / `subsystem` / `namespace` / `host` / `grant` / `port_link`). |
| `resource_id` | No | — | Filter by storage resource identifier. |
| `actor` | No | — | Filter by principal. |
| `status` | No | — | Filter by operation status (e.g. `ok` / `pending` / `partial` / `failed` / `skipped`). |
| `q` | No | — | Case-insensitive text filter across operation fields and payload, applied before `limit`. |
| `category` | No | — | Category filter: `worker` / `agent` / `other`; payload `worker_id` takes precedence over payload `agent` or the `agent_id` column, everything else is `other`; applied in SQL before `limit` and cursor pagination. |
| `order` | No | `asc` | `asc` returns records in write order; `desc` returns the latest page newest first, with `next_cursor` set to the newest record's `id`; pass the oldest record's `id` from the page as `before` to read older records. |

### curl

Read from the beginning:

```bash
curl -s "$BASE_URL/operations" \
  -H "Authorization: Bearer $TOKEN"
```

Incremental read:

```bash
curl -s "$BASE_URL/operations?since=10&limit=100" \
  -H "Authorization: Bearer $TOKEN"
```

Latest page (newest first):

```bash
curl -s "$BASE_URL/operations?limit=10&order=desc" \
  -H "Authorization: Bearer $TOKEN"
```

Older page (pass the oldest record's `id` from the previous page):

```bash
curl -s "$BASE_URL/operations?limit=10&order=desc&before=42" \
  -H "Authorization: Bearer $TOKEN"
```

Filter by operation type (platform enrollment records):

```bash
curl -s "$BASE_URL/operations?op=platform.enroll&order=desc" \
  -H "Authorization: Bearer $TOKEN"
```

### Example Success Response

```json
{
  "next_cursor": 5,
  "entries": [
    {
      "id": 1,
      "ts": "2026-07-27T14:20:00+00:00",
      "op": "create_worker",
      "status": "started",
      "worker_id": "0a1b2c3d4e5f",
      "client": "172.18.0.1"
    },
    {
      "id": 2,
      "ts": "2026-07-27T14:20:01+00:00",
      "op": "agent.create_disk",
      "status": "ok",
      "worker_id": "0a1b2c3d4e5f",
      "agent": "a1b2c3d4e5f6",
      "iqn": "iqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89"
    }
  ]
}
```

---

## Typical Test Sequence

It is recommended to verify in this order (all examples use `0a1b2c3d4e5f` and device `00:0c:29:b9:8b:2d`):

### Check Service Liveness

```bash
curl -s "$BASE_URL/healthz"
```

### Check Boot-Chain Status and Boot Variable Projection

```bash
curl -s "$BASE_URL/boot-assets" -H "Authorization: Bearer $TOKEN"
curl -s "$BASE_URL/boot-vars?mac=000c29b98b2d&hostname=worker-01"
curl -s "$BASE_URL/boot-vars?mac=000c29b98b2d&hostname=worker-01&format=json"
```

### Check Agent Configuration and Capabilities

Note: the `agents` table in `state/kurrent.db` is read from inside the Control Plane container. If an Agent is on the same host as the Control Plane, you cannot use `http://localhost:4840` because `localhost` inside the container points to the Control Plane container itself.

The default Compose file already configures:

```yaml
extra_hosts:
  - "host.docker.internal:host-gateway"
```

Therefore, for an Agent on the same host, configure it as:

```yaml
base_url: http://host.docker.internal:4840
```

```bash
curl -s "$BASE_URL/agents?live=true" \
  -H "Authorization: Bearer $TOKEN"
```

### Prepare the Device and Register the Worker

The device must enter the device pool first (automatic enrollment via the deployment enrollment window is described in [Boot and Device Admission](./boot.md); manual registration below):

```bash
curl -s -X POST "$BASE_URL/devices" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "mac": "00:0c:29:b9:8b:2d"
  }'
```

Then register the Worker and bind the device directly:

```bash
curl -s -X POST "$BASE_URL/workers" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "mac": "00:0c:29:b9:8b:2d"
  }'
```

The response returns the server-allocated `worker_id`; the examples below use `0a1b2c3d4e5f`.

At this point, the Worker is bound to the device but has no system disk (`state=registered`, `disks` is an empty array, `readiness=partial`).

### Create a System Disk for 0a1b2c3d4e5f (empty disk)

```bash
curl -s -X POST "$BASE_URL/workers/0a1b2c3d4e5f/luns/disk" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "type": "empty",
    "os": "ubuntu",
    "size": "40G"
  }'
```

After the disk is created, `state` transitions from `registered` to `ready`; the first disk automatically becomes `default_disk`, and the returned `os_tag` identifies that default boot disk.

### Set Default Boot Configuration (optional)

The first disk is already the default, so this call is normally unnecessary. For multiple disks or to override the menu item/timeout:

```bash
# disk = the os_tag returned by the disk-creation response (12 hex chars, precisely references a specific disk)
curl -s -X PUT "$BASE_URL/workers/0a1b2c3d4e5f/default-disk" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "disk": "5f1c2a3b4d5e"
  }'
```

`/boot-vars` will now return `menu-default=boot-os` (the MAIN MENU OS item has converged to a single generic item). See [setting the default disk](./disks.md) for examples of setting menu items and timeout.

### Query Worker Inventory

```bash
curl -s "$BASE_URL/workers/0a1b2c3d4e5f" \
  -H "Authorization: Bearer $TOKEN"
```

### Query Real-Time Status

```bash
curl -s "$BASE_URL/workers/0a1b2c3d4e5f/status" \
  -H "Authorization: Bearer $TOKEN"
```

### Delete Worker, Keeping the Empty Disk File

```bash
curl -s -X DELETE "$BASE_URL/workers/0a1b2c3d4e5f?delete_disk=false" \
  -H "Authorization: Bearer $TOKEN"
```

Deletion also unbinds the device (returns it to the pool without revoking it) and clears the Worker’s credential entries; keeping the `.img` supports the workflow where you create an empty disk, then manually rename it to a master image.

---
