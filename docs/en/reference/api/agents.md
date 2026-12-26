---
title: "Agents and Storage"
---

# Agents and Storage

Storage nodes register as Agents. The endpoints below cover the Agent ledger, master tags, LUNs/targets and the master image list.

## GET /agents

### Description

Lists Agents configured in the `agents` table in `state/kurrent.db`. By default, it also probes each Agent’s `/healthz` and `/capabilities` in real time.

`health` has three states: `ok` (healthy); `degraded` (the agent is up but the data plane is not ready — for the nvmet backend this means the host service is unreachable or configfs is not ready; the reason is in `error`); `error` (agent unreachable or capability probing failed). With `live=false` no probing is done and `health` is absent.

Identity layering: `id` is the machine identity and accepts only 12 lowercase hex characters (same form as the disk `os_tag`; allocated by the control plane at bootstrap-token issuance and written by join to `storager/state/agent.id` under the node state root, auto-registered at enroll; manual registration uses `POST /agents`); `remark` is a human label owned by the control-plane ledger, shown on the WebUI card and editable in the edit form or via `PUT /agents/{agent_id}`.

### Query Parameters

| Parameter | Required | Default | Description |
|---|---:|---|---|
| `live` | No | `true` | Whether to probe Agent status and capabilities in real time. |

### curl

Live probe:

```bash
curl -s "$BASE_URL/agents?live=true" \
  -H "Authorization: Bearer $TOKEN"
```

Configuration only, no probing:

```bash
curl -s "$BASE_URL/agents?live=false" \
  -H "Authorization: Bearer $TOKEN"
```

### Example Success Response

```json
[
  {
    "id": "a1b2c3d4e5f6",
    "base_url": "https://10.0.0.11:4840",
    "role": {
      "disk": true,
      "cd": false
    },
    "enabled": true,
    "tags": ["storage"],
    "remark": "primary storage node",
    "health": "ok",
    "capabilities": {
      "backend": "nvmet",
      "cd": false,
      "persistent": "host-native configfs (nvmet-host service)",
      "configfs": "/sys/kernel/config/nvmet",
      "port": {
        "port_id": 1,
        "trtype": "tcp",
        "trsvcid": "4421",
        "tsas": "tls1.3",
        "ready": true
      },
      "base_nqn": "nqn.2026-07.com.kurrent",
      "fs_type": "btrfs",
      "clone": "reflink (FICLONE; xfs requires the reflink feature enabled) -> shutil.copy fallback",
      "empty_disk": "truncate (sparse)"
    }
  }
]
```

---

## POST /agents

### Description

Registers a new Agent: writes to the `agents` table in `state/kurrent.db` and takes effect immediately (the Agent will be included in disk creation / mount scheduling). Duplicate `id` registration returns `409`.

**Recommended flow**: first fill in the API address in the WebUI (or use `POST /agents/probe`, see this section) and probe to automatically obtain role, tags, data-plane address, etc. After confirming, call this endpoint to complete registration. Direct full-parameter submission is also supported.

### Request Body Fields

| Field | Required | Description |
|---|---:|---|
| `id` | Yes | Machine identity: 12 lowercase hex characters; put descriptive names in `remark`. |
| `base_url` | Yes | Agent Control Plane API address; an absolute http(s) URL without userinfo, query or fragment, with IPv6 hosts bracketed and any trailing `/` removed. The Agent serves HTTPS (mTLS), so probing and calls require `https://`. |
| `storager_ip` | No | Data-plane address (IPv4/IPv6 literal or hostname; literals cannot have a zone id, be IPv4-mapped IPv6, or be loopback, unspecified, link-local or multicast); a literal's address family selects whether the node's protected data-plane port binds `0.0.0.0` or `::`. Falls back to the hostname of `base_url` if omitted (usable for iSCSI backends; nvmet boot requires a literal IP). |
| `role` | No | Roles: `disk` = can create system disks (storage node), `cd` = can mount ISOs (optical drive node). Default `{disk: false, cd: false}`. |
| `tags` | No | Free-form tag array (e.g., `storage` / `rack-a3`), for **human annotation / display only**. It does not participate in `/boot-vars` separator derivation (the backend type is resolved by `/boot-vars` querying the Agent’s `/capabilities` in real time, see [Boot chain](./boot.md)). |
| `enabled` | No | Whether the Agent is enabled. `false` = **drain**: no new disks accepted (always 409), existing disks keep serving and booted devices are unaffected. Default `true`. |
| `remark` | No | Human label (display-only), empty string by default. Nicknames belong to the control-plane ledger: enroll does not write it, so set it after registration by hand or via `PUT /agents/{agent_id}`. |

### curl

