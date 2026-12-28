# Firmware Contract

The interface between firmware and the main repository includes TPM identity commands, NV settings, TOFU behavior, challenge-attestation formats, control-plane reporting, and boot variables. Field-level definitions are below and in the [API Reference](./api/index.md); patch-level implementation lives in the firmware repository's `patches/README`.

## Device identity commands

Firmware provides device identity through TPM 2.0; registration, challenge and admission logic live in the main repository's boot scripts and control plane.

| Command | Precondition | Output | Persistence |
| --- | --- | --- | --- |
| `akgen` | none | Creates a restricted signing key (ECC P-256 or RSA-2048) inside the TPM and persists it in TPM NV; reuses an existing AK and never overwrites it | TPM NV |
| `akpub` | AK exists | Emits the AK public key SPKI DER hex, TPM2B_NAME (68 hex), algorithm type and the firmware's Secure Boot state into the temporary settings `ak-public`, `ak-name`, `ak-type`, `sb` | Current boot only |
| `quote <nonce>` | AK exists | Quotes PCR 0/2/4/7 with SHA-256 and copies the nonce verbatim into `extraData`; emits `quote` (raw TPMS_ATTEST bytes as hex, without the TPM2B length prefix) and `quote-sig` (signature over the quote bytes, hex) | Current boot only |

Notes:

- `akgen` is the idempotent entry point: boot scripts call it unconditionally once; it creates on first boot and skips when an AK already exists.
- The AK private key is generated and held by the TPM, cannot be exported, and firmware never reads the private key in plaintext.
- PCR reads and the quote must happen in one TPM call so measurements cannot change between reads.
- The quote's `extraData` must be the ASCII bytes of the `nonce` string itself (64 hex characters, i.e. 64 bytes), not the 32-byte hex-decoded value; no other encoding transformation.

## NV settings

`server-fingerprint` and `trust` are used only by unsigned debugging artifacts; the deployment path uses signed firmware, whose boot HTTPS trusts only the boot CA embedded at build time.

| Setting | Type | DHCP tag | Persistence | Writer |
| --- | --- | --- | --- | --- |
| `server-fingerprint` | hexraw | 0x5f | NVRAM | TOFU |
| `trust` | hexraw | 0x5a | NVRAM (root certificate override) | TOFU |
| `ak-public` | hexraw | 0x60 | Memory | `akpub` |
| `ak-name` | hexraw | 0x63 | Memory | `akpub` |
| `ak-type` | string | 0x64 | Memory | `akpub` |
| `sb` | string | 0x65 | Memory | `akpub` (`1` = Secure Boot enabled, `0` = disabled) |
| `quote` | hexraw | 0x61 | Memory | `quote` |
| `quote-sig` | hexraw | 0x62 | Memory | `quote` |

Persistent settings are cleared with `nvclear`, which deletes `server-fingerprint` and `trust` as settings in the `nvo` block and reports each as `cleared`, `not present` or `could not clear`; any failure yields a non-zero exit with `incomplete`. The equivalent single-setting form is:

```text
clear nvo/server-fingerprint  # remove the TOFU pin; repinned on next HTTPS connection
```

A bare `clear server-fingerprint` or an empty `set server-fingerprint` only removes the in-memory block and never reaches the NVS backend. The AK is not persisted through iPXE settings; clearing the TPM or replacing the mainboard loses the original AK, and the device must be deleted from the ledger and re-admitted.

## TOFU (unsigned debugging artifacts)

TOFU applies only to unsigned debugging artifacts and is not part of the deployment path; signed firmware trusts only the boot CA embedded at build time. The behavior below is automatic in the TLS handshake path, with no command or configuration item.

| State | Condition | Behavior |
| --- | --- | --- |
| First contact | No `server-fingerprint`, certificate validation fails | Accept the handshake, store the leaf certificate SHA-256 fingerprint in `server-fingerprint`, and mirror it into `trust` |
| Pinned and matching | Fingerprint exists and matches | Validation passes; downloads proceed |
| Pinned and mismatching | Fingerprint exists but differs | Reject the handshake; no HTTP request is sent and the existing pin is not overwritten |

Constraints:

- The fingerprint is the **SHA-256 of the leaf certificate DER**; verify independently with `openssl x509 -outform DER | sha256sum`.
- The pin is a single global anchor: the firmware trusts only the certificate pinned on the first HTTPS connection. Every HTTPS target must share that certificate or chain to it; other traffic can use TFTP/HTTP.
- HTTPS uses the native iPXE TLS implementation, limited to TLS 1.2.
- After control-plane certificate rotation, unsigned artifacts must clear `server-fingerprint` and pin again, or boot will be refused.

