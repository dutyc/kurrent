# Configuration Reference

Kurrent has two authoritative declarations: control-plane configuration and node configuration. Both use `kurrent.io/v1` and are validated by Pydantic models inside the components; the validation image the CLI invokes uses the same schema as runtime loading.

- Control plane: the in-repository `control_plane/kurrent.yaml` is the source declaration; `kurrent init --system` installs it at `/etc/kurrent/kurrent.yaml`, which the container mounts read-only. `kind: ControlPlaneConfiguration`
- Node: `storager/kurrent.yaml`, `kind: NodeConfiguration`

Templates come from `kurrent config print init-defaults` and `kurrent config print node-defaults`, generated from the same source as the `.example` files in the repository. Runtime files are not committed.

## Validation semantics

| Semantics | Behavior |
| --- | --- |
| Unknown fields | Rejected; typos are never silently ignored |
| Required fields | Missing means failure |
| Defaults | Injected at validation time; `config show` displays the effective form |
| Cross-field constraints | Subnet, TTL bounds, and certificate days are checked in the same model |
| Protocol constants | nonce TTL, timeouts, and similar values stay in code, not in the declaration |
| Deployment facts | Container paths, listen addresses, and credential files are not part of the declaration |

Validation happens before anything is written. Declaration errors surface at `kurrent init` / `kurrent join`, not when a container starts.

## Control-plane configuration

### Root fields

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `apiVersion` | string | yes | Fixed `kurrent.io/v1` |
| `kind` | string | yes | Fixed `ControlPlaneConfiguration` |
| `metadata.name` | string | yes | Control-plane name, 1–63 chars, lowercase letters, digits, dot or dash |
| `spec` | object | yes | See below |

### `spec.networking` (required)

PXE deployment network declaration and the sole authority for `dnsmasq.conf` and the nginx listen snippets (`pki/nginx/listen-{http,https,boot}.conf`).

| Field | Type | Required | Constraint | Meaning |
| --- | --- | --- | --- | --- |
| `interface` | string | yes | 1–15 chars, no whitespace | NIC dnsmasq binds to |
| `ipv4` | object | no | See below | DHCPv4 configuration on the same interface |
| `ipv6` | object | no | See below | DHCPv6 and RA configuration on the same interface |

At least one of `ipv4` and `ipv6` is required. An undeclared family renders no pool, boot options, or nginx `listen` line for that family. With only IPv4 declared, dnsmasq keeps the `dhcp-range=::,static` placeholder to disable dynamic DHCPv6 and serves IPv4 only; with only IPv6 declared, it serves DHCPv6 and RA only and renders no IPv4 pool or boot options. Either block may be omitted, but an explicit `null` is rejected; legacy flat fields (`subnet`, `dhcpRange`, `gateway`, `dns` directly under `networking`) are rejected by the schema.

| Field | Type | Required | Constraint | Meaning |
| --- | --- | --- | --- | --- |
| `ipv4.subnet` | string | yes | IPv4 CIDR not overlapping loopback, unspecified, link-local or multicast networks | IPv4 service subnet |
| `ipv4.dhcpRange` | string | yes | `start,end`, both inside the subnet, `start <= end`, excluding network/broadcast addresses and reserved endpoints | DHCPv4 pool |
| `ipv4.gateway` | string | yes | IPv4 inside the subnet, excluding network/broadcast and reserved addresses | DHCP option 3 |
| `ipv4.dns` | string | yes | IPv4, not a reserved address | DHCP option 6 |

| Field | Type | Required | Constraint | Meaning |
| --- | --- | --- | --- | --- |
| `ipv6.subnet` | string | yes | IPv6 CIDR without a zone id, not covering the IPv4-mapped range `::ffff:0:0/96`, and not overlapping reserved prefixes | IPv6 service subnet |
| `ipv6.dhcpRange` | string | yes | `start,end`, both IPv6 inside the subnet, `start <= end`, excluding the network address, reserved addresses, zone ids and IPv4-mapped IPv6 addresses | DHCPv6 pool |
| `ipv6.dns` | string | yes | IPv6 without a zone id, IPv4-mapped IPv6, or link-local, unspecified, multicast or loopback addresses | DHCPv6 DNS |
| `ipv6.bootServerIp` | string | yes | Single IPv6 address inside the subnet; rejects the subnet network address, addresses inside the DHCP pool, reserved addresses, CIDRs, zone ids and IPv4-mapped addresses | Control-plane IPv6 address; added to the effective server certificate SAN |