```bash
curl -s -X POST "$BASE_URL/agents" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "id": "c3d4e5f60123",
    "base_url": "https://192.168.1.20:4840",
    "storager_ip": "192.168.1.6",
    "role": {"disk": true, "cd": false},
    "tags": ["storage"],
    "enabled": true,
    "remark": "storage node 02"
  }'
```

### Success Response (201)

```json
{
  "id": "c3d4e5f60123",
  "base_url": "https://192.168.1.20:4840",
  "storager_ip": "192.168.1.6",
  "role": {"disk": true, "cd": false},
  "enabled": true,
  "tags": ["storage"],
  "remark": "storage node 02"
}
```

### Error Responses

| Status Code | Scenario |
|---|---|
| `400` | Invalid `id` format / `base_url` is not a valid absolute http(s) URL / invalid `storager_ip` |
| `409` | Agent `id` already exists |

---

## POST /agents/probe

### Description

Probes an Agent and auto-derives registration parameters (**read-only preview, no files are written**): calls the Agent’s `/healthz` and `/capabilities` over mTLS (the Control Plane’s client certificate, bound to the internal CA), and derives:

| Parameter | Derivation Rule |
|---|---|
| `role.disk` | Always `true` (Agent is a storage node) |
| `role.cd` | From `capabilities.cd` |
| `tags` | `["storage"]` (human tags only; the backend type is **not written into tags** — it is returned separately as the `backend` field and resolved by `/boot-vars` querying `/capabilities` in real time) |
| `storager_ip` | Falls back to `base_url` hostname if not provided |

### Request Body Fields

| Field | Required | Description |
|---|---:|---|
| `base_url` | Yes | Agent Control Plane API address; an absolute http(s) URL without userinfo, query or fragment, with IPv6 hosts bracketed. The Agent serves HTTPS (mTLS), so probing requires `https://`. |
| `agent_id` | No | When set, pins the peer serving certificate CN to `agent-<id>`; without it the peer must still present an `agent-<12 lowercase hex>` certificate. |

### curl

```bash
curl -s -X POST "$BASE_URL/agents/probe" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"base_url": "https://192.168.1.20:4840"}'
```

### Success Response

```json
{
  "base_url": "https://192.168.1.20:4840",
  "role": {"disk": true, "cd": false},
  "tags": ["storage"],
  "storager_ip": "192.168.1.20",
  "enabled": true,
  "backend": "nvmet",
  "fs_type": "btrfs",
  "base_nqn": "nqn.2026-07.com.kurrent",
  "clone": "reflink (FICLONE; xfs requires the reflink feature enabled) -> shutil.copy fallback",
  "empty_disk": "truncate (sparse)",
  "persistent": "host-native configfs (nvmet-host service)"
}
```

### Error Responses

| Status Code | Scenario |
|---|---|
| `400` | `base_url` is not a valid absolute http(s) URL |
| `502` | Agent unreachable (`/healthz` failed) or `/capabilities` call failed (e.g., mTLS client certificate not issued by the Control Plane CA) |

---

## PUT /agents/{agent_id}

### Description

Updates an existing Agent: overwrites the corresponding entry in the `agents` table in `state/kurrent.db` and takes effect immediately (disk creation / mount scheduling uses the new configuration). The `id` cannot be changed (taken from the path parameter).

Use cases: disable/enable a node (drain), data-plane address migration, remark and role adjustments. `base_url` is maintained by an administrator (auto-registered nodes included): it is the target for credential delivery and serving-certificate verification, and the control plane switches to the new address immediately after `PUT`; the serving certificate SAN is re-signed from the registered value at the node's next enroll/renew. The address reported by the node on enroll/renew is **not written back to the registry**; a mismatch with the registered host only records an `agent.address.drift` audit entry (see [Identity and PKI](./identity.md)).

### Request Body Fields

| Field | Required | Description |
|---|---:|---|
| `base_url` | Yes | Agent Control Plane API address; an absolute http(s) URL without userinfo, query or fragment, with IPv6 hosts bracketed and any trailing `/` removed. The Agent serves HTTPS (mTLS), so probing and calls require `https://`. |
| `storager_ip` | No | Data-plane address (IPv4/IPv6 literal or hostname; literals cannot have a zone id, be IPv4-mapped IPv6, or be loopback, unspecified, link-local or multicast); a literal's address family selects whether the protected data-plane port binds `0.0.0.0` or `::`. Falls back to the hostname of `base_url` if omitted (usable for iSCSI backends; nvmet boot requires a literal IP). |
| `role` | No | Roles: `disk` = can create system disks, `cd` = can mount ISOs. Default `{disk: false, cd: false}`. |
| `tags` | No | Free-form tag array (human annotations only). |
| `enabled` | No | Whether the Agent is enabled. `false` = **drain**: no new disks accepted (always 409), existing disks keep serving and booted devices are unaffected. Default `true`. |
| `remark` | No | Human label (display-only). Full-overwrite semantics — an empty string clears it. |