## First hop and boot-script entry

The first hop is dual-stack:

| Path | Address and boot-server source | First-stage firmware | Boot-script entry |
| --- | --- | --- | --- |
| IPv4 | DHCPv4 address and `next-server` | TFTP (UDP 69) | iPXE fetches `boot.ipxe` over TFTP, then chains `https://${next-server}:${https-port}/tftp/boot.ipxe.cfg` |
| IPv6 | RA/DHCPv6 address; DHCPv6 option 59 supplies the boot URL | TFTPv6 (UDP 69) | UEFI PXE (non-iPXE user class) receives `tftp://[<controller-ip>]/snponly.efi` by default and `tftp://[<controller-ip>]/ipxe.efi` with `boot_firmware=full`; the iPXE user class receives `https://[<controller-ip>]:<port>/boot/ipxe`, and default firmware chains `${netX.dhcpv6/filename}` from DHCPv6 option 59 when `${next-server}` is absent |

The anonymous endpoint `GET /boot/ipxe` returns a script of this form, which presets the controller address and HTTPS entry before chaining `boot.ipxe.cfg`:

```ipxe
#!ipxe
set controller_ip fd00:80::1
set https-port 443
set https-url https://[fd00:80::1]:443/
chain --autofree ${https-url}tftp/boot.ipxe.cfg ||
isset ${menu-url} && chain --replace --autofree ${menu-url} ||
```

- `controller_ip` is a bare address. The endpoint returns 404 when `spec.networking.ipv6` is not declared.
- `https-port` is the configured control-plane HTTPS port (`KURRENT_HTTPS_PORT`, default 443); `https-url` is the absolute URL of that entry.
- `boot.ipxe.cfg` derives defaults only when a variable is unset: IPv4 uses DHCP `next-server` and the default port 443; preset `controller_ip`, `https-port` and `https-url` are reused verbatim. `menu-url` is assembled from `https-url`, and `storager-ip` defaults to the bare `controller_ip`.
- `boot.ipxe` defaults `https-port` to 443 only when unset and chains the IPv4 config path only when `next-server` exists; loading it over HTTPS does not break when `next-server` is absent.
- Device identity uses the NIC setting `${netX/mac}` (snapshotted as `q-mac` / `q-net-mac`), not the DHCPv4-only `${mac}`. On IPv6-only boots the hostname may be empty; `/boot-vars` resolves the device through the MAC ledger and uses the hostname only as a fallback for legacy records.
- HTTP query parameters in all boot scripts are first snapshotted into string variables (`q-*`) and then encoded with `:uristring`; iPXE's `:uristring` overrides the setting's native type, so non-string settings must first be stored with `set`. Both unsigned and signed `boot.ipxe.cfg` / `sb-boot.ipxe.cfg` follow this rule.
- There is no DUID model and no DHCPv6 static hostname or address binding; the MAC-to-hostname mapping in `dhcp-hosts.conf` applies to IPv4 only.
- Deployment-path signed firmware does not fetch scripts from `/boot/ipxe`; it uses the embedded static scripts, boot CA and boot HTTPS port (default 4443). At runtime it resolves the controller address in order from an explicit build-time `CONTROLLER_IP` override (IPv4 or IPv6 literal), DHCPv4 `next-server`, or the host in the DHCPv6 option 59 HTTPS URL. The option 59 port and path are ignored, and connections always use the embedded port and boot CA. IPv6 is bracketed in HTTPS URLs, and the certificate SAN must cover that address.

### Secure Boot artifacts and manifest

One signed build produces two required artifacts: `snponly-sb.efi` (default first hop) and `ipxe-sb.efi` (all-driver first hop for `boot_firmware=full`); enabling the no-shell option also produces `snponly-sb-noshell.efi` and `ipxe-sb-noshell.efi`. All `pxe-uefi` and `direct-uefi` artifacts embed `auto.ipxe`, and signed artifacts additionally embed the static scripts, boot CA, boot port and optional fixed controller.

`manifest.json` uses only the multi-artifact v2 shape, with no single-artifact compatibility fields:

```json
{
  "profile": "secureboot",
  "upstream_commit": "<commit>",
  "boot_https_port": 4443,
  "controller_source": "dynamic",
  "controller": null,
  "controller_url_host": null,
  "artifacts": {
    "snponly": {"file": "snponly-sb.efi", "sha256": "<hex>", "size": 123},
    "ipxe": {"file": "ipxe-sb.efi", "sha256": "<hex>", "size": 456}
  },
  "signer": "<RFC2253 subject>",
  "boot_ca_sha256": "<hex>",
  "built_at": "<ISO-8601>",
  "tofu": false
}
```

