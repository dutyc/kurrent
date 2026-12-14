# First Hop

The first hop spans power-on to an executable bootloader. It determines where every later script comes from, so it must be trusted before anything else; this step is performed by the target firmware itself and relies on nothing the network claims.

## Address and Download

The device gets an address and `next-server` over DHCP, then downloads the first-stage firmware over TFTP. The control plane selects it per device through DHCP `boot_firmware`: `snponly.efi` (UEFI SNP, default) or `ipxe.efi` (all drivers, for NICs without a UEFI SNP). The TFTP root exposes only these two first-stage images and the `boot.ipxe` pointer.

Restart the dnsmasq container after replacing a first-stage image: the file-level mounts pin the inode, so a hot replacement has no effect.

## Verification

UEFI verifies `snponly.efi` against the site certificate in the target's `db`. If the image is unsigned, the signature does not match, or the image is tampered with, firmware refuses to run it and network boot never begins.

The site certificate is provisioned once: on the first network boot the deployment enrollment window writes PK / KEK / db into firmware, and this is not repeated per boot or dependent on the control plane being online. See [Provision Target Trust Stores](../../tasks/enroll-platform-keys.md) for the flow, and [Build Signed Firmware](../../tasks/build-firmware.md) for the first-hop binary.

## Embedded Scripts and boot CA

The signed image embeds the static scripts, the boot CA and the boot HTTPS port, and leaves the controller address out of the image by default, so scripts after the first hop cannot be replaced on their own. Menus, variables and device endpoints are fetched over 4443 HTTPS, trusting only that boot CA and never first-contact trust.

## Failures

- verification fails: firmware refuses to run the image and the device stays at the UEFI boot menu;
- the 4443 handshake fails: the boot CA used at build time differs from `state/pki/ca/boot/ca.crt`, or the leaf SAN or port differs from the build;
- TFTP or DHCP is unreachable: network boot cannot begin; this only causes denial of service and changes no trust decision.

## What's next

- Back to the [Boot Chain](../boot-chain.md)
- How the device proves itself next: [Device Identity](./device-identity.md)
- Trust anchors and provisioning: [Boot Trust](./trust.md), [Provision Target Trust Stores](../../tasks/enroll-platform-keys.md)
- Threat model: [Security Model](../../concepts/architecture/security.md)