### curl

```bash
curl -s -X PUT "$BASE_URL/agents/c3d4e5f60123" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "base_url": "https://192.168.1.20:4840",
    "storager_ip": "192.168.1.8",
    "role": {"disk": true, "cd": false},
    "tags": ["storage"],
    "enabled": true,
    "remark": "standby storage node"
  }'
```

### Success Response (200)

```json
{
  "id": "c3d4e5f60123",
  "base_url": "https://192.168.1.20:4840",
  "storager_ip": "192.168.1.8",
  "role": {"disk": true, "cd": false},
  "enabled": true,
  "tags": ["storage"],
  "remark": "standby storage node"
}
```

### Error Responses

| Status Code | Scenario |
|---|---|
| `400` | `base_url` is not a valid absolute http(s) URL |
| `404` | Agent `id` not found |
| `404` | Agent not found |

> **Probing during edit**: In edit scenarios, it is recommended to first call `POST /agents/probe` to verify the address is reachable before saving. The probe authenticates with the Control Plane’s mTLS client certificate (identity bound to the component CA) — no token is required.

---

## Master Tags (/agents/{agent_id}/masters/{master_name}/tag)

### Overview

Master tags are control-plane annotations (the `masters` table in `state/kurrent.db`) — `os` / `os_version` are **annotation-only** (for human understanding, no whitelist validation):

- There is no valid OS set: disk creation `os` is a free string, and multiple versions of the same OS are distinguished by the disk-level `os_tag` (a 12-hex random identifier, the data-plane unique key). Master tags only associate a master name with an OS/version.
- **Tagging does not verify that the master exists** (an Agent may be offline; the ledger is authoritative); `/masters` attaches `os` / `os_version` to tagged entries only.
- When creating a disk from a master, the WebUI auto-fills the tag (annotation, editable); clearing a tag only affects future disk creation.

### PUT (register / update)

| Field | Required | Description |
|---|---:|---|
| `os` | Yes | OS annotation (free string, lowercased; for human understanding, not a data-plane identifier) |
| `os_version` | No | Version annotation, defaults to `''` (no version) |

#### curl

```bash
curl -s -X PUT "$BASE_URL/agents/a1b2c3d4e5f6/masters/_tpl_ubuntu_2404.img/tag" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "os": "ubuntu",
    "os_version": "24.04"
  }'
```

#### Success response

```json
{ "agent": "a1b2c3d4e5f6", "name": "_tpl_ubuntu_2404.img", "os": "ubuntu", "os_version": "24.04" }
```

### DELETE (clear)

```bash
curl -s -X DELETE "$BASE_URL/agents/a1b2c3d4e5f6/masters/_tpl_ubuntu_2404.img/tag" \
  -H "Authorization: Bearer $TOKEN"
```

Returns `{ "agent": ..., "name": ..., "removed": true|false }` (`removed=false` = there was no tag to begin with).

### Error Responses

| Status Code | Scenario |
|---:|---|
| `400` | `os` empty / illegal characters; `os_version` contains illegal characters |
| `401` | Missing or invalid Token |
| `404` | Agent not found |

## DELETE /agents/{agent_id}

### Description

Removes the Agent’s registry entry (the `agents` table in `state/kurrent.db`) and cleans up its master tags (the `masters` table in `state/kurrent.db`). **Control-plane records only — nothing is blocked and no certificates/running LUNs on the node are touched**.

Semantics: the deletion is **soft** — while the node keeps running, the next renewal re-registers a missing identity (the address comes from the value the node reports); to truly decommission a node, act on the **node side** (stop the containers / remove the declaration). Side effect: after the registry entry is removed, disks still hosted on that node cannot have their boot addresses projected until the node re-registers (the registry is the knowledge); the response reports this via `disks_hosted` / `affected_workers` (informational only, not blocking).

### curl

```bash
curl -s -X DELETE "$BASE_URL/agents/a1b2c3d4e5f6" \
  -H "Authorization: Bearer $TOKEN"
```

### Successful response

```json
{ "deleted": "a1b2c3d4e5f6", "master_tags_removed": false, "disks_hosted": 3, "affected_workers": ["0a1b2c3d4e5f", "1a2b3c4d5e6f"] }
```

### Common errors

| HTTP status | Common cause |
|---:|---|
| `401` | Missing or wrong token |
| `404` | Agent does not exist |

## NVMe-oF Resource Management (nvmet primary path)

### Description

