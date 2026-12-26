---
title: "Device Pool"
---

# Device Pool

The device ledger is the underlying entity for binding and boot authorization. The endpoints below query, import, bind, revoke and attest devices.

## Device Pool (Device Inventory)

The device inventory (the `devices` table in `state/kurrent.db`) is the bottom-layer entity of the three-layer entity model (device / Worker / system disk): auto-registration and manual import only enter the device pool and grant no boot authority; a device gains its identity only after binding to a Worker. The binding relationship is authoritative on the device side (`bound_worker_id`); the Worker side only projects it and does not store it.

**Binding semantics**: device ↔ Worker is strictly **one-to-one**. A device binds via `POST /devices/{mac}/bind`; `force=true` performs an atomic rebind (pre-check → new binding persisted → old binding cleared → rollback on failure) and fences the old Worker (credential revoked, existing connections dropped). Unbinding (`DELETE /devices/{mac}/bind`) returns the device to the pool; the Worker's system disks are kept. Deleting a Worker cascades an unbind (11). `POST /workers` with a `mac` also binds directly (7).

**Readiness projection**: Worker responses (list / detail / status) derive two fields from the ledger:

- `bound_device`: the MAC of the device bound to this Worker (`null` if none)
- `readiness`: `ready` (bound device + at least one system disk) / `partial` (bound device **or** system disk) / `idle` (neither)

### Device States

| State | Description |
|---|---|
| `pooled` | In the device pool, unbound (window-enrolled / manually registered / bulk imported) |
| `bound` | Bound to a Worker (one-to-one); see `bound_worker_id` |
| `revoked` | Revoked; no longer accepts reports; can be re-registered after the entry is purged |

### Record Structure (Example)

```yaml
devices:
  "00:0c:29:b9:8b:2d":
    mac: 00:0c:29:b9:8b:2d
    uuid: "4c4c4544-..."          # SMBIOS UUID (dual factor, optional)
    state: pooled                 # pooled | bound | revoked
    bound_worker_id: null         # authoritative here; worker side only projects
    identity:                     # TPM identity (filled by the first AK + EK fingerprint report in the window; required by attestation enforcement)
      kind: tpm_ak
      ak_public: 3059301306072a8648ce3d0201...   # AK public key, SPKI DER hex
      ak_name: 000b6f2a...                        # TPM2B_NAME hex (alg + public-key digest)
      ak_type: ecc_p256                           # ecc_p256 | rsa2048
      ek_public_fingerprint: 9f2c...7b1d          # SHA-256 of EK public key SPKI DER (64 hex)
      ek_cert_fingerprint: 4a1e...c3d0            # Optional: SHA-256 of EK certificate DER (64 hex)
      tpm_fingerprint: 7d31...e9a2                # Control-plane canonical device fingerprint (pinned on first report)
      fingerprint_pinned_at: 2026-08-15T10:00:00+08:00
    pcr_baseline:                 # recorded on the first successful attestation
      selection: [0, 2, 4, 7]
      digest_sha256: 9f2c...7b1d
      recorded_at: 2026-08-15T10:05:00+08:00
    attestation:                  # result of the latest attestation
      state: proven               # unproven | proven | mismatch
      last_at: 2026-08-15T12:00:00+08:00
      last_reason: null           # ak_unregistered | quote_invalid | algorithm_unsupported | nonce_invalid | pcr_mismatch | baseline_approved
      version: 2                  # proof encoding: 1 = four fields, 2 = attestation envelope (recorded after parsing succeeds)
      algorithm: ecdsa-sha256-p256  # AK signature algorithm of that proof
    source: ipxe                  # ipxe (auto) | manual (manual entry/import)
    boot_firmware: snponly        # first-hop firmware: snponly (default, UEFI SNP) | full (all drivers)
    fingerprint:                  # reported values; updated by device reports
      manufacturer: ASUSTeK COMPUTER INC.
      product: ROG Zephyrus G15
      serial: "..."
      cpumodel: "Intel(R) Core(TM) Ultra 7 155H"
      mem_total: 32768            # normalized decimal (accepts 0x hex reports)
      mem_type: DDR5
      mem_speed: 5600
      chip: RTL8125
      busid: "0110ec8125"
    first_seen: 2026-08-15T10:00:00+08:00
    last_seen: 2026-08-15T12:00:00+08:00
```

### GET /devices

Device pool list with `state` filtering (`all` / `pooled` / `bound` / `revoked`, default `all`).

**curl**:

```bash
curl "$BASE_URL/devices?state=pooled" \
  -H "Authorization: Bearer $TOKEN"
```

**Successful response**: an array; each item is a device record (see “Record Structure” above).

