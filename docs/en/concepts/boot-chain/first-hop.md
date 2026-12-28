# First Hop

The first hop spans power-on to an executable bootloader. It determines where every later script comes from, so it must be trusted before anything else; this step is performed by the target firmware itself and relies on nothing the network claims.

## Address and Download

Devices complete the first hop over IPv4 or IPv6. IPv4 uses DHCP for the address and `next-server`; IPv6 uses RA/DHCPv6 for the address, and DHCPv6 option 59 points UEFI PXE at `tftp://[<controller-ip>]/snponly.efi` by default and `boot_firmware=full` devices at `tftp://[<controller-ip>]/ipxe.efi`. First-stage firmware is downloaded over TFTP on both paths, using TFTPv6 (UDP 69) on IPv6. On IPv4 the control plane selects the image per device through DHCP `boot_firmware`: `snponly.efi` (UEFI SNP, default) or `ipxe.efi` (all drivers, for NICs without a UEFI SNP). The TFTP root exposes only these two first-stage images and the `boot.ipxe` pointer.

On IPv4, iPXE fetches `boot.ipxe` over TFTP; `boot.ipxe` defaults `https-port` to 443 only when unset and chains `https://${next-server}:${https-port}/tftp/boot.ipxe.cfg` when `next-server` exists. On IPv6, the dnsmasq DHCPv6 option 59 for the iPXE user class serves `https://[<controller-ip>]:<port>/boot/ipxe`; default unsigned firmware initializes IPv6 and DHCPv4 concurrently with `ifconf --any` (bounded timeouts, cancelling the other family on the first success) and, when `${next-server}` is absent, chains `${netX.dhcpv6/filename}` from DHCPv6 option 59, and the script presets `controller_ip` (bare IPv6), `https-port` and `https-url` before chaining `${https-url}tftp/boot.ipxe.cfg`. On IPv4, `boot.ipxe.cfg` derives unset variables from `next-server` and the default port; on IPv6 it reuses the preset values. Both paths share the same device identity chain and `/boot-vars` flow.

Device identity uses the NIC setting `${netX/mac}` (snapshotted as `q-mac` / `q-net-mac`), not the DHCPv4-only `${mac}`. On IPv6-only boots the hostname may be empty; `/boot-vars` resolves the device through the MAC ledger and uses the hostname only as a fallback for legacy records. There is no DUID model and no DHCPv6 static hostname or address binding.

Restart the dnsmasq container after replacing a first-stage image: the file-level mounts pin the inode, so a hot replacement has no effect.

## Verification

UEFI verifies `snponly.efi` against the site certificate in the target's `db`. If the image is unsigned, the signature does not match, or the image is tampered with, firmware refuses to run it and network boot never begins.

The site certificate is provisioned once: on the first network boot the deployment enrollment window writes PK / KEK / db into firmware, and this is not repeated per boot or dependent on the control plane being online. See [Provision Target Trust Stores](../../tasks/enroll-platform-keys.md) for the flow, and [Build Signed Firmware](../../tasks/build-firmware.md) for the first-hop binary.

## Embedded Scripts and boot CA

The signed image embeds the static scripts, the boot CA and the boot HTTPS port, so scripts after the first hop cannot be replaced on their own. The controller address is absent from the image by default: at runtime firmware resolves it in order from an explicit `CONTROLLER_IP` override, DHCPv4 `next-server`, or the host in the DHCPv6 option 59 HTTPS URL. The option 59 port and path are ignored, and connections always use the embedded boot CA and boot port (default 4443). An IPv6 literal is bracketed in HTTPS URLs and must be covered by the certificate SAN. Default unsigned firmware obtains scripts through `/boot/ipxe` from DHCPv6 option 59.

Signed firmware uses the embedded menu and scripts and accesses variables and device endpoints over the embedded boot HTTPS port (default 4443), trusting only that boot CA and never first-contact trust. Unsigned debugging scripts use nginx HTTPS (`KURRENT_HTTPS_PORT`, default 443) with a TOFU-pinned leaf certificate.

## Verification Scope

IPv4 and IPv6 first-hop scripts, config rendering, the `/boot/ipxe` endpoint, and IPv6-only, dual-stack and Secure Boot dynamic IPv6 controller boots have been validated in local QEMU/OVMF; all eight distributions have completed full cold-boot acceptance against the real control plane (seven with Secure Boot + TPM and Arch Linux without Secure Boot), IPv6 boot on the dual-stack deployment has been validated to a login prompt with TPM `proven` on the seven Secure Boot + TPM distributions, and IPv6-only control-plane deployment without an IPv4 declaration and the eight-distribution IPv6-only matrix (seven with Secure Boot + TPM and Arch Linux without Secure Boot) have also been validated. Real hardware remains unverified.

## Failures

- verification fails: firmware refuses to run the image and the device stays at the UEFI boot menu;
- the boot HTTPS handshake fails: the boot CA used for signed firmware differs from `state/pki/ca/boot/ca.crt`, or the leaf SAN does not cover the IPv4/IPv6 address devices use, or the port differs from the build; unsigned debugging scripts fail when the TOFU fingerprint does not match;
- DHCP/DHCPv6/RA, TFTP/TFTPv6 (UDP 69), or DHCPv6 option 59 is unreachable: network boot cannot begin; this only causes denial of service and changes no trust decision.

## What's next

- Back to the [Boot Chain](../boot-chain.md)
- How the device proves itself next: [Device Identity](./device-identity.md)
- Trust anchors and provisioning: [Boot Trust](./trust.md), [Provision Target Trust Stores](../../tasks/enroll-platform-keys.md)
- Threat model: [Security Model](../../concepts/architecture/security.md)