The control plane models the NVMe-oF export objects of the nvmet backend as constrained first-class resources: `volume`, `port`, `subsystem`, `namespace`, `host`, `grant`, and `port_link`. Desired state is stored in the SQLite table `storage_resources`, converged to the node `nvmet-host` through a full Agent snapshot, and compared with the observed topology read back from the node. System-disk provisioning composes system-owned resources on the same resource path, sharing convergence, reconciliation, and operation audit with manually managed resources.

Write endpoints require an admin principal; read endpoints allow authenticated principals. Every resource is identified by `(agent_id, kind, resource_id)`:

| kind | resource_id |
|---|---|
| `volume` | Volume name (image filename) |
| `port` | `port_id` |
| `subsystem` | `nqn` |
| `namespace` | `nqn/nsid` |
| `host` | `hostnqn` |
| `grant` | `nqn/hostnqn` |
| `port_link` | `port_id/nqn` |

Ownership is expressed by `owner_kind` and `owner`:

- `operator`: resources managed by operators through these endpoints; create, update, and delete are allowed.
- `system:<worker_id>` (displayed as `system`): volumes, subsystems, namespaces, hosts, grants, and port links created by the system-disk workflow; configuration is read-only and changes follow the Worker and system-disk workflow.
- `foreign`: objects present on the node without a desired record in the control plane; they can be adopted into operator management with `adopt` or removed by writing a delete tombstone with `discard`.

The default data-plane port (`capabilities.port.port_id`, port `4421`) is a built-in protected port displayed as `system`; these endpoints cannot modify or delete it. Its bind address family is selected by the node's `spec.agent.storagerIp`: IPv4 nodes use `ipv4` / `0.0.0.0`, IPv6 nodes use `ipv6` / `::`; port projection and WebUI display use the same `adrfam` / `traddr` fields.

Resource states (`state`):

| State | Meaning |
|---|---|
| `synced` | Desired and actual state match |
| `pending` | Desired state recorded, not yet confirmed by the node |
| `error` | The latest convergence attempt failed; `error` gives the reason |
| `deleting` | Delete tombstone written, waiting for the node to confirm absence |
| `stale` | Node unreachable; `actual` holds the latest observation |
| `credential_missing` | Host credential is unissued, revoked, or missing locally |
| `foreign` | Present on the node with no desired record |

Deletion honors reference constraints and returns `409` while referenced: a volume cannot be referenced by a namespace; a subsystem cannot be referenced by a namespace, grant, or port link; a port cannot be referenced by a port link; a host cannot be referenced by a grant. Deletion converges in dependency order and removes an object only after all references are cleared.

Each write operation generates an `operation_id`, records `pending` first, and records final `ok` / `partial` / `failed` after convergence. Operation records contain redacted before/after summaries, trigger source, and per-step results, and can be queried through the node `operations` endpoint or filtered from `/operations`. Write requests trigger one synchronous convergence attempt; when the node is offline or convergence fails, the response returns `status=failed` or `partial` with `error`, desired state is retained, and background reconciliation retries with backoff. DHHC-1 secrets and TLS PSKs are write-only; responses, operation records, and logs never echo them.

### GET /agents/{agent_id}/nvmeof

Reads node capabilities, synchronization state, desired and actual resources, and sessions.

#### Example Success Response

```json
{
  "agent_id": "a1b2c3d4e5f6",
  "backend": "nvmet",
  "permissions": {"can_write": true},
  "node": {
    "desired_revision": 3,
    "observed_revision": 3,
    "reachable": true,
    "stale": false,
    "synced": true,
    "last_error": "",
    "last_operation_id": "op-2026-12-16T10:00:00-0001",
    "executor": {"applied_revision": 3, "last_result": {"status": "ok", "steps": []}}
  },
  "resources": {
    "volumes": [
      {
        "kind": "volume", "id": "data-01.img",
        "spec": {"name": "data-01.img", "size": "10G", "master": ""},
        "owner": "operator", "owner_kind": "operator", "owner_ref": "",
        "generation": 1, "deleted": false, "state": "synced",
        "error": "", "desired": true, "foreign": false,
        "allowed_actions": ["remove"], "blocked_actions": {"adopt": "not_foreign", "discard": "not_foreign", "kick": "not_subsystem", "set_credential": "not_host"},
        "actual": {"name": "data-01.img", "size": 10737418240}
      }
    ],
    "ports": [], "subsystems": [], "namespaces": [],
    "hosts": [], "grants": [], "port_links": []
  },
  "sessions": [
    {"subsystem": "nqn.2026-07.com.kurrent:data-01", "controller": "c1"}
  ]
}
```

