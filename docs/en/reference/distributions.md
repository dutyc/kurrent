# Distribution Matrix

The firmware repository keeps a master-image script template per distribution and generates self-contained single files at build time, all following the same six phases A–F. The tables below summarize the distributions verified through a full cold boot, the acceptance criteria and family differences. Master preparation is documented in [System Disk Customization](../tasks/system-disk.md).

## Verified Distributions

| Distribution | Installer media | Unattended | initramfs consumer | Kernel |
| --- | --- | --- | --- | --- |
| Debian 12 (bookworm) | netinst | preseed | initramfs-tools + `nvmeof-connect` | 6.12 (backports) |
| Debian 13 (13.6) | netinst | preseed | initramfs-tools + `nvmeof-connect` | 6.12 (stock) |
| Ubuntu 24.04 LTS | live-server | autoinstall | initramfs-tools + `nvmeof-connect` | 6.8 GA |
| Ubuntu 26.04 LTS | live-server | autoinstall | initramfs-tools + `nvmeof-connect` | 7.0 |
| Fedora 44 | Server DVD | kickstart | dracut `95nvmeof` + `nvmeof-connect` | 6.19 |
| AlmaLinux 10.2 | minimal ISO | kickstart | dracut `95nvmeof` + `nvmeof-connect` | 6.12 |
| openSUSE Leap 16.0 | online installer (Agama) | Agama profile | dracut `95nvmeof` + `nvmeof-connect` | 6.12 |
| Arch Linux (rolling, 2026.11.01 ISO) | arch ISO | archinstall | mkinitcpio hook `nvmeof` + `nvmeof-connect` | 7.3 |

Acceptance covers the full chain: PXE cold boot → firmware-phase authentication → GRUB → kernel → initramfs consuming NBFT/NBCT → rootfs → login prompt. Reaching GRUB or the kernel alone does not constitute acceptance. Exact media versions, kernel point releases and acceptance dates are recorded in the firmware repository's [distribution matrix](https://github.com/dutyc/kurrent-firmware/blob/main/docs/en/distributions.md).

All eight distributions have completed full cold-boot acceptance against the real control plane: seven with Secure Boot + TPM, and Arch Linux without Secure Boot. IPv6 boot on the dual-stack deployment has been validated to a login prompt with TPM `proven` on the seven Secure Boot + TPM distributions; IPv6-only control-plane deployment without an IPv4 declaration and the eight-distribution IPv6-only matrix (seven with Secure Boot + TPM and Arch Linux without Secure Boot) have been validated. Real hardware remains unverified.

Support falls into three tiers. Debian 13 and Ubuntu 26.04 use the distribution's own components. Debian 12, Ubuntu 24.04 and Arch Linux ship no TLS-capable NVMe userspace tooling, so the script builds `ktls-utils` from source inside the master (Debian 12 also builds `libnvme` and `nvme-cli`; the costs are listed in the firmware matrix). Fedora, AlmaLinux and openSUSE Leap replace dracut's `kernel-network-modules` with a fixed wired-NIC allowlist and add `--omit drm`; a dracut module-directory reshuffle requires re-verification of the override. Source-built components sit outside the package manager and receive no distribution upgrades or patches.

## Scripts and Package Sources

| Distribution | Script | Default repository | Install constraint |
| --- | --- | --- | --- |
| Debian 12 | `dist/golden/debian12/golden-image-setup-debian12.sh` | Aliyun (bookworm + backports) | ESP at least 256 MiB |
| Debian 13 | `dist/golden/debian13/golden-image-setup-debian13.sh` | Aliyun (trixie) | ESP at least 256 MiB |
| Ubuntu 24.04 | `dist/golden/ubuntu2404/golden-image-setup-ubuntu2404.sh` | Aliyun (noble) | ESP rebuild required |
| Ubuntu 26.04 | `dist/golden/ubuntu2604/golden-image-setup-ubuntu2604.sh` | Aliyun (runtime suite detection) | ESP 4K conversion required |
| Fedora 44 | `dist/golden/fedora44/golden-image-setup-fedora44.sh` | Aliyun (fedora + updates) | XFS; install on a 4K-logical-block disk |
| AlmaLinux 10.2 | `dist/golden/almalinux10/golden-image-setup-almalinux10.sh` | Huawei Cloud (BaseOS/AppStream/CRB/Extras) | XFS; install on a 4K-logical-block disk |
| openSUSE Leap 16.0 | `dist/golden/opensuse-leap16/golden-image-setup-leap16.sh` | TUNA OSS | XFS; target disk must be empty |
| Arch Linux | `dist/golden/archlinux/golden-image-setup-archlinux.sh` | TUNA (archlinux) | ext4; mkinitcpio (`autodetect` removed) |