`ipv6.bootServerIp` is the control plane's address in the IPv6 subnet and the boot endpoint used by the IPv6 boot HTTPS certificate, the `/boot/ipxe` script and the nginx IPv6 listener. When the `ipv6` block is declared, the effective certificate SAN automatically appends `IP:<bootServerIp>` (deduplicated, preserving the other `spec.serverCert.san` entries); the 443 management certificate, the 4443 boot leaf and the HTTP-to-HTTPS redirect allowlist all use this effective value. The declared `spec.serverCert.san` stays unchanged and does not need to list the address again. The default route is advertised by dnsmasq RA from the interface link-local address, so this block has no separate gateway field.

When the `ipv6` block is present, dnsmasq serves RA, a DHCPv6 pool and DHCPv6 option 59 bootfile URLs: UEFI PXE receives `tftp://[<bootServerIp>]/snponly.efi` by default and `tftp://[<bootServerIp>]/ipxe.efi` with `boot_firmware=full`, and the iPXE user class receives `https://[<bootServerIp>]:<port>/boot/ipxe`.

### `spec.pki`

| Field | Default | Range | Meaning |
| --- | --- | --- | --- |
| `bootstrapTokenTtlMinutes` | `60` | 1–1440 | Default bootstrap token TTL |
| `bootstrapTokenMaxTtlMinutes` | `1440` | 1–1440 | Maximum issuable TTL; not below the default |
| `bootstrapTokenMaxUses` | `100` | 1–1000 | Maximum uses per token |
| `componentCertDays` | `90` | 1–3650 | Component certificate lifetime |
| `renewThreshold` | `0.2` | (0, 1] | Renewal trigger as a fraction of remaining lifetime |
| `crlRefreshHours` | `12` | 1–167 | Component CRL re-sign interval; keep below the CRL `nextUpdate` |

### `spec.serverCert`

The nginx 443 management certificate; its effective SAN is also used by the 4443 boot leaf and the HTTP-to-HTTPS redirect.

The effective SAN is derived from the declared value and the address families in `spec.networking`: a non-empty `san` uses the declared entries; an empty `san` with `ipv4` declared defaults to `IP:127.0.0.1,DNS:localhost`; declaring `ipv6` appends `IP:<ipv6.bootServerIp>` (deduplicated). IPv4-only therefore defaults to loopback and localhost, IPv6-only defaults to `bootServerIp` alone, and dual-stack defaults to all three.

| Field | Default | Range | Meaning |
| --- | --- | --- | --- |
| `san` | `""` (empty) | When non-empty, at least one entry, no duplicates | Comma-separated `IP:` / `DNS:` entries; IP entries reject zone ids and IPv4-mapped IPv6 |
| `days` | `3650` | 1–36500 | Management (443) certificate lifetime |
| `rotateOnChange` | `false` | — | Whether the 443 management certificate is reissued when the declaration changes; does not change the boot CA devices trust |

SAN or lifetime changes on the 443 management certificate are reported as drift only; re-signing requires `rotateOnChange: true`. The 4443 boot leaf is not gated by `rotateOnChange`: it is reissued automatically under the current boot CA and nginx is reloaded when the effective SAN changes, fewer than 30 days remain, or the boot CA changes. Devices trust the boot CA, so a leaf reissue needs no re-admission.

### `spec.boot`