Top-level `permissions.can_write` reports whether the current identity may perform write actions. Resource fields: `kind`, `id`, `spec` (the host `secret` is never returned), `owner`, `owner_kind`, `owner_ref`, `generation`, `deleted`, `state`, `error`, `actual` (observed state), `desired`, `foreign`, `allowed_actions[]`, and `blocked_actions{}` (action → stable reason code); protected ports carry `protected: true`, and hosts carry `credential_source` plus `credential_generation` when issued. Actions are `remove`, `adopt`, `discard`, `kick`, `set_credential`; reason codes include `not_admin`, `system_managed`, `not_managed`, `not_foreign`, `deleting`, `protected`, `referenced`, `credential_managed_by_worker`, `not_local_credential`, `node_unreachable`, `parent_not_operator`, `parent_missing`. Expected-state actions such as `remove`, `adopt`, `discard`, and `set_credential` remain available when the node is unreachable (matching the write paths); real-time actions such as `kick` require the node to be reachable.

### Resource Write Endpoints and Request Bodies

Successful writes return a common envelope:

```json
{
  "operation_id": "op-2026-12-16T10:00:00-0001",
  "status": "ok",
  "error": "",
  "steps": [],
  "resource": {"kind": "subsystem", "id": "nqn.2026-07.com.kurrent:data-01", "state": "synced"}
}
```

Delete responses omit `resource` and return `resource_id`; on failure `status` is `failed` or `partial` and `error` gives the reason. A missing Agent returns `404 agent not found`; invalid parameters return `400`; an existing resource, protected port, or reference conflict returns `409`.

| Method and Path | Request Body | Description |
|---|---|---|
| `POST /agents/{agent_id}/nvmeof/volumes` | `{name, size?, master?}`, either `size` or `master` | Create a volume; `master` clones a master image and `size` creates an empty sparse disk; the volume name must not contain `_tpl_` |
| `DELETE /agents/{agent_id}/nvmeof/volumes/{name}` | — | Delete a volume; returns 409 while referenced by a namespace |
| `POST /agents/{agent_id}/nvmeof/ports` | `{port_id, trsvcid, traddr?, adrfam?}` | Create a TLS 1.3 port; `adrfam` is `ipv4` or `ipv6`, `traddr` defaults to `0.0.0.0` or `::`; the protected default port uses the same projection but is not changed through this endpoint |
| `DELETE /agents/{agent_id}/nvmeof/ports/{port_id}` | — | Delete a port; returns 409 for the default port or while referenced by a port link |
| `POST /agents/{agent_id}/nvmeof/subsystems` | `{nqn}` | Create a subsystem with strict host ACL and no implicit port attachment |
| `DELETE /agents/{agent_id}/nvmeof/subsystems/{nqn}` | — | Delete a subsystem; returns 409 while namespaces, grants, or port links exist |
| `POST /agents/{agent_id}/nvmeof/subsystems/{nqn}/namespaces` | `{nsid, volume}` | Create a namespace; `nsid` is a positive integer and `volume` must exist |
| `DELETE /agents/{agent_id}/nvmeof/subsystems/{nqn}/namespaces/{nsid}` | — | Delete a namespace |
| `POST /agents/{agent_id}/nvmeof/hosts` | `{hostnqn, secret?, generate_secret?, credential_source?}` | Create a host; `secret` is an external write-only DHHC-1 key, `generate_secret: true` asks the control plane to generate one; they are mutually exclusive and `generate_secret` applies only to `credential_source=local`; local hosts need exactly one; `credential_source` is `local` or `worker:<id>` |
| `PUT /agents/{agent_id}/nvmeof/hosts/{hostnqn}/credential` | `{secret}` | Rotate a local host credential and the derived TLS PSK; worker-owned hosts return 409 |
| `POST /agents/{agent_id}/nvmeof/hosts/{hostnqn}/credential/generate` | — | Generate and set a new local host DHHC-1 key in the control plane (no body, never returns plaintext); worker-owned hosts return 409 |
| `DELETE /agents/{agent_id}/nvmeof/hosts/{hostnqn}` | — | Delete a host; returns 409 while referenced by a grant |
| `PUT /agents/{agent_id}/nvmeof/subsystems/{nqn}/hosts/{hostnqn}` | — | Grant a host access to a subsystem |
| `DELETE /agents/{agent_id}/nvmeof/subsystems/{nqn}/hosts/{hostnqn}` | — | Revoke a grant |
| `PUT /agents/{agent_id}/nvmeof/ports/{port_id}/subsystems/{nqn}` | — | Attach a subsystem to a port |
| `DELETE /agents/{agent_id}/nvmeof/ports/{port_id}/subsystems/{nqn}` | — | Detach a subsystem from a port |

#### curl Examples

