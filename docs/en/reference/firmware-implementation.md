# Firmware Implementation Reference

This page records implementation-side firmware reference material: the boot and connection flow, patch set, NIC support and known issues. The interface between firmware and the platform (TPM identity commands, NV settings, challenge-attestation, device reporting and boot variables) is covered in the [Firmware Contract](./firmware-contract.md); building and artifact selection are covered in [Build Signed Firmware](../tasks/build-firmware.md), deployment in [Deliver Signed Firmware](../tasks/deploy-firmware.md), and boot-chain concepts in the [Boot Chain](../concepts/boot-chain.md).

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
| Mellanox ConnectX-4 / 5 / 6 / 7 (25G-100G) | `pxe-uefi/snponly.efi` or `direct-uefi/snponly.efi` | Zero adaptation; subject to the SNP firmware storage-boot hang defect |
| Broadcom bnx2x family (BCM57710/57711/57712/57800/57810/57840) | Same | Card carries an official boot ROM; subject to the SNP firmware storage-boot hang defect |

### Unsupported

| NIC | Scenario | Notes |
| --- | --- | --- |
| Realtek USB RTL8152 / 8153 / 8156 | USB-C to RJ45 | No iPXE driver |
| Modern WiFi such as Intel AX and Realtek 88 series | Laptop wireless | Only legacy prism2/rtl818x |

### Known issues

- **Some Realtek RTL8168 revisions**: native driver initialization hangs; fall back to `snponly`.
- **SNP firmware storage-boot hang defect**: affects every NIC that can only use the firmware SNP driver; the `snponly` path carries the same risk.
- **Intel I219**: requires `INTEL_PBSIZE_RST` / `NO_PHY_RST` handling, a historical defect fix.
- **Marvell/Aquantia AQC**: official lightweight implementation; link depends on hardware autonegotiation. AQC113 dynamic firmware loading is not implemented and returns `-ENOTSUP` when the firmware is blank.
- **82599 / X550 (SFP+)**: compatibility depends on optical module quality.

### Measurements

| Date | NIC | Firmware | Result |
| --- | --- | --- | --- |
| 2026-08-07 | Realtek RTL8125 | SNP firmware | Storage boot mount hangs |
| 2026-08-09 | Realtek RTL8168 | Native driver | Some revisions hang during initialization; SNP fallback |
| 2026-08-10 | Intel e1000 (82540EM and similar) | `direct-uefi` | Passed |
| 2026-08-11 | Realtek RTL8125 | Custom firmware (0001) | Works |

Selection order: prefer NICs covered by native drivers; for server NICs without a native driver but with a UEFI boot ROM, use the `snponly` artifact and assess the SNP firmware storage-boot hang risk; validate RTL8126 on the target motherboard before production; do not use USB NICs or WiFi for diskless boot.

## What's next

- [Firmware Contract](./firmware-contract.md)
- [Build Signed Firmware](../tasks/build-firmware.md), [Deliver Signed Firmware](../tasks/deploy-firmware.md)
- [Distribution Matrix](./distributions.md)
- [Boot Chain](../concepts/boot-chain.md)
- [Security Model](../concepts/architecture/security.md)
- Firmware repository source, patches and research notes: <https://github.com/dutyc/kurrent-firmware>