| Field | Default | Range | Meaning |
| --- | --- | --- | --- |
| `defaultArch` | `x86_64` | Letters, digits, underscore | Default boot architecture |
| `menuTimeoutMs` | `5000` | ≥ 0 | Menu auto-select timeout in milliseconds |
| `autoBootTimeoutMs` | `1` | ≥ 0 | Reboot wait timeout when no default disk exists, in milliseconds |

### `spec.auth`

| Field | Default | Range | Meaning |
| --- | --- | --- | --- |
| `sessionTtlHours` | `12` | 1–168 | Management session lifetime |
| `adminCertDays` | `365` | 1–3650 | Default admin certificate lifetime; not above `userCertDaysMax` |
| `userCertDaysMax` | `3650` | 1–36500 | Maximum user certificate lifetime |
| `tokenTtlHours` | `24` | 1–8760 | Default management token TTL; not above `tokenMaxTtlHours` |
| `tokenMaxTtlHours` | `720` | 1–8760 | Maximum management token TTL |

### `spec.registration`

| Field | Default | Range | Meaning |
| --- | --- | --- | --- |
| `windowMaxTtlMinutes` | `60` | 1–1440 | Maximum duration of one deployment enrollment window |
| `windowMaxDevices` | `1000` | 1–100000 | Maximum devices admitted in one window |

The window itself is runtime state, opened only briefly during deployment; the declaration only bounds it.

### `spec.credentials`

| Field | Default | Range | Meaning |
| --- | --- | --- | --- |
| `rotationHours` | `24` | 0–8760 | DHHC-1 rotation period in hours; `0` disables |
| `reconcileIntervalSeconds` | `60` | 0–86400 | Credential push reconciliation period; `0` disables |

### `spec.crypto`

Algorithm allowlists and TLS policy; defaults match the existing behavior. The management plane (443) and boot plane (4443) are configured separately; signature policy governs CA generation and issued leaf certificates (users, components, admin), not certificates already issued.

| Field | Default | Range | Description |
| --- | --- | --- | --- |
| `tls.management.minVersion` | `1.2` | `1.2` / `1.3` | Minimum TLS version on 443 |
| `tls.management.kexGroups` | `[]` | OpenSSL group names | Empty keeps the library default; a non-empty list renders `ssl_conf_command Groups` |
| `tls.management.hybridRequired` | `false` | | Requires TLS1.3 and an ML-KEM group in the list |
| `tls.boot.*` | same as management | | Separate policy for 4443 so tightening management does not affect network boot |
| `signatures.caKeys` | `[rsa-3072]` | | Key type for new CAs; existing CAs are unchanged by the declaration |
| `signatures.leafKeys` | `[rsa-2048, ecdsa-p256]` | | CSR keys accepted for issuance; generated keys use the first entry |
| `signatures.hashes` | `[sha256]` | `sha256` / `sha384` | Digest for issuance and CRLs, first entry wins |
| `signatures.deprecate` | `[]` | `{algorithm, at}` | Startup warning when a deprecated algorithm is still in the allowlist after `at` |

Rendered snippets are written to `<state>/control-plane/state/pki/nginx/tls-management.conf` and `tls-boot.conf` and mounted read-only by nginx; `derived.crypto` in `GET /config` reports whether each snippet matches the declaration.

### `spec.agentTimeoutSec`

| Field | Default | Range | Meaning |
| --- | --- | --- | --- |
| `agentTimeoutSec` | `10` | (0, 600] | Control-plane call timeout to storage Agents, in seconds |

### Complete example