### GET /devices/{mac}

Single device detail (bound Worker, fingerprint, first/last report). `mac` uses the colon format (`00:0c:29:b9:8b:2d`).

**404**: device not found.

### POST /devices

Manually register a device: MAC (+ optional UUID / manufacturer / product / serial) into the pool.

**Request body**:

| Field | Required | Type | Description |
|---|---|---|---|
| `mac` | Yes | str | MAC address |
| `uuid` | No | str | SMBIOS UUID (dual factor, optional) |
| `manufacturer` / `product` / `serial` | No | str | Reported info; initial inventory values only, superseded by device reports |
| `boot_firmware` | No | str | First-hop firmware: `snponly` (default, UEFI SNP) or `full` (all drivers); selects which firmware the device fetches on the DHCP first hop |

**Successful response (201)**: device record (`state=pooled`, `source=manual`).

**409**: device already exists (including revoked — purge the entry with `DELETE /devices/revoked` first).

### POST /devices/import

Bulk import a device manifest (pre-import of the MAC manifest): each entry is independent; duplicates are skipped; invalid/revoked entries count as `failed`.

**Request body**:

| Field | Required | Type | Description |
|---|---|---|---|
| `entries` | Yes | array | Manifest array; each entry follows the `POST /devices` request body (`mac` required) |

**Successful response**:

| Field | Description |
|---|---|
| `created` | Entries newly added to the pool (each `{mac}`) |
| `skipped` | Already existing (pooled/bound) entries and reasons |
| `failed` | Invalid MAC / revoked entries and reasons |

### DELETE /devices/{mac}

Revoke a device: `pooled` → `revoked`; the record stays in the inventory (audit retention).

Revocation also writes `MAC,ignore` into that device's dnsmasq binding file and removes its static reservation, so it no longer receives a DHCP lease (the first denial happens at the network relay, not at the unauthenticated endpoints). A file write failure does not roll back the revocation but records a `device.dhcp_block` error event.

**409**: device is bound to a Worker (must unbind first) or already revoked.

Recovery path (device layer only; Worker, system disks and credentials are untouched): unbind if bound → revoke → purge the revoked entry with `DELETE /devices/revoked` → re-register during the deployment enrollment window.

### DELETE /devices/revoked

Purges revoked devices (`revoked` → entry deleted); `dry_run=true` only returns the MACs that
would be purged and leaves the ledger untouched. Only revoked entries are removed — `pooled` /
`bound` devices are never touched; an empty list is returned when there is nothing to purge
(idempotent). Intended for cleaning up probe leftovers or mistakenly revoked devices.
Repeat `mac` to scope the purge (e.g. `?mac=02:00:00:00:00:01&mac=02:00:00:00:00:aa`; MACs that
are not revoked are ignored); without it every revoked device is purged. Purging also removes the
MAC's `MAC,ignore` deny line from the dnsmasq binding file (`dry_run` touches no files).

```bash
curl -s -X DELETE "$BASE_URL/devices/revoked?dry_run=true" -H "Authorization: Bearer $TOKEN"
curl -s -X DELETE "$BASE_URL/devices/revoked?mac=02:00:00:00:00:01&mac=02:00:00:00:00:aa" \
  -H "Authorization: Bearer $TOKEN"
```

```json
{ "purged": ["02:00:00:00:00:01", "02:00:00:00:00:aa"], "count": 2, "dry_run": false }
```

### GET /devices/report

iPXE device info reporting endpoint (**no auth**; `boot.ipxe.cfg` chains it before `/boot-vars`): updates the fingerprint + `last_seen`; an unknown MAC enters the pool only while the deployment enrollment window is open, the admission quota is not used up, a valid TPM AK, an EK public-key fingerprint, and Secure Boot are present. The first valid report pins `tpm_fingerprint`; later changes to the AK, EK public-key fingerprint or optional EK certificate fingerprint are rejected without overwriting the ledger. For an existing device, `uuid` can only fill an empty value and is never overwritten by a reported value (the binding comparison basis is not writable through an unauthenticated endpoint). **Returns an empty script body** (`#!ipxe\n`; consumable directly by `chain`, no script side effects; an empty body is reported as EOF by some iPXE builds, so a legal empty script is returned uniformly).