`controller_source=dynamic` requires `controller` and `controller_url_host` to be `null`; `controller_source=fixed` requires `controller` to be a normalized bare IP (rejecting loopback/unspecified/link-local/multicast and IPv4-mapped IPv6) and `controller_url_host` its URL host form (bracketed for IPv6). When no-shell artifacts are built, `noshell_artifacts` is added with the same `snponly` / `ipxe` keys and `file`, `sha256` and `size` entries. The firmware repository's `tools/verify-sb.sh`, the main repository's `tools/secureboot/verify_manifest.py` and the control plane's `/boot-assets` all validate the required artifacts, optional `noshell_artifacts`, hashes and sizes, signer, port, boot CA and controller fields in this shape; the USB export script copies only public artifacts listed in the manifest.

## Challenge-attestation

The control plane issues a one-time nonce:

```text
GET /devices/challenge?mac=<MAC>
→ #!ipxe
  set nonce <64 hex characters>
```

The device runs:

```text
quote ${nonce}
```

Control-plane verification:

| Item | Value |
| --- | --- |
| Quote body | TPMS_ATTEST: magic `0xFF544347`, type `TPM_ST_ATTEST_QUOTE` |
| `extraData` | The ASCII bytes of the nonce string (64 hex characters) |
| PCR selection | Fixed 0/2/4/7, SHA-256 only |
| PCR digest | 32-byte SHA-256 |
| AK signature | ASN.1 DER for ECC P-256; PKCS#1 v1.5 with SHA-256 for RSA-2048 |
| Transport encoding | hex (both quote and signature) |

Attestation requests support two encodings that share the same signature and baseline checks:

- **v1 four fields**: `nonce`, `quote`, `quote_sig` plus the AK registered in the device ledger.
- **v2 envelope**: a single `attestation` query parameter holding URL-encoded JSON, with an explicit version, AK claim and signature algorithm.

v2 envelope structure:

| Field | Value |
| --- | --- |
| `version` | `2` |
| `ak.type` | `ecc_p256` or `rsa2048`; must match the type registered in the device ledger |
| `ak.public` | AK public key SPKI DER hex; must match the registered value — the envelope cannot replace the verification key |
| `signature.alg` | `ecdsa-sha256-p256` or `rsassa-pkcs1v15-sha256-2048`; must match the actual AK type |
| `signature.value` | Signature over the quote bytes, hex |
| `quote` | TPMS_ATTEST raw bytes hex (same constraints as above) |
| `pcr.bank` | `sha256` |
| `pcr.selection` | `[0, 2, 4, 7]` |

`attestation` must not be combined with `quote` / `quote_sig`. An unknown `version`, a missing field or a structural mismatch is rejected as `quote_invalid`; a `signature.alg` that does not match the AK type is rejected as `algorithm_unsupported`. Neither failure consumes the nonce. The control plane records the attestation version and signature algorithm in the device ledger and the audit log.

The nonce is single-use, short-lived, and bound to the MAC. The challenge endpoint returns 404 for unknown, unclaimed, or revoked devices. Attestation does not include the hostname: identity is constrained by the device ledger entry, the AK, and the one-time nonce. The boot script takes the MAC from the NIC setting `${netX/mac}`, not the DHCPv4-only `${mac}`.

## Device reporting

```text
GET /devices/report?mac=<MAC>&ak_public=<hex>&ak_name=<hex>&ak_type=ecc_p256&ek_public_fingerprint=<64-hex>&ek_cert_fingerprint=<64-hex>&sb=1&uuid=...&manufacturer=...
```

Query parameter values must be URL-encoded; iPXE scripts first store native settings in string variables with `set`, then encode them with `:uristring` (`:uristring` overrides the setting type). Numeric settings follow the iPXE convention and are expanded in hexadecimal; the server must accept both hexadecimal and decimal parsing. Environments without SMBIOS type 17 do not provide memory fields; under SNP boot `${netX/chip}` is `snpnet`, and only native drivers report the chip model.