```bash
# Create an empty volume
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/volumes" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "data-01.img", "size": "10G"}'

# Create a subsystem and namespace
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/subsystems" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"nqn": "nqn.2026-07.com.kurrent:data-01"}'
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/subsystems/nqn.2026-07.com.kurrent:data-01/namespaces" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"nsid": 1, "volume": "data-01.img"}'

# Create a host (read the secret from a file to keep it out of shell history)
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/hosts" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"hostnqn\": \"nqn.2026-07.com.example:client-01\", \"secret\": \"$(cat /secure/dhhc1.key)\"}"

# Grant access and attach the port
curl -s -X PUT "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/subsystems/nqn.2026-07.com.kurrent:data-01/hosts/nqn.2026-07.com.example:client-01" \
  -H "Authorization: Bearer $TOKEN"
curl -s -X PUT "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/ports/3/subsystems/nqn.2026-07.com.kurrent:data-01" \
  -H "Authorization: Bearer $TOKEN"
```

### Recovery Actions

| Method and Path | Description |
|---|---|
| `POST /agents/{agent_id}/nvmeof/retry` | Run one reconciliation immediately, ignoring the background backoff interval |
| `POST /agents/{agent_id}/nvmeof/subsystems/{nqn}/kick` | Drop existing controller connections of a subsystem to trigger a host reconnect |

Recovery actions are available to admin principals and apply to both operator and system resources. `kick` returns `{operation_id, status, result}`; failures pass through the Agent error and are audited.

### Adopting and Discarding Unmanaged Node Objects

| Method and Path | Request Body | Description |
|---|---|---|
| `POST /agents/{agent_id}/nvmeof/adopt` | `{kind, id, secret?, credential_source?}` | Adopt a foreign object into operator desired state; adopting a host with `local` credentials requires a DHHC-1 `secret`; returns 201 |
| `POST /agents/{agent_id}/nvmeof/discard` | `{kind, id}` | Write a delete tombstone for a foreign object without adopting it and converge deletion; managed objects return 409 |

### GET /agents/{agent_id}/nvmeof/operations

Reads operation records for a node, with the same filter fields as `/operations`.

#### Query Parameters

| Parameter | Required | Default | Description |
|---|---:|---|---|
| `since` | No | `0` | Only return records with `id > since` |
| `before` | No | — | Only return records with `id < before`; used with `order=desc` to read an older page |
| `limit` | No | `200` | Maximum number of records, minimum 0 |
| `order` | No | `desc` | `asc` returns write order; `desc` returns the latest page newest first; pass the oldest record's `id` from the page as `before` to read older records |
| `operation_id` | No | — | Filter by operation ID to correlate one change across resources |
| `resource_kind` | No | — | Filter by resource kind |
| `resource_id` | No | — | Filter by resource identifier |
| `actor` | No | — | Filter by principal |
| `status` | No | — | Filter by status (`pending` / `ok` / `partial` / `failed` / `skipped`) |
| `op` | No | — | Filter by operation name (e.g. `storage.resource.create.namespace`) |

The response has the form `{"next_cursor": 12, "entries": [...]}`; each entry includes `operation_id`, `agent_id`, `resource_kind`, `resource_id`, `actor`, `status`, `op`, `trigger`, `steps`, `error`, plus redacted `change` or `credential_generation` / `revision`.

---

## Agent LUN/Target Management (iSCSI compatibility backends)

### Description

The Control Plane can directly manage targets/LUNs on any Agent. Requests are forwarded by the Control Plane to the Agent over mTLS (the Control Plane’s component client certificate, bound to the internal CA), so callers only need Control Plane credentials and never need to contact the Agent directly.

These endpoints serve only the `stgt` / `lio` iSCSI compatibility backends, which identify targets by IQN. The `nvmet` primary path uses the NVMe-oF resource management endpoints above; calling these endpoints on an nvmet node returns `409 nvmet backend uses /nvmeof resource API, not legacy LUN/credential endpoints` from the Agent.

Differences from Worker lifecycle endpoints (`POST /workers`, `DELETE /workers/{worker_id}`):

- Worker endpoints are **inventory-oriented**: they generate the disk NQN and derived IQN, write the `workers` table in `state/kurrent.db`, and maintain the dnsmasq derived projection.
- LUN management endpoints are **data-plane direct management**: they do not write any inventory; they directly operate targets on the Agent. Suitable for master image management, manual troubleshooting, temporary ISO mounting, etc.

All endpoints require management-plane authentication (see [Authentication](./auth.md)). If the Agent is not found, `404 agent not found` is returned. If the Agent is unreachable, `503` is returned. Business validation errors from the Agent side (e.g., NQN prefix mismatch, file already exists, target already exists) are passed through with the Agent’s status code and `detail`:

```json
{"agent": "a1b2c3d4e5f6", "error": "iqn base mismatch: ...", "code": "agent_http_error", "params": {"status": 400}}
```