| Parameter | Required | Description |
|---|---|---|
| `mac` | Yes | MAC; accepts colon-separated (`52:54:00:12:34:56`) and compact hex (`525400123456`) formats, normalized by the backend |
| `uuid` / `manufacturer` / `product` / `serial` / `cpumodel` / `mem-type` / `chip` / `busid` | No | String fields; empty values tolerated |
| `mem-total` / `mem-speed` | No | Integer; accepts `0x` hex and decimal; stored normalized as decimal |
| `ak_public` | No | AK public key, SPKI DER hex (`ecc_p256` or `rsa2048`), used for enrollment/claim; absent or invalid → no identity |
| `ak_name` | No | TPM2B_NAME hex (68 hex: algorithm prefix + public-key digest), paired with `ak_public`; absent or invalid → no identity |
| `ak_type` | No | `ecc_p256` / `rsa2048`; required alongside `ak_public` and must match the actual key algorithm — missing or mismatched means no identity |
| `ek_public_fingerprint` | Conditional | SHA-256 of EK public key SPKI DER (64 hex); required for new device admission and AK claim; missing → `missing_tpm_fingerprint`, invalid → `invalid_tpm_fingerprint` |
| `ek_cert_fingerprint` | No | SHA-256 of EK certificate DER (64 hex); omit when no certificate exists; once pinned, a change is rejected as `tpm_fingerprint_mismatch` |
| `sb` | No | Self-reported Secure Boot state, `1` = on; an unknown MAC is admitted only with `sb=1` (the boot-time decision relies on attestation, never on this self-report) |

Behavior:

- Registered device: updates the fingerprint (non-empty fields overwrite) + `last_seen`; `state` unchanged. With the window open, a valid AK, complete fingerprints and `sb=1`, only a `pooled` device has `identity` filled in (AK claim and fingerprint pinning, not constrained by the admission quota). An AK mismatch → `ak_mismatch`; an old record without a pinned fingerprint → `fingerprint_unpinned`; a missing or malformed fingerprint → `missing_tpm_fingerprint` / `invalid_tpm_fingerprint`; a fingerprint or certificate-fingerprint mismatch → `tpm_fingerprint_mismatch`; a bound device is refused (reason `not_pooled`); `sb!=1` is refused (reason `sb_disabled`). All of these only audit `device.claim rejected` without overwriting identity, state, or baseline. Binding is authorization, so the identity must exist before binding; the device can only be claimed again after it returns to the pool
- Revoked device: ignored (not updated, not resurrected, and no claim rejection recorded)
- Unknown MAC + deployment enrollment window open + quota left + valid AK + complete fingerprints + `sb=1`: enters the pool (`state=pooled`, `identity` written and `tpm_fingerprint` pinned, `source=ipxe`, audited as `device.ak.register`)
- Unknown MAC + window closed / quota used up / no valid AK / missing or invalid fingerprint / `sb!=1`: no pool entry and no ledger write (audited as `device.register rejected` with reason `window_closed` / `no_tpm` / `missing_tpm_fingerprint` / `invalid_tpm_fingerprint` / `sb_disabled`; enrollment only during the window and bounded by the admission quota, see [Boot chain](./boot.md))

**Rate limit**: sliding window per source IP (`X-Real-IP`, overwritten by nginx), 120 requests/minute by default; over the limit returns `429` (with `Retry-After`) and emits a `boot_rate_limited` alarm. Override with `KURRENT_CP_RATE_LIMIT_REPORT`, `<=0` disables. This is scan suppression, not an identity boundary.

**curl** (simulating an iPXE report; the boot chain uses the **bare path** — no `/api/cp` prefix — and requires no authentication):

```bash
curl "https://<host>/devices/report?mac=000c29b98b2d&uuid=4c4c4544-...&manufacturer=ASUSTeK%20COMPUTER%20INC.&product=ROG%20Zephyrus%20G15&cpumodel=Intel(R)%20Core(TM)%20Ultra%207%20155H&mem-total=0x8000&mem-type=DDR5&mem-speed=5600&chip=RTL8125&busid=0110ec8125&ak_public=<SPKI-DER-hex>&ak_name=<TPM2B-NAME-hex>&ak_type=ecc_p256&ek_public_fingerprint=<64-hex>&ek_cert_fingerprint=<64-hex>&sb=1"
```

### PUT /devices/{mac}/mac

Changes the device MAC (NIC replacement). The inventory record is re-keyed to the new MAC while the TPM identity, binding, attestation baseline and fingerprint move with it; a bound device's dnsmasq projection is rewritten. Device identity comes from the TPM AK, not the MAC, so this operation does not fence the data plane.

| Parameter | Location | Required | Description |
|---|---|---:|---|
| `mac` (path) | path | Yes | Current device MAC |
| `mac` (body) | body | Yes | New MAC in `XX:XX:XX:XX:XX:XX` form (case-insensitive, normalized) |

**404**: the current device does not exist. **409**: the device is revoked, or the new MAC is already in the inventory. Equal old and new MACs return the current record unchanged.