| Field | Meaning |
| --- | --- |
| `mac` | Required; the device NIC MAC (the boot script reads `${netX/mac}`) |
| `ak_public` | AK public key SPKI DER hex; paired with `ak_name` and required for registration and AK claiming |
| `ak_name` | TPM2B_NAME hex (68 hex: algorithm prefix + public-key digest) |
| `ak_type` | `ecc_p256` or `rsa2048`; required alongside `ak_public` and must match the actual key algorithm — missing or mismatched means no identity |
| `ek_public_fingerprint` | SHA-256 of EK public key SPKI DER (64 hex); required for registration and AK claiming |
| `ek_cert_fingerprint` | Optional: SHA-256 of EK certificate DER (64 hex); omit when no certificate exists |
| `sb` | Secure Boot state, `1` = enabled; must be `1` during registration |
| `uuid` | SMBIOS UUID; an existing value is never overwritten by a self-reported one |
| `manufacturer` / `product` / `serial` | Vendor, model, serial number |
| `cpumodel` | CPU model |
| `mem-total` / `mem-type` / `mem-speed` | Memory size, type, speed |
| `chip` / `busid` | NIC chip and PCI address |

Behavior:

- Existing device: merge the fingerprint and update `last_seen`; within the deployment enrollment window a valid AK and matching fingerprints complete the claim; the first valid report pins `tpm_fingerprint`, and any later change to the AK, EK public-key fingerprint or optional EK certificate fingerprint is rejected and audited without overwriting.
- Unknown MAC: admitted only when the deployment enrollment window is open, admission quota remains, a valid AK and EK public-key fingerprint are present, and `sb=1`; otherwise ignored.
- Revoked device: reports are ignored; the device is neither updated nor revived.
- The response is an empty `#!ipxe` script with no script side effects.

Fingerprints are firmware-reported data, not a TPM proof; without a vendor EK certificate chain, the first-use race inside the window still exists.

Reporting is unauthenticated and rate-limited by source IP.

## Boot variables

```text
GET /boot-vars?mac=<MAC>&hostname=<name>&nonce=<nonce>&quote=<hex>&quote_sig=<hex>
GET /boot-vars?mac=<MAC>&hostname=<name>&nonce=<nonce>&attestation=<url-encoded JSON>
```

Query parameter values must be URL-encoded; iPXE scripts first store native settings in string variables with `set`, then encode them with `:uristring` (`:uristring` overrides the setting type).