All forwarded Agent failures use this envelope: `agent`, `error` (human-readable message), a stable `code` (`agent_unreachable` / `agent_timeout` / `agent_tls_error` / `agent_identity_mismatch` / `agent_http_error` / `agent_invalid_response` / `agent_config_error` / `storage_error`, etc.), and optional `params`.

### GET /agents/{agent_id}/luns

Lists all targets/LUNs on the specified Agent. stgt entries include a `tid` field, and LIO entries are the parsed output of `targetcli`; the Control Plane passes them through unchanged.

#### Path Parameters

| Parameter | Required | Description |
|---|---:|---|
| `agent_id` | Yes | Agent identifier, corresponding to a key in the `agents` table in `state/kurrent.db`. |

#### curl

```bash
curl -s "$BASE_URL/agents/a1b2c3d4e5f6/luns" \
  -H "Authorization: Bearer $TOKEN"
```

#### Example Success Response

```json
[
  {
    "tid": 1,
    "iqn": "iqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89",
    "luns": [
      {
        "lun": 0,
        "backing": "/home/iscsi_img/0a1b2c3d4e5f.ubuntu.0d26b6f33a89.img"
      }
    ]
  }
]
```

### GET /agents/{agent_id}/luns/ownership

Projects LUN ownership on this Agent from the Worker ledger for display of bindings and master references (does not contact the Agent data plane and does not modify inventories). Only system disks and CD-ROMs whose ledger `agent == agent_id` are included.

```bash
curl -s "$BASE_URL/agents/a1b2c3d4e5f6/luns/ownership" \
  -H "Authorization: Bearer $TOKEN"
```

```json
{
  "agent_id": "a1b2c3d4e5f6",
  "bindings": [
    {
      "aliases": ["iqn.2026-07.com.kurrent:w1.ubuntu.t1", "nqn.2026-07.com.kurrent:w1.ubuntu.t1"],
      "iqn": "iqn.2026-07.com.kurrent:w1.ubuntu.t1",
      "nqn": "nqn.2026-07.com.kurrent:w1.ubuntu.t1",
      "worker_id": "0a1b2c3d4e5f",
      "kind": "disk",
      "os": "ubuntu",
      "os_version": "24.04",
      "os_tag": "t1",
      "remark": "lab",
      "source": {"type": "master", "name": "ubuntu.img"}
    }
  ],
  "master_uses": {"ubuntu.img": ["0a1b2c3d4e5f"]}
}
```

`aliases` contains the IQN and NQN aliases of the target; `kind` is `disk` or `cd`; `master_uses` aggregates Worker IDs by master name. An unknown Agent returns `404`.

### POST /agents/{agent_id}/luns/disk

Creates a disk LUN on the specified Agent. Pass `master` to clone from a master image (prefers btrfs / ZFS(≥2.2) reflink for instant cloning), or pass `size` to create an empty sparse disk. Available only on `stgt` / `lio` backends; `nvmet` returns `409` because system disks and volumes are managed by the Worker API and the NVMe-oF resource endpoints. If the Agent is not configured with `role.disk`, it returns `400 agent ... not configured for disk role`; if the Agent is disabled (drain), it returns `409 agent ... disabled: not accepting new LUNs`.

#### Path Parameters

| Parameter | Required | Description |
|---|---:|---|
| `agent_id` | Yes | Agent identifier. |

#### Request Body Fields

| Field | Required | Description |
|---|---:|---|
| `iqn` | Yes | Target IQN, which must be prefixed with the Agent’s derived IQN base (`nqn_to_iqn(spec.agent.nqnBase)`). |
| `filename` | No | Backing filename. If omitted, the Agent auto-generates one from the IQN. |
| `master` | Conditionally required | Master image filename (located in `DISK_DIR`). Mutually exclusive with `size`. |
| `size` | Conditionally required | Empty disk size, e.g., `40G`. Mutually exclusive with `master`. |

#### curl

```bash
# Clone from master
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/luns/disk" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "iqn": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89",
    "master": "_tpl_ubuntu_2404.img"
  }'

# Create empty disk
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/luns/disk" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "iqn": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.5f1c2a3b4d5e",
    "filename": "1a2b3c4d5e6f.ubuntu.5f1c2a3b4d5e.img",
    "size": "40G"
  }'
```

#### Example Success Response

```json
{
  "iqn": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.5f1c2a3b4d5e",
  "backing": "/home/iscsi_img/1a2b3c4d5e6f.ubuntu.5f1c2a3b4d5e.img"
}
```

### POST /agents/{agent_id}/luns/cd

Creates a CD (ISO virtual drive) LUN on the specified Agent. Available only on `stgt` / `lio` backends; `nvmet` returns `409`. Only Agents with `role.cd` set to true support this; an Agent not configured for the CD role returns `400 agent ... not configured for cd role`. A disabled (drained) Agent returns `409 agent ... disabled: not accepting new LUNs`.