**curl**:

```bash
curl -X PUT "$BASE_URL/devices/00:0c:29:b9:8b:2d/mac" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mac": "00:0c:29:b9:8b:2e"}'
```

**Success (200)**: the migrated device record (`mac` is the new value; other fields preserved).

Audited as `device.mac` (`old_mac` / `mac`).

### POST /devices/{mac}/bind

Binds a device to a Worker (one-to-one authorization). The device must already have a TPM identity (`identity.ak_public` and a pinned `identity.tpm_fingerprint`), otherwise **409** — boot the device once during the deployment enrollment window to claim its AK and fingerprint, then bind. **409** by default when the device or the Worker is already bound; `force=true` performs an **atomic rebind**: pre-check → new binding persisted → old binding cleared (old device back to the pool) → on failure the ledger snapshot is restored and dnsmasq is best-effort restored (see “Implementation Boundaries”, §17). Idempotent: re-binding the same device to the same Worker returns `200` without changes.

A successful rebind fences the old Worker: its credential entry is deleted and the revocation is pushed, so the Agent removes the host ACL and target-side PSK and drops the established data-plane connections of that Worker's subsystems; this is audited as `device.fence`. If the original device is still running, its connections are dropped immediately and unwritten data may be lost, so power it off cleanly before rebinding. The old Worker's system disks cannot boot until a credential is issued again with `PUT /workers/{worker_id}/credential`.

| Query Parameter | Required | Default | Description |
|---|---:|---|---|
| `worker_id` | Yes | — | Target Worker. |
| `force` | No | `false` | Atomic rebind when device or Worker is already bound. |

**404**: device or Worker not found. **409**: device has no TPM identity / device revoked / already bound (without `force`) / Worker already bound (without `force`) / dnsmasq conflict.

When binding validation fails, `detail` is `{"error": ..., "code": ..., "params": ...}` with the same stable `code` set used by bind preview and batch bind (see the problem-code table below).

Rebind scenarios with `force=true`:

- Device bound to `0a1b2c3d4e5f`, rebind to `1a2b3c4d5e6f` → device moves; `0a1b2c3d4e5f` becomes idle (no device)
- `1a2b3c4d5e6f` also bound another device → that device is released back to the pool
- Device already bound to `1a2b3c4d5e6f` and `1a2b3c4d5e6f` bound to this device → idempotent success

The audit trail records `device.bind` with `old_worker_id` / `old_device_mac` (rebind history).

On success the control plane writes a dnsmasq static binding per the device's `boot_firmware`: `snponly` writes `MAC,hostname` (served `snponly.efi`), `full` writes `MAC,set:full,hostname` (served the all-driver `ipxe.efi`); a blank Worker hostname writes no projection. Rebinding to another device rewrites the projection per the new device's `boot_firmware`.

**curl**:

```bash
curl -X POST "$BASE_URL/devices/00:0c:29:b9:8b:2d/bind?worker_id=0a1b2c3d4e5f&force=false" \
  -H "Authorization: Bearer $TOKEN"
```

**Successful response (200)**: the device record (`state=bound`, `bound_worker_id=0a1b2c3d4e5f`).

### DELETE /devices/{mac}/bind

Unbinds a device: back to the pool (`state=pooled`, `bound_worker_id=null`), the dnsmasq binding is removed and reloaded; the Worker's system disks are kept (its `readiness` degrades to `partial`/`idle`).

**409**: device not bound. **404**: device not found.

**curl**:

```bash
curl -X DELETE "$BASE_URL/devices/00:0c:29:b9:8b:2d/bind" \
  -H "Authorization: Bearer $TOKEN"
```

### POST /devices/bind/batch/preview

Bulk bind **preview** (read-only, no writes): pairs the manifest into a pairing table.

When selected Workers are insufficient, the Web UI graphical bind wizard auto-provisions Workers through `POST /workers/batch` first and then calls this preview with explicit `worker_ids`; the preview itself never creates Workers.

**Request body**:

| Field | Required | Description |
|---|---:|---|
| `mode` | No | `manifest` (default): use `pairs`; `sequential`: pair `macs[i]` ↔ `worker_ids[i]` by index (lengths must match, otherwise `400`). |
| `pairs` | No | Array of `{mac, worker_id, manufacturer?, product?, serial?, uuid?}`; the optional fields are **declaration columns** compared against the reported fingerprint (see below). |
| `macs` / `worker_ids` | No | Used by `mode=sequential`. |

Classification per entry (independent, no whole-batch rejection):