```yaml
apiVersion: kurrent.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: kurrent-cp
spec:
  networking:
    interface: enp3s0
    ipv4:
      subnet: 192.168.80.0/24
      dhcpRange: 192.168.80.50,192.168.80.100
      gateway: 192.168.80.2
      dns: 223.5.5.5
    # Optional: also enable DHCPv6 and RA on the same interface; omit ipv4 for IPv6-only
    # ipv6:
    #   subnet: fd00:80::/64
    #   dhcpRange: fd00:80::100,fd00:80::200
    #   dns: fd00:80::1
    #   bootServerIp: fd00:80::2
  pki:
    bootstrapTokenTtlMinutes: 60
    bootstrapTokenMaxTtlMinutes: 1440
    bootstrapTokenMaxUses: 100
    componentCertDays: 90
    renewThreshold: 0.2
    crlRefreshHours: 12
  serverCert:
    san: ""
    days: 3650
    rotateOnChange: false
  boot:
    defaultArch: x86_64
    menuTimeoutMs: 5000
    autoBootTimeoutMs: 1
  auth:
    sessionTtlHours: 12
    adminCertDays: 365
    userCertDaysMax: 3650
    tokenTtlHours: 24
    tokenMaxTtlHours: 720
  registration:
    windowMaxTtlMinutes: 60
    windowMaxDevices: 1000
  credentials:
    rotationHours: 24
    reconcileIntervalSeconds: 60
  agentTimeoutSec: 10
```

## Node configuration

### Root fields

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `apiVersion` | string | yes | Fixed `kurrent.io/v1` |
| `kind` | string | yes | Fixed `NodeConfiguration` |
| `spec` | object | yes | See below |

The node declaration has no `metadata` block: the node identity (12 lowercase hex characters, same form as the disk `os_tag`) is allocated by the control plane at bootstrap-token issuance and written by join to `storager/state/agent.id`, which both component containers mount read-only. It is both the control-plane registry key and the component certificate CN, bound by the bootstrap token, and should not be edited by hand. Nicknames belong to the control-plane ledger and are set in the WebUI or with `kurrent agents edit`.

### `spec.agent`

| Field | Type | Required | Constraint | Meaning |
| --- | --- | --- | --- | --- |
| `backend` | string | no | `nvmet` / `stgt` / `lio`, default `nvmet` | Data-plane backend |
| `advertiseUrl` | string | no | Absolute http(s) URL, may be empty; no userinfo, query or fragment; IPv6 hosts must be bracketed | Agent address reachable from the control plane (the Agent listens directly on host port 4840); written to the registry on the first enroll, after which address changes are made in the control plane via `PUT /agents/{id}` |
| `storagerIp` | string | required for nvmet; may be empty for stgt/lio | IPv4 or IPv6 literal without a zone id, IPv4-mapped IPv6, or loopback, unspecified, link-local or multicast addresses | Data-plane address; its address family selects whether the node's protected data-plane port binds `0.0.0.0` or `::`. Required when `backend` is `nvmet` (`join --storager-ip` writes it), otherwise declaration validation fails; auto-registration requires an IP literal (mandatory when `advertiseUrl` uses a hostname, otherwise enroll returns 400) |
| `diskDir` | string | yes | Absolute host path | Disk image directory; join injects it as `KURRENT_DISK_DIR` for the compose mount |
| `nqnBase` | string | yes | `nqn.<yyyy-mm>.<reverse-domain>` | Namespace for Host NQN and disk NQNs |

### `spec.controlPlane`

| Field | Type | Required | Constraint | Meaning |
| --- | --- | --- | --- | --- |
| `url` | string | yes | Absolute http(s) URL; IPv6 hosts must be bracketed, with no userinfo, query or fragment | mTLS target for component enroll / renew |

### Complete example

```yaml
apiVersion: kurrent.io/v1
kind: NodeConfiguration
spec:
  agent:
    backend: nvmet
    advertiseUrl: https://192.168.80.10:4840
    storagerIp: 192.168.80.10
    diskDir: /storager_img
    nqnBase: nqn.2026-07.com.kurrent
  controlPlane:
    url: https://192.168.80.1
```

Bracket IPv6 literals in URLs (for example `https://[fd00:80::2]` or `https://[fd00:80::3]:4840`); `storagerIp` stays bare.

## Apply and verify

### Control plane

```bash
kurrent config print init-defaults > control_plane/kurrent.yaml
$EDITOR control_plane/kurrent.yaml
sudo kurrent config validate
sudo kurrent config show     # effective form with defaults injected
sudo kurrent init --system   # install at /etc/kurrent, start, wait for health
sudo kurrent config status   # configHash, derived files, certificate drift
```

