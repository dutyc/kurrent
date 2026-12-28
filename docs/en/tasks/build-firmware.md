# Build Signed Firmware

Firmware is built in the separate [kurrent-firmware](https://github.com/dutyc/kurrent-firmware) repository: pull upstream iPXE at a pinned baseline, apply the patch set in order, embed the static script and trust anchors, and produce UEFI artifacts. The first hop on the deployment path uses the signed artifacts from `build-sb.sh`.

![Firmware pipeline: from the upstream iPXE baseline to a booting device](/diagrams/en/firmware-pipeline.svg)

## Before you begin

- A Linux x86_64 build machine with `git`, `make`, `gcc`, `openssl`, `python3` and `sbsigntool` (`sbsign` / `sbverify`).
- Access to the upstream iPXE repository; the first build caches the source.
- The signed build needs the artifact signing key and certificate plus the boot CA certificate; writing platform keys on the first network boot additionally needs the offline PK / KEK keys and certificates.

## Signed build

```bash
git clone https://github.com/dutyc/kurrent-firmware
cd kurrent-firmware
SB_KEY=/path/to/artifact-signing.key \
SB_CERT=/path/to/artifact-signing.crt \
BOOT_CA_CERT=<state-root>/control-plane/state/pki/ca/boot/ca.crt \
SB_PK_KEY=/path/to/pk.key SB_PK_CERT=/path/to/pk.crt \
SB_KEK_KEY=/path/to/kek.key SB_KEK_CERT=/path/to/kek.crt \
./build/build-sb.sh
```

| Variable | Required | Meaning |
| --- | --- | --- |
| `SB_KEY` / `SB_CERT` | Yes | Artifact signing key and certificate |
| `BOOT_CA_CERT` | Yes | The control plane's boot CA certificate, embedded in the image |
| `BOOT_HTTPS_PORT` | No | Boot HTTPS port, default `4443`, embedded in the image and must match the control plane |
| `CONTROLLER_IP` | No | Explicit override of the controller address; accepts a bare IPv4 or IPv6 literal. When omitted, firmware discovers it at runtime from DHCPv4 `next-server` or the host in the DHCPv6 option 59 HTTPS URL. An IPv6 literal is bracketed in HTTPS URLs and the certificate SAN must cover it; a fixed override records `controller_source=fixed` in the manifest |
| `KURRENT_SB_NO_CONSOLE_SHELL` | No | When set to `1`, also builds the no-shell variants `snponly-sb-noshell.efi` and `ipxe-sb-noshell.efi` |
| `SB_PK_KEY` / `SB_PK_CERT` / `SB_KEK_KEY` / `SB_KEK_CERT` | As a group | Offline PK / KEK keys and certificates for platform key enrollment; all four are set together or omitted together. Without them the image carries no enrollment data and `sbenroll` always reports `failed` |
| `SB_MS_UEFI_CA_CERT` | No | The Microsoft UEFI CA certificate written into `db`, default `build/certs/MicrosoftUEFI-CA-2011.pem` |
| `SB_OWNER_GUID` | No | Owner GUID of the platform keys, default `a0baa8a3-041d-48a8-bc87-c36d121b5e3d` |

The script generates the `sbenroll` PK / KEK / db enrollment descriptors from these inputs; `db` automatically contains the artifact signing certificate and the Microsoft UEFI CA. Private keys participate only in build-time signing and stay out of the repository and the image. One build produces `dist/secureboot/snponly-sb.efi`, `dist/secureboot/ipxe-sb.efi` (and the matching signed artifacts under `pxe-uefi/` and `direct-uefi/`) plus `manifest.json`; the manifest records the file, SHA-256 and size of both required artifacts, optionally `noshell_artifacts`, and `controller_source` (`dynamic` when `CONTROLLER_IP` is unset, `fixed` when set).

The unsigned `./build/build.sh` output is only for local debugging and research; Secure Boot enabled machines refuse to load it. `UPSTREAM_COMMIT=<sha>` pins the upstream baseline and `JOBS` sets parallelism.

## Pipeline

1. Pull upstream iPXE and check out the pinned baseline (currently `e6e51ccb`).
2. Apply `patches/*.patch` in file order; any patch that fails to apply fails the build.
3. Install `embed/auto.ipxe` as the built-in script of all `pxe-uefi` and `direct-uefi` artifacts: it initializes IPv6 and DHCPv4 concurrently with `ifconf --any` (bounded timeouts, cancelling the other family on the first success), chains `tftp://${next-server}/boot.ipxe` when `${next-server}` exists, and chains `${netX.dhcpv6/filename}` from DHCPv6 option 59 (the `/boot/ipxe` HTTPS URL) when it is absent (IPv6-only). The signed build then embeds the static boot scripts, the boot CA and the boot port, builds and signs both targets simultaneously.
4. Build the UEFI targets and copy them into `dist/`.
5. Produce `dist/SHA256SUMS` and, for the signed build, `manifest.json`.

For the patch baseline, per-patch responsibilities and the upgrade process see the firmware repository's `patches/README` and the [Firmware Implementation Reference](../reference/firmware-implementation.md#patch-set).

## Artifacts

The unsigned `build.sh` produces:

| Artifact | Form | Use |
| --- | --- | --- |
| `pxe-uefi/ipxe.efi` | PXE network boot | Loaded by the board's PXE chain; scripts come from DHCP/DHCPv6 |
| `pxe-uefi/snponly.efi` | PXE network boot | Default first hop (IPv4/IPv6) |
| `pxe-uefi/ipxe-debug.efi`, `snponly-debug.efi` | Same, debug | NIC initialization and boot tracing |
| `direct-uefi/ipxe.efi` | Direct UEFI boot, built-in script | USB/ESP, local disk or GRUB chain loading |
| `direct-uefi/ipxe-debug.efi` | Same, debug | Fault isolation |
| `direct-uefi/snponly.efi` | Direct UEFI boot | Local-media boot |

| Scenario | Choice |
| --- | --- |
| Board supports UEFI Network Boot | `pxe-uefi/snponly.efi`, the default first hop (IPv4 or IPv6) |
| Board has no PXE entry and needs USB/ESP boot | `direct-uefi/ipxe.efi` |
| NIC initialization fails | The corresponding `-debug` artifact |

`build.sh --no-console-shell` (or `NO_CONSOLE_SHELL=1`) builds seven extra `-noshell` artifacts and includes them in `SHA256SUMS`: the shell command and Ctrl-B entry are removed, and the boot scripts reboot on network or menu failure; artifact names append `-noshell` before the extension. Rebuild with `DEBUG=nvmetcp:3` for `nvmetcp` logging, or `DEBUG=nvmetcp,nvmetcp_auth:3` to include the authentication module.

One signed `build-sb.sh` run produces both `dist/secureboot/snponly-sb.efi` (matching `pxe-uefi/snponly.efi`, the default first hop) and `dist/secureboot/ipxe-sb.efi` (matching the all-driver first hop), with the same signed artifacts under `pxe-uefi/` and `direct-uefi/`; `KURRENT_SB_NO_CONSOLE_SHELL=1` also produces `snponly-sb-noshell.efi` and `ipxe-sb-noshell.efi`. The main repository's `tftp/secureboot/` and TFTP root use the two required top-level artifacts; see [Deliver Signed Firmware](./deploy-firmware.md).

## Verification

```bash
cd dist && sha256sum -c SHA256SUMS
sbverify --cert <artifact.crt> dist/secureboot/snponly-sb.efi
sbverify --cert <artifact.crt> dist/secureboot/ipxe-sb.efi
tools/verify-sb.sh <artifact.crt> dist/secureboot <boot-ca.crt>
```

The manifest's `artifacts.snponly` / `artifacts.ipxe` hashes and sizes are authoritative; when no-shell artifacts are built, `noshell_artifacts` entries are validated the same way. The manifest also records `controller_source`, `controller`, `controller_url_host`, `boot_https_port`, `signer` and `boot_ca_sha256`. The control plane's `/boot-assets` checks both required artifacts, optional no-shell artifacts, port, boot CA and controller fields; USB export uses the main repository's `tools/secureboot/export-usb.sh <usb-root> <artifact-signing.crt> <secureboot-dir> <boot-ca.crt>`, copying only public artifacts listed in the manifest.

IPv4 and IPv6 first-hop scripts, config rendering, the `/boot/ipxe` endpoint, and IPv6-only, dual-stack and Secure Boot dynamic IPv6 controller boots have been validated in local QEMU/OVMF; all eight distributions have completed full cold-boot acceptance against the real control plane (seven with Secure Boot + TPM and Arch Linux without Secure Boot), IPv6 boot on the dual-stack deployment has been validated to a login prompt with TPM `proven` on the seven Secure Boot + TPM distributions, and IPv6-only control-plane deployment without an IPv4 declaration and the eight-distribution IPv6-only matrix (seven with Secure Boot + TPM and Arch Linux without Secure Boot) have also been validated. Real hardware remains unverified.

## Next steps

- Deliver to the control plane: [Deliver Signed Firmware](./deploy-firmware.md)
- Write platform keys on the first boot: [Provision Target Trust Stores](./enroll-platform-keys.md)
- Trust anchors: [Boot Trust](../concepts/boot-chain/trust.md)
- Patch set and NIC matrix: [Firmware Implementation Reference](../reference/firmware-implementation.md)