- `matched`: device pooled with a TPM identity + Worker exists + Worker unbound (includes `device_state`, `worker_state`, `fingerprint_mismatch`)
- `conflicts`: device has no TPM identity (boot once to claim before binding) / device already bound / Worker already bound / duplicate MAC in manifest
- `not_found`: device out of pool (`device not in pool`), revoked, invalid MAC, or Worker not found (`worker_not_found`, aligned with the 404 failure on execution)

Every problem item keeps the human-readable `reason` and adds a stable `code` and `params`: `invalid_mac`, `duplicate_in_manifest`, `device_not_registered`, `device_revoked`, `device_already_bound`, `device_no_tpm_identity`, `device_no_tpm_fingerprint`, `worker_not_found`, `worker_already_bound`, `dnsmasq_conflict`.

`fingerprint_mismatch` is `null` when consistent; otherwise `{"fields": ["serial", ...]}` — declaration values that differ from reported values (both non-empty). It is advisory and does not block binding.

**Successful response**: `{matched: [...], conflicts: [...], not_found: [...], summary: {total, ok, conflict, not_found}}`.

### POST /devices/bind/batch

Bulk bind **execution** (idempotent, per-entry independent; failures of one entry do not affect the rest). Same request body as the batch-bind preview. Classification:

- `succeeded`: bound now (with `fingerprint_mismatch` marker if declared values differ)
- `skipped`: already bound (same Worker) / device has no TPM identity / device already bound to another Worker / Worker already bound / duplicate MAC in manifest
- `failed`: device not found (out-of-pool — import first via `POST /devices` or bulk import) / invalid MAC

Each `skipped` / `failed` item also carries a stable `code` and `params` (idempotent re-bind is `already_bound`), produced by the same rule module as the preview.

**Audit**: besides the `device.bind.batch` summary, every `succeeded` entry also records a per-device `device.bind` (`mac` / `worker_id`), keeping device binding history (`GET /operations?mac=`) complete; `skipped` / `failed` are only counted in the summary.

**Successful response**: `{succeeded: [...], skipped: [...], failed: [...]}`. Re-running an already-completed manifest returns everything as `skipped`.

**curl**:

```bash
curl -X POST "$BASE_URL/devices/bind/batch" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"mode":"manifest","pairs":[{"mac":"00:0c:29:b9:8b:2d","worker_id":"0a1b2c3d4e5f"}]}'
```

## PUT /devices/{mac}/boot-firmware

Switch a device's first-hop firmware (`snponly` / `full`). Requires `Authorization: Bearer`. Updates the device ledger; when the device is bound and the Worker hostname is non-empty, the dnsmasq static binding is re-projected (`full` → `MAC,set:full,hostname`), so the next DHCP first hop serves the new firmware; a blank hostname has no dnsmasq projection.

**Request body**:

| Field | Required | Type | Description |
|---|---|---|---|
| `boot_firmware` | Yes | str | `snponly` (default, UEFI SNP) or `full` (all drivers) |

```bash
curl -s -X PUT "$BASE_URL/devices/00:0c:29:b9:8b:2d/boot-firmware" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"boot_firmware": "full"}'
```

**Success (200)**: the updated device record. Writes operation log `device.boot_firmware` (old/new values and client address).

**Errors**: invalid MAC `400`; invalid request body `422`; unknown device `404`; revoked device or missing bound Worker record `409`; dnsmasq re-projection failed `500` (ledger rolled back to the previous value).

---

## POST /devices/{mac}/approve-baseline

Approves the device's most recently reported PCR baseline (**admin**, requires `Authorization: Bearer`). After a firmware or boot-configuration change, the quote's PCR digest no longer matches the stored baseline, `/boot-vars` denies with `pcr_mismatch`, and that digest is kept in `attestation.pending_digest` awaiting approval. After reviewing the change, the admin calls this endpoint to write the pending digest as the new `pcr_baseline`; the device's next boot is validated against it.

No request body: the approved value is always the latest pending digest reported by the device, so the admin never types a digest by hand.

**Errors**: unknown device `404`; revoked device `403`; no pending digest (no mismatch has occurred yet) `409`.

```bash
curl -s -X POST "$BASE_URL/devices/00:0c:29:b9:8b:2d/approve-baseline" \
  -H "Authorization: Bearer $TOKEN"
```

**Success (200)**: the updated device record (`pcr_baseline` holds the new digest; `attestation.state=unproven`, `last_reason=baseline_approved`, `pending_digest` cleared). Recorded as operation `device.pcr_baseline.approve` (with digest and source address).

The AK itself cannot be rotated online (its private key is non-exportable): recovery or a mainboard swap goes through the admin flow of deleting the inventory entry and re-enrolling during a deployment enrollment window.

---