The generated scripts embed the `initramfs-nvmeof` components and the GRUB 2.14 artifact, so a single file can be copied into the master and executed. Templates live under `golden/<directory>/`; generation writes to `dist/golden/`, and the CI `golden` job uploads that directory with `SHA256SUMS` as the `golden-image-setup` build artifact. After changing components or the GRUB artifact, run `golden/shared/build-grub-efi.sh` and `golden/shared/embed-components.py` in the firmware repository, then verify with `test/shared/verify-embed.py`.

## Native NBFT and NBCT

Native NBFT consumption is not native authentication. The RHEL `nm-initrd-generator`/`95nvmf` path and the SUSE dracut `95nvmf` module can build network and discovery connections from NBFT, but the NBFT standard table carries neither DH-HMAC-CHAP keys nor TLS PSKs; their code path is a credential-less `nvme connect-all --nbft`.

This project consumes the custom NBCT table through the dracut `95nvmeof` module. The table carries the transport address, subsystem NQN, Host NQN, DH-HMAC-CHAP key and TLS handoff parameters, and the consumer issues `nvme connect --dhchap-secret` per entry. Records with `tls_trsvcid` inject the PSK into the kernel `.nvme` keyring and reconnect with `--tls`. Dracut variants build with `--omit nvmf` so the native module cannot establish an unauthenticated connection first.

## Family Differences

### Debian and Ubuntu

- initramfs integration uses the initramfs-tools `hooks/nvmeof` and `scripts/local-top/nvmeof`.
- Debian 12's 6.1 kernel lacks NVMe authentication support and requires the 6.12 backports kernel; Debian 13 and Ubuntu use their stock kernels.
- The Ubuntu 24.04 cloud image ships a 106 MiB ESP and requires a 4K FAT32 rebuild; Ubuntu 26.04 meets the size requirement and needs only the 4K conversion.
- GRUB arguments include `net.ifnames=0 ip=dhcp nvmeof_auto`; Debian 12's stock GRUB 2.06 hangs on the SAN path, so generation embeds GRUB 2.14.

### Fedora

- The dracut `95nvmeof` module mounts at both `initqueue/settled` and `pre-mount`, deduplicated by `/run/nvmeof-done`.
- It depends on `dracut-network` and `systemd-networkd`; the initrd configures the network through `09-nvmeof.network` (DHCP + KeepConfiguration).
- XFS fixes its sector size at `mkfs` time, so the installer must use a 4K-logical-block disk; otherwise the master cannot mount on nvmet's 4096-byte export.
- LVM roots require an explicit `lvm vgchange -ay` and `rd.lvm.lv=<vg>/<lv>` on the kernel command line.

### RHEL and SUSE

| Difference | AlmaLinux 10.2 | openSUSE Leap 16.0 |
| --- | --- | --- |
| Installer | Anaconda + kickstart | Agama + JSON profile |
| Package manager | dnf | zypper |
| initrd networking | `35network-manager` + `nm-initrd-generator` | Same |
| Native NBFT module | `95nvmf` + `nm-initrd-generator` | dracut `95nvmf` |
| Project approach | `--omit nvmf`, install `95nvmeof` | Same |
| TLS packages | `keyutils` + `ktls-utils` | Same |
| crypto-policies | `gnutls.config` must be in the initrd | Same |
| initrd path | `/boot/initramfs-<KVER>.img` | `/boot/initrd-<KVER>`, renamed on copy |
| Layout constraint | XFS, 4K-logical-block disk | XFS, 4K-logical-block empty disk |

On RHEL, `crypto-policies` is a hard initrd dependency: GnuTLS `@SYSTEM` priorities come from `/etc/crypto-policies/back-ends/gnutls.config`. Without it, `tlshd` exits immediately with `gnutls: The request is invalid. (-50)`, `nvme connect --tls` fails and the system enters emergency mode.

RHEL 9.x has not been tested. Its 5.14 kernel predates the upstream NVMe/TCP TLS feature (6.7+); whether the vendor backported it must be checked against `CONFIG_NVME_TCP_TLS` and the `ktls-utils` version before use.

## Adding a Distribution

1. Derive the script from the closest existing variant and check the installer kernel and initrd names, unattended data, package manager source format and initrd toolchain.
2. Use a 4K-logical-block virtual disk; XFS and Agama scenarios impose additional disk constraints.
3. After the unattended installation, run A–F inside the master. `--skip-disk` skips only the GPT conversion and ESP rebuild; ESP contents are still refreshed.
4. Complete PXE cold-boot acceptance on an isolated network: two controller records on the target, the packet-capture criteria and a login prompt.
5. After component changes, regenerate and verify in the firmware repository (`build-grub-efi.sh`, `embed-components.py`, `verify-embed.py`), and run `test/test-nvmeof-connect.sh` under both dash and bash.

## What's next

- [System Disk Customization](../tasks/system-disk.md)
- [Build Signed Firmware](../tasks/build-firmware.md)
- [Firmware Contract](./firmware-contract.md)
- Firmware distribution matrix: <https://github.com/dutyc/kurrent-firmware/blob/main/docs/en/distributions.md>
