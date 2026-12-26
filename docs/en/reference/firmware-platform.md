# Firmware Platform Reference

The platform-side firmware reference includes the patch set, device information fields, NIC support matrix, target configuration and server-side errors. The interface between firmware and the platform (commands, NV, TOFU for unsigned debugging, challenge-attestation and boot variables) is covered in the [Firmware Contract](./firmware-contract.md); building and artifact selection are covered in [Build Signed Firmware](../tasks/build-firmware.md), deployment in [Deliver Signed Firmware](../tasks/deploy-firmware.md).

## Capability Overview

| Capability | Summary | Reference |
| --- | --- | --- |
| NVMe/TCP SAN boot | Built-in `nvmetcp` driver connects to the data plane with TLS 1.3 PSK and boots the system disk after DH-HMAC-CHAP authentication | [Boot Chain](../concepts/boot-chain.md), [Firmware Boot Flow](#firmware-boot-flow) |
| Credential relay | Installs the NBCT credentials table; initramfs reads NBFT/NBCT and reconnects to rootfs with the same credentials | [Hand-over to the Kernel](../concepts/boot-chain/handover.md) |
| NIC support | Native drivers, protocol-layer path and unsupported range | [NIC support](#nic-support) |
| Distribution matrix | Master-image customization and full cold-boot acceptance for 8 distributions | [Distribution Matrix](./distributions.md) |
| Secure Boot | Signed first hop, embedded boot CA and platform-key enrollment | [Build Signed Firmware](../tasks/build-firmware.md), [Deliver Signed Firmware](../tasks/deploy-firmware.md), [Provision Target Trust Stores](../tasks/enroll-platform-keys.md) |
| No-console shell | `--no-console-shell` artifacts without shell or Ctrl-B, rebooting on failure | [Build Signed Firmware](../tasks/build-firmware.md#artifacts) |

## Firmware Boot Flow

The firmware-side sequence from first hop to hand-over follows below; control-plane admission, variable projection and trust boundaries are covered in the [Boot Chain](../concepts/boot-chain.md).

1. **First hop and script entry**: UEFI loads the signed `snponly.efi` or `ipxe.efi` verified through `db`. The image embeds the boot scripts, boot CA and boot HTTPS port; `embed/auto.ipxe` initializes IPv6 and DHCPv4 concurrently with `ifconf --any`, chains `tftp://${next-server}/boot.ipxe` when `${next-server}` exists, and otherwise chains `${netX.dhcpv6/filename}` from DHCPv6 option 59 (the HTTPS URL of `/boot/ipxe`), obtaining the menu, variables and challenge endpoint anchored by the boot CA.
2. **Identity and projection**: firmware takes the MAC from `${netX/mac}`, exports the TPM AK with `akgen`/`akpub`, and produces an attestation over PCR 0/2/4/7 with `quote`; after `/devices/challenge` and `/boot-vars` verify it, the control plane returns `disk-nqn`, `storager-uri-host`, `nvmeof-secret`, `nvmeof-tls-psk`, `nvmeof-tls-port` and related variables. Commands and variable fields are covered in the [Firmware Contract](./firmware-contract.md).
3. **NVMe/TCP session**: `sanboot nvme://<storager-uri-host>:<trsvcid>/<disk_nqn>?...` is handled by the `nvmetcp` driver. An IPv6 URI host is bracketed and normalized to a bare address before opening connections and writing NBCT. When the URI port equals `tls_trsvcid`, the connection completes the TLS 1.3 PSK handshake first (PSK identity `NVMe0R01 <hostnqn> <subsysnqn>`) before entering the NVMe/TCP protocol phases; otherwise it is a plaintext connection for local test targets only, with no plaintext fallback on the production path.
   - Admin connection: after the TCP/TLS connection is established, the driver sends ICReq/ICResp and uses Connect to establish the admin queue (qid 0); when the target requires authentication it runs DH-HMAC-CHAP (Negotiate → Challenge → Reply → Success1), then Property Set (`CC.EN=1`), Identify Controller and Identify Namespace in order.
   - I/O connection: after Identify Namespace succeeds, it opens a second connection, repeats TCP/TLS and ICReq/ICResp, and uses Connect to establish the I/O queue (qid 1); the session then becomes ready for block I/O.
4. **Exposure and hand-over**: `sanboot` exposes the target disk as an EFI Block I/O device to the on-disk GRUB and kernel; firmware installs the NBCT ACPI table with the target, port, subsystem NQN, host NQN, DHHC-1 key and TLS parameters. After kernel start, the initramfs `nvmeof-connect` reads NBFT/NBCT and reconnects to rootfs with `--tls` on the same port.

To diagnose connection-phase issues, rebuild firmware with `DEBUG=nvmetcp:3` or `DEBUG=nvmetcp,nvmetcp_auth:3`; a successful session logs `sending Property Set (CC)`, `namespace 1: N blocks of 4096 bytes` and `I/O queue established`.

## Patch set

Patches are applied in filename order; if any patch fails against the pinned baseline, the build fails. The current chain has fourteen patches:

| No. | Name | Content |
| --- | --- | --- |
| 0001 | `realtek-adaptation` | Native driver adaptation for the RTL8125 family and RTL8126 |
| 0002 | `makefile-ipxe-debug` | Debug targets inherit the full NIC driver set |
| 0003 | `snponly-local-boot` | Local-media boot falls back to SNP/NII/MNP devices |
| 0004 | `device-info-collection` | SMBIOS memory fields and PCI NIC chip names |
| 0005 | `nvmeof-adaptation` | NVMe/TCP SAN driver, DH-HMAC-CHAP, authentication timing fixes, and `hostnqn` |
| 0006 | `efi-nvs-backend` | EFI variable NVS backend, including empty-block deletion semantics |
| 0007 | `tofu-fingerprint` | TOFU fingerprint pinning and verification |
| 0008 | `nvclear-command` | `nvclear` command that clears the TOFU fingerprint and trust anchor from NVRAM |
| 0009 | `nvmetcp-nbct-acpi-table` | NBCT ACPI table and kernel credential handoff |
| 0010 | `tls13-psk` | TLS 1.3 PSK client and record layer |
| 0011 | `tpm-attestation` | TPM 2.0 AK creation and persistence, PCR quote, and the `akgen` / `akpub` / `quote` commands |
| 0012 | `sbenroll` | Secure Boot platform-key enrollment command `sbenroll` (writes PK → KEK → db, idempotently, with the result in `sbenroll-result`) |
| 0013 | `dhcpv6-bootfile-host` | Derives `bootfile-host` / `bootfile-uri-host` from DHCPv6 option 59 (accepts IPv4 or bracketed IPv6 literal hosts in an https URL) |
| 0014 | `ifconf-any-family` | Concurrent family initialization via `ifconf --any`, cancelling the remaining configurators on the first success |

Besides the patches, `embed/auto.ipxe` is a build-level EMBED asset compiled via `EMBED=` into all `pxe-uefi` and `direct-uefi` artifacts; it is not part of the patch sequence. Licensing differs across the set: the RTL8125/8126 adaptation is GPL-2.0 only and may not be redistributed under UBDL; the other patches follow their file-header terms. Read `patches/README` before redistribution.

## Device information fields

Firmware collects four groups of settings and reports them over HTTP GET:

| Group | Settings | Source |
| --- | --- | --- |
| Identity | `uuid`, `manufacturer`, `product`, `serial`, `board-serial`, `asset` | SMBIOS types 1/2/3 |
| CPU | `cpuvendor`, `cpumodel` | CPUID |
| Memory | `mem-total`, `mem-type`, `mem-speed` | SMBIOS type 17 (patch 0004) |
| NIC | `netX/mac`, `netX/chip`, `netX/busid`, `netX/bustype`, `netX/linktype` | netdev settings; `chip` enabled by patch 0004 |

Numeric settings follow the iPXE convention and are expanded as hexadecimal; the server must accept both hexadecimal and decimal parsing. Strings may contain spaces and special characters, so confirm URL encoding before reporting. Environments without SMBIOS type 17 do not provide memory fields; under SNP boot `${netX/chip}` reports `snpnet`, and only native drivers report the chip model. See the [firmware contract](./firmware-contract.md#device-reporting) for field-level details. The boot script takes the device identity MAC from `${netX/mac}`, not the DHCPv4-only `${mac}`.

## NIC support

Adaptation focuses on 2.5G/5G and faster NICs; gigabit and Fast Ethernet remain at upstream baseline support and receive no new adaptation. The following reflects the driver device tables and measurements of the pinned baseline plus custom patches; the range may change after an upstream upgrade.

### Native drivers

- **Intel e1000e family (82540 through the latest I219 stepping)** — `intel.c`; verified on physical hardware (`direct-uefi`).
- **Intel I210 / I211 / I350 / 82576** — `intel.c`; includes the common server I350.
- **Intel I225 / I226 (2.5G)** — `intel.c`; all steppings covered.
- **Intel 82599 / X540 / X550 / X553 / X552 (10G)** — `intelx.c`; includes X553-AT.
- **Intel X710 / XL710 (10G / 40G)** — `intelxl.c`; common on servers.
- **Intel E810 / E823 (25G / 100G)** — `ice.c`; newer driver.
- **Realtek RTL8136 / 8139 / 8129 / 8167 / 8168 / 8169** — `realtek.c`; upstream baseline.
- **Realtek RTL8125 family (2.5G)** — `realtek.c` (0001); physical DHCP verified.
- **Realtek RTL8126 (5G)** — `realtek.c` (0001); compiles; hardware validation pending.
- **Marvell/Aquantia AQC100-114 (10G / 5G / 2.5G)** — `aqc1xx.c`; full device-table coverage.
- **Broadcom BCM57xx gigabit** — `tg3`; broad coverage.
- **Broadcom BCM5706/5708 and similar** — `bnx2`; older 1G/10G family.
- **Broadcom NetXtreme-E (BCM957xxx)** — `bnxt`; newer server family.
- **virtio / vmxnet3 / ENA / GVE / netvsc** — virtualized environments.
- **AX88179, LAN7800, SMSC95xx/75xx, DM96xx, CDC ECM/NCM** — the only supported USB NIC classes.

### Protocol layer

When a server NIC ships a UEFI SNP stack, no in-firmware driver is required; use `snponly.efi` directly. This path covers UEFI only; legacy BIOS/UNDI artifacts are not in the current build manifest.

| NIC | Path | Notes |
| --- | --- | --- |
| Mellanox ConnectX-4 / 5 / 6 / 7 (25G-100G) | `pxe-uefi/snponly.efi` or `direct-uefi/snponly.efi` | Zero adaptation; subject to the SNP iSCSI hang defect |
| Broadcom bnx2x family (BCM57710/57711/57712/57800/57810/57840) | Same | Card carries an official boot ROM; subject to the SNP iSCSI hang defect |

### Unsupported

| NIC | Scenario | Notes |
| --- | --- | --- |
| Realtek USB RTL8152 / 8153 / 8156 | USB-C to RJ45 | No iPXE driver |
| Modern WiFi such as Intel AX and Realtek 88 series | Laptop wireless | Only legacy prism2/rtl818x |

### Known issues

- **Some Realtek RTL8168 revisions**: native driver initialization hangs; fall back to `snponly`.
- **SNP iSCSI hang defect**: affects every NIC that can only use the firmware SNP driver; the `snponly` path carries the same risk.
- **Intel I219**: requires `INTEL_PBSIZE_RST` / `NO_PHY_RST` handling, a historical defect fix.
- **Marvell/Aquantia AQC**: official lightweight implementation; link depends on hardware autonegotiation. AQC113 dynamic firmware loading is not implemented and returns `-ENOTSUP` when the firmware is blank.
- **82599 / X550 (SFP+)**: compatibility depends on optical module quality.

### Measurements

| Date | NIC | Firmware | Result |
| --- | --- | --- | --- |
| 2026-08-07 | Realtek RTL8125 | SNP firmware | iSCSI mount hangs |
| 2026-08-09 | Realtek RTL8168 | Native driver | Some revisions hang during initialization; SNP fallback |
| 2026-08-10 | Intel e1000 (82540EM and similar) | `direct-uefi` | Passed |
| 2026-08-11 | Realtek RTL8125 | Custom firmware (0001) | Works |

Selection order: prefer NICs covered by native drivers; for server NICs without a native driver but with a UEFI boot ROM, use the `snponly` artifact and assess the SNP iSCSI hang risk; validate RTL8126 on the target motherboard before production; do not use USB NICs or WiFi for diskless boot.

## IPv6 first hop

The first hop is dual-stack. IPv4 uses DHCPv4 `next-server` and TFTP; IPv6 uses RA/DHCPv6 addresses, TFTPv6 (UDP 69) first-stage firmware and DHCPv6 option 59:

- dnsmasq uses DHCPv6 option 59 (`option6:bootfile-url`) to serve `tftp://[<controller-ip>]/snponly.efi` to UEFI PXE and `https://[<controller-ip>]:<port>/boot/ipxe` to the iPXE user class;
- firmware `embed/auto.ipxe` initializes IPv6 and DHCPv4 concurrently with `ifconf --any` (bounded timeouts, cancelling the other family on the first success, and falling back to DHCPv4 only when IPv6 has an address but no boot information); it chains `tftp://${next-server}/boot.ipxe` when `${next-server}` exists, and chains `${netX.dhcpv6/filename}` from DHCPv6 option 59 when it is absent (IPv6-only);
- the control plane `/boot/ipxe` presets `controller_ip`, `https-port` and `https-url` before chaining `boot.ipxe.cfg`, which derives defaults from IPv4 `next-server` and the default port only when variables are unset;
- device identity uses `${netX/mac}`; on IPv6-only boots the hostname may be empty and `/boot-vars` identifies the device by MAC. There is no DUID model and no DHCPv6 static hostname or address binding;
- the Secure Boot build discovers the controller address at runtime by default: build-time `CONTROLLER_IP` is an explicit override only; otherwise it uses DHCPv4 `next-server` and then the host in the DHCPv6 option 59 HTTPS URL. An IPv6 literal is bracketed in HTTPS URLs, and the certificate SAN must cover that address.

IPv4 and IPv6 first-hop scripts, config rendering, the `/boot/ipxe` endpoint, and IPv6-only, dual-stack and Secure Boot dynamic IPv6 controller boots have been validated in local QEMU/OVMF; all eight distributions have completed full cold-boot acceptance against the real control plane (seven with Secure Boot + TPM and Arch Linux without Secure Boot), and IPv6 boot on the dual-stack deployment has been validated to a login prompt with TPM `proven` on the seven Secure Boot + TPM distributions. IPv6-only control-plane deployment without an IPv4 declaration, the Arch Linux IPv6 matrix and real hardware remain unverified.

## Target configuration

The NQN and address below are for local validation and use the production format `nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0123456789ab`; production disk NQNs are generated by the control plane from `spec.agent.nqnBase`, default prefix `nqn.2026-07.com.kurrent`. The NQN in the `sanboot` URI must match the actual target subsystem.

Without authentication:

```bash
NQN="nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0123456789ab"
IMG=/path/to/backing.img
SYS=/sys/kernel/config/nvmet/subsystems/$NQN
PORT=/sys/kernel/config/nvmet/ports/1

mkdir -p "$SYS"
echo 1 > "$SYS/attr_allow_any_host"
mkdir -p "$SYS/namespaces/1"
echo -n "$IMG" > "$SYS/namespaces/1/device_path"
echo 1 > "$SYS/namespaces/1/enable"

mkdir -p "$PORT"
echo ipv4 > "$PORT/addr_adrfam"
echo tcp  > "$PORT/addr_trtype"
echo 127.0.0.1 > "$PORT/addr_traddr"
echo 4420 > "$PORT/addr_trsvcid"
ln -sf "$SYS" "$PORT/subsystems/$NQN"
```

Place the backing file in a directory with sufficient permissions and space; some environments restrict `/tmp`.

The DH-HMAC-CHAP key format is `DHHC-1:XX:<base64(key + CRC32)>`:

```bash
python3 -c 'import zlib,base64; k=b"0123456789abcdef0123456789abcdef"; \
print("DHHC-1:01:"+base64.b64encode(k+zlib.crc32(k).to_bytes(4,"little")).decode())'
```

`XX` must be two digits; `01` means SHA-256. CRC32 must use the standard final value (including the final XOR) and is appended little-endian after the key. Incorrect prefix length or CRC makes nvmet reject the key with `base64 key decoding error -1` or `dhchap status 2`.

Linux 7.0+ configfs layout:

```bash
HOSTNQN="nqn.2014-08.org.ipxe:ipxe"
HOST_DIR=/sys/kernel/config/nvmet/hosts/$HOSTNQN

echo 0 > "$SYS/attr_allow_any_host"
mkdir -p "$HOST_DIR"
echo -n "$KEY" > "$HOST_DIR/dhchap_key"
echo ffdhe4096 > "$HOST_DIR/dhchap_dhgroup"
ln -sf "$HOST_DIR" "$SYS/allowed_hosts/$HOSTNQN"
```

`allowed_hosts/` uses symlinks, not directories; `attr_allow_any_host=1` makes the kernel skip authentication. Older kernels expose a different authentication interface; follow the actual kernel documentation.

### Server-side error reference

| Symptom | Cause | Action |
| --- | --- | --- |
| `base64 key decoding error -1` | The `DHHC-1:XX:` prefix is shorter than 10 bytes | Keep the two-digit prefix |
| `dhchap status 2` | The key CRC32 is not the final value | Regenerate with `zlib.crc32` |
| Unauthenticated connection succeeds | `attr_allow_any_host=1` | Set it to 0 and recreate the subsystem |
| `Can't set allow_any_host when explicit hosts are set!` | Stale `allowed_hosts/` link | Remove the old link and retry |

### Host NQN

Firmware's default Host NQN comes from the SMBIOS UUID; when QEMU/OVMF provides no UUID, it falls back to the fixed `nqn.2014-08.org.ipxe:ipxe`. The control plane issues `hostnqn` per Worker and overrides the default through the `hostnqn` setting. When the target sets `allow_any_host=0`, the `hosts/` directory name must match the value the device actually sends.

## sanboot and data-plane TLS

```text
sanboot nvme://<traddr>:<trsvcid>/<nqn>[?secret=<DHHC-1 key>]
```

Without authentication:

```text
sanboot nvme://10.0.2.2:4420/nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0123456789ab
```

With authentication:

```text
sanboot nvme://10.0.2.2:4420/nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0123456789ab?secret=DHHC-1:01:...
```

An IPv6 target uses brackets in the URI; firmware normalizes `traddr` to a bare IPv6 address for the target connection and NBCT:

```text
sanboot nvme://[fd00:80::3]:4421/nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0123456789ab?secret=DHHC-1:01:...
```

On success the log shows `sending Property Set (CC)`, `namespace 1: N blocks of 4096 bytes`, and `I/O queue established`, after which control passes to GRUB on the disk.

Keys are never embedded in firmware. Device identity is a TPM 2.0 AK whose private key cannot be exported: `akgen` creates and persists it on first boot, `akpub` exports the SPKI and TPM2B_NAME for `/devices/report` enrollment, and each subsequent boot uses `quote` to attest PCR 0/2/4/7 with SHA-256, reported as a v2 envelope (a single URL-encoded `attestation` parameter). The control plane injects credentials from `/boot-vars` only after verifying the signature, the nonce binding, and the PCR baseline:

```ipxe
dhcp || goto failed
set q-mac ${net0/mac}
set q-hostname ${hostname}
chain --autofree https://<control-plane>/devices/challenge?mac=${q-mac:uristring} || goto failed
isset ${nonce} || goto failed
quote ${nonce} || goto failed
set q-nonce ${nonce}
set sigalg ecdsa-sha256-p256
iseq ${ak-type} rsa2048 && set sigalg rsassa-pkcs1v15-sha256-2048 ||
set attestation {"version":2,"ak":{"type":"${ak-type}","public":"${ak-public}"},"signature":{"alg":"${sigalg}","value":"${quote-sig}"},"quote":"${quote}","pcr":{"bank":"sha256","selection":[0,2,4,7]}}
chain --autofree https://<control-plane>/boot-vars?mac=${q-mac:uristring}&hostname=${q-hostname:uristring}&nonce=${q-nonce:uristring}&attestation=${attestation:uristring} \
  || goto failed
sanboot nvme://<traddr>:<trsvcid>/<nqn>?secret=${nvmeof-secret}
:failed
shell
```

When data-plane TLS is enabled, the control plane also issues `nvmeof-tls-psk` and `nvmeof-tls-port`; the script appends `&tls_psk=${nvmeof-tls-psk}&tls_trsvcid=${nvmeof-tls-port}` to the URI. If the port or key is missing, the script must enter the failure branch and must not fall back to the plaintext port. `/boot-vars` does not require a login session; credentials are injected only after the one-time nonce and a valid device quote (AK signature, `extraData` equal to the nonce, PCR matching the baseline). Unproven requests receive only non-credential variables.

When the `sanboot` URI port equals `tls_trsvcid`, firmware performs a TLS 1.3 PSK handshake for that connection:

- The PSK identity is `NVMe0R01 <hostnqn> <subsysnqn>`.
- Patch 0010 implements the handshake and record layer with `TLS_AES_128_GCM_SHA256` and `psk_dhe_ke`.
- The same parameters travel with NBCT to initramfs; the kernel injects the PSK into the `.nvme` keyring and reconnects to the data port with `--tls`.

The default path encrypts both the firmware segment and the kernel segment. HTTPS boot assets still use iPXE native TLS (up to 1.2), independent of data-plane TLS 1.3.

## What's next

- [Firmware Contract](./firmware-contract.md)
- [Build Signed Firmware](../tasks/build-firmware.md), [Deliver Signed Firmware](../tasks/deploy-firmware.md)
- [Distribution Matrix](./distributions.md)
- [Boot Chain](../concepts/boot-chain.md)
- [Security Model](../concepts/architecture/security.md)
- Firmware repository source, patches and research notes: <https://github.com/dutyc/kurrent-firmware>