`init` is idempotent: rerun it after editing the in-repository declaration; a system deployment also updates `/etc/kurrent/kurrent.yaml`. A validation failure writes nothing; a startup failure rolls back to the previous declaration and restores service with a non-zero exit.

### Node

```bash
kurrent config print node-defaults > storager/kurrent.yaml
$EDITOR storager/kurrent.yaml
sudo kurrent config validate --node
sudo kurrent join https://<control-plane> --token <token> --agent-id <agent_id> --storager-ip <data-plane-ip>
```

`join` generates the declaration from the template when missing and merges the control-plane address when it exists; `--storager-ip` writes `spec.agent.storagerIp` and overrides the declared value, and is required for nvmet when generating a declaration or when the declaration leaves it empty. The first run writes the node identity to `storager/state/agent.id` (`--agent-id` is required then and must match the state file on reruns). Node declaration errors fail before writing, not at container startup.

## configHash and drift

The control-plane `configHash` is the SHA-256 of the effective declaration (defaults injected) serialized as canonical JSON (sorted keys, compact separators). It confirms which declaration is loaded at runtime and excludes runtime settings.

Derived objects and drift:

| Object | Source | Drift handling |
| --- | --- | --- |
| `dnsmasq.conf` | `spec.networking` | Regenerated at startup; `config status` reports differences |
| nginx listen snippets | `spec.networking` | Regenerated at startup for the declared families and ports as `listen-{http,https,boot}.conf`; nginx reloads automatically |
| Server certificate | `spec.serverCert` | The 443 management certificate reports drift by default and is reissued after `rotateOnChange` is enabled; the 4443 boot leaf reissues automatically for effective SAN changes |
| Component PKI | `spec.pki` | Checked at startup; missing or damaged material fails health |

Runtime settings such as the deployment enrollment window and TPM attestation enforcement live in the `kv_settings` table in `state/kurrent.db`; they are not part of the declaration or `configHash`.

## Environment variables

| Variable | Effect | Scope |
| --- | --- | --- |
| `KURRENT_CONFIG_FILE` | Host path of the declaration; the CLI injects it into compose, and in the container it overrides the process read path | Control plane and node; for test injection |
| `KURRENT_CA_MASTER_KEY_FILE` | Host path of the CA master key; the CLI injects it into compose and mounts it read-only into the container; must be outside the state root | Control-plane deployments |
| `KURRENT_CP_CA_MASTER_KEY_FILE` | In-container CA master-key path (default `/run/secrets/ca-master.key`) | Control-plane process |
| `KURRENT_CP_INSECURE` | Development mode allowing all requests | Local development only, never production |
| `KURRENT_CP_OPENAPI` | Enables the OpenAPI document endpoints | Off by default |
| `KURRENT_CP_ALARM_WEBHOOK` | Alarm delivery URL | Optional |
| `KURRENT_CP_CREDENTIAL_ROTATION_HOURS` | Temporary override of the rotation period (hours) | Operations and tests |
| `KURRENT_CP_CREDENTIAL_RECONCILE_INTERVAL` | Temporary override of the reconciliation period | Operations and tests |
| `KURRENT_CP_CRL_REFRESH_INTERVAL` | Temporary override of the CRL re-sign period | Operations and tests |
| `KURRENT_CP_AUDIT_MAX_ROWS` | Audit table row cap (default 500000; ≤0 disables row pruning) | Operations |
| `KURRENT_CP_AUDIT_RETENTION_DAYS` | Audit table age cap in days (default 365; ≤0 disables age pruning) | Operations |

The declaration is the default source for policy; environment variables for background tasks and the audit window are temporary overrides. Container paths and listen addresses are fixed by compose and are not part of the declaration.

## What's next

- [Declarative Configuration](../concepts/configuration.md)
- [Daily Operations](../tasks/operations.md)
- [CLI Reference](./cli.md)
- [API Reference](./api/index.md)
- [Glossary](./glossary.md)