#### Request Body Fields

| Field | Required | Description |
|---|---:|---|
| `iso` | Yes | ISO filename (present in `DISK_DIR`). |
| `iqn` | No | Target IQN. If omitted, the Agent auto-generates one from the derived IQN base (`nqn_to_iqn(spec.agent.nqnBase)`):`iso_filename`. |

#### curl

```bash
curl -s -X POST "$BASE_URL/agents/f60123456789/luns/cd" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "iso": "tools.iso"
  }'
```

### DELETE /agents/{agent_id}/luns

Deletes a LUN/target on the specified Agent.

#### Query Parameters

| Parameter | Required | Default | Description |
|---|---:|---|---|
| `iqn` | Yes | None | Target IQN to delete. |
| `delete_file` | No | `false` | Whether to also delete the backing file (`.img`/`.iso`). |
| `ignore_missing` | No | `false` | If `true`, treats a `404 iqn not found` from the Agent as success. |

#### curl

```bash
# Delete only the target, keep the backing file
curl -s -X DELETE "$BASE_URL/agents/a1b2c3d4e5f6/luns?iqn=iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89" \
  -H "Authorization: Bearer $TOKEN"

# Delete target and backing file, continue even if target was already missing
curl -s -X DELETE "$BASE_URL/agents/a1b2c3d4e5f6/luns?iqn=iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89&delete_file=true&ignore_missing=true" \
  -H "Authorization: Bearer $TOKEN"
```

#### Example Success Response

```json
{
  "deleted": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89",
  "delete_file": false
}
```

When ignoring a missing target:

```json
{
  "deleted": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89",
  "delete_file": true,
  "ignored_missing": true
}
```

### POST /agents/{agent_id}/luns/scan

Triggers the Agent to scan its image directory and rebuild targets for missing `.img` files; master images (`*_tpl_*`) are managed by the master scanner and skipped. Available only on `stgt` / `lio` backends; `nvmet` returns `409` because its export objects converge purely from the desired-state snapshot. `stgt` also creates CD targets for `.iso` files, while `lio` skips ISOs.

#### curl

```bash
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/luns/scan" \
  -H "Authorization: Bearer $TOKEN"
```

#### Example Success Response

```json
{
  "created": [
    {
      "iqn": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89",
      "cd": false
    }
  ],
  "skipped": []
}
```

---

## GET /masters (Master Image List)

### Description

Aggregates and lists the master images from all **enabled disk-role** Agents (`enabled=true` and `role.disk=true`). Master images are identified by the storage Agent’s background scanning thread (every 30 seconds by default), which looks for image files in `DISK_DIR` whose names contain the `_tpl_` marker (case-insensitive, e.g., `_tpl_ubuntu_2404.img`).

Used by the WebUI for the master clone drop-down list. **It has no linkage to Worker creation APIs** — purely a read-only query, does not change any state or write inventory.

Each master entry carries a `gpt` field (GPT sector layout probe: `4k` / `512` / `none`). On the nvmet data plane, **a `512` master cannot be cloned** — the file backend exports logical blocks in the backing FS block size (typically 4K), a 512-byte-sector GPT is then interpreted as 4K by the initiator, and EDK2 cannot find the ESP (observed as a boot failure). The Agent rejects such clones at creation time (see this section); the frontend labels them accordingly.

### Failure Tolerance

- A single Agent unreachable or authentication failure: that node returns an `error` field and logs an audit `master.list` (failed), **but does not block the overall result**.
- All nodes fail: the overall response is `502`.
- Partial success / no available nodes: returns `200` (with an empty `agents` array if no nodes).

### curl

```bash
curl -s "$BASE_URL/masters" \
  -H "Authorization: Bearer $TOKEN"
```

### Example Success Response

```json
{
  "agents": [
    {
      "agent": "a1b2c3d4e5f6",
      "storager_ip": "192.168.80.3",
      "masters": [
        {"name": "_tpl_ubuntu_2404.img", "size": 10737418240, "mtime": 1785643200, "gpt": "4k"},
        {"name": "_tpl_debian_12.img", "size": 8589934592, "mtime": 1785729600, "gpt": "4k"}
      ]
    }
  ]
}
```

| Field | Description |
|---|---|
| `agents` | Array, one entry per Agent with the disk role enabled. |
| `agents[].agent` | Agent identifier (key in the `agents` table in `state/kurrent.db`). |
| `agents[].storager_ip` | Data-plane address (same fallback rule as `/boot-vars`). |
| `agents[].masters` | Array of masters, each `{name, size, mtime, gpt}`: filename / size in bytes / modification timestamp / GPT sector layout (`4k` / `512` / `none`). |
| `agents[].error` | Error details if querying this node failed (absent for successful nodes). |

---