The first form is the v1 four-field encoding; the second is the v2 envelope encoding (structure under [Challenge-attestation](#challenge-attestation)). The response is a `#!ipxe` script by default; `format=json` returns the same fields as JSON (snake_case). The encoding does not change admission.

Admission order:

1. **Identify**: MAC → device ledger → `bound_worker_id`; hostname is only a fallback for legacy records, and when it is empty on IPv6-only boots identification relies on the MAC alone.
2. **Binding check**: a request carrying a MAC must come from the device bound to that Worker, or an empty script is returned.
3. **Attestation**: validate the quote structure, AK signature and `extraData == nonce`, then compare the PCR digest with the platform baseline. Requests that fail attestation never receive keys; with enforcement on by default they are rejected outright.
4. **Data-plane readiness**: the nvmet backend must have both an authentication key and a ready data-plane port, or nothing is projected.
5. **Projection**: emit the variables below, all valid only for this boot.

| Variable | Meaning | Condition |
| --- | --- | --- |
| `disk-nqn` | Full NQN of the system disk, passed through verbatim | A default disk exists |
| `storager-ip` | Bare IPv4/IPv6 data-plane address | A default disk exists and its storage node is registered |
| `data-plane-adrfam` | Data-plane address family: `ipv4` / `ipv6` | The address is a literal IP |
| `storager-uri-host` | URI host form: IPv4 verbatim, IPv6 as `[addr]` | The address is a literal IP |
| `nvmeof-tls-port` | Data-plane TLS port | nvmet backend with a ready port |
| `nvmeof-tls-psk` | TLS PSK derived from the authentication key | Attestation passed and a key exists |
| `nvmeof-secret` | DHHC-1 authentication key | Attestation passed and a key exists |
| `hostnqn` | The Worker's Host NQN | Node and disk NQN available |
| `os` / `os-version` | OS label for the menu | Default disk carries OS information |
| `menu-default` / `menu-timeout` | Auto-boot entry and timeout (milliseconds) | Always emitted |
| `base-iqn` | System disk identifier prefix (compatibility field) | A default disk exists |

Without a default disk, the control plane returns `menu-default=reboot` with a short timeout, so the device reboots while waiting for a disk or default selection. It never constructs a plaintext fallback.

## Boot script variables

`boot.ipxe.cfg` is maintained by the platform; operators normally do not edit it. It defines:

| Variable | Meaning |
| --- | --- |
| `controller_ip` | Control-plane address (bare IPv4/IPv6); unsigned paths take it from IPv4 `next-server` or `/boot/ipxe`, while signed firmware resolves it in order from an explicit override, `next-server`, and the DHCPv6 option 59 host |
| `https-port` / `https-url` | Control-plane HTTPS entry; reused when preset; when unset `https-port` defaults to 443 and `https-url` is assembled from `controller_ip` and the port |
| `menu-url` | Absolute URL of the menu script |
| `storager-ip` | Default data-plane address (bare IPv4/IPv6, defaults to `controller_ip`, overridable by `/boot-vars`) |
| `base-iqn` | Compatibility field (default retained by the platform boot scripts) |

## Data-plane URI

The menu assembles the NVMe/TCP root path as:

```text
nvme://<storager-uri-host>:<nvmeof-tls-port>/<disk-nqn>?secret=<nvmeof-secret>&tls_psk=<nvmeof-tls-psk>&tls_trsvcid=<nvmeof-tls-port>
```

- `storager-uri-host` is bracketed for IPv6 so the URI port is unambiguous; firmware must normalize it to a bare IPv6 address before writing NBCT `traddr` or calling kernel `nvme connect -a`.
- The IPv4 branch sets `netX/gateway` from `storager-ip`; the IPv6 branch uses RA/DHCPv6 routes and does not set the IPv4 gateway.
- `secret=` is appended when `nvmeof-secret` exists; legacy deployments without authenticated targets may omit it.
- `tls_psk` and `tls_trsvcid` are always appended for the firmware-side TLS 1.3 handshake.
- If `disk-nqn`, `nvmeof-tls-port`, or `nvmeof-tls-psk` is missing, the menu refuses to boot and does not fall back to a plaintext port.
- On success, `keep-san 1` keeps the SAN connection for the kernel and initramfs.

## NBCT and NBFT

**NBCT** (NVMe Boot Credentials Table) is an ACPI table the firmware installs at sanboot time, with one fixed-size record per authenticated session:

| Field | Content |
| --- | --- |
| `traddr` | Data-plane address |
| `trsvcid` | Data-plane port |
| `nqn` | Subsystem NQN |
| `hostnqn` | Host NQN |
| `secret` | DH-HMAC-CHAP key |

NBCT exists only in memory, never in NVRAM. The initramfs `nvmeof-connect` module reads `/sys/firmware/acpi/tables/NBCT*` and reconnects each entry with `--dhchap-secret` and `--hostnqn`, with no second network fetch for credentials; without NBCT it falls back to `nvme connect-all --nbft`.

**NBFT** (NVMe Boot Firmware Table) is the discovery table describing transport addresses, subsystems, and NIC information. iPXE-side NBFT generation is not in mainline yet; current verification chains inject an NBFT table to simulate the firmware-generated stage. The mainline firmware provides the NBCT relay; NBFT consumption lives in the initramfs.

## Version and compatibility

- The full chain requires firmware with the NVMe/TCP, authentication, NVS, TOFU, TPM AK and quote, Host NQN, and NBCT patches; firmware without a TPM identity cannot be admitted or obtain credentials.
- The control plane never sends keys to requests that fail attestation; enforcement is on by default.
- Attestation requests accept both the v1 four fields and the v2 envelope; the device ledger records the version and signature algorithm of the latest proof.
- Upgrading the control plane does not require a simultaneous firmware upgrade, but new variables (for example a new TLS port) must be consumable by the firmware; check firmware capabilities before upgrading.
- IPv6-only boot requires firmware support for TFTPv6, DHCPv6 option 59 and bounded address-family initialization (the `${netX.dhcpv6/filename}` chain); signed firmware extracts the host from the option 59 HTTPS URL and uses the embedded boot CA and boot port, and the certificate SAN must cover that address.

## Security boundary

- Keys are injected only after attestation; `/boot-vars` provides no registration channel.
- The AK private key cannot be exported, so a booted system cannot read or copy the device identity; attestation covers PCR 0/2/4/7, not runtime.
- The first hop depends on Secure Boot verifying signed firmware (the same for IPv4 and IPv6); signed firmware trusts only the boot CA embedded at build time and never first-contact trust.
- Clearing the TPM or replacing the mainboard loses the original AK; delete the ledger entry and re-admit the device. Decommissioned devices should clear `server-fingerprint`.

## What's next

- [Build Signed Firmware](../tasks/build-firmware.md)
- [Deliver Signed Firmware](../tasks/deploy-firmware.md)
- [Firmware Implementation Reference](./firmware-implementation.md)
- [Device Identity](../concepts/boot-chain/device-identity.md)
- [Boot Chain](../concepts/boot-chain.md)
- [Security Model](../concepts/architecture/security.md)
- [API Reference](./api/index.md)
