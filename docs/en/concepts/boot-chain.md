# Boot Chain

The boot chain determines three aspects at power-on: the identity, the target, and the disk to boot. Kurrent writes none of them into the machine or the disk; the control plane projects them on every boot from the current binding.

The boot chain obtains the connection information for the Worker's system disk under the current binding; the main path is NVMe/TCP with TLS 1.3, and firmware build and provisioning are covered under [Build Signed Firmware](../tasks/build-firmware.md) and [Provision Target Trust Stores](../tasks/enroll-platform-keys.md).

## Three Stages of a Boot

| Stage | Question | Trust anchor | Failure |
| --- | --- | --- | --- |
| First hop | Is the code trusted? | Site certificate in UEFI `db` | Firmware refuses |
| Identity | Is it that device? | TPM AK + PCR baseline | Not admitted, no credentials |
| Data plane | Which target? | DHHC-1 + TLS 1.3 | Connection refused |

![Boot chain: first hop, device identity and data plane](/diagrams/en/boot-chain.svg)

The three stages run in order; if any stage fails, boot stops instead of switching to another path.

## Firmware Boot Flow

From power-on to handing control to the disk bootloader, firmware executes the following steps:

1. **First hop**: UEFI verifies and loads the signed `snponly.efi` or `ipxe.efi`. The image embeds the boot scripts, boot CA and boot HTTPS port, and resolves the controller at runtime from DHCPv4 `next-server` or DHCPv6 option 59.
2. **Boot script and variables**: the signed image embeds the scripts and menu and fetches boot variables and the one-time nonce over the boot HTTPS port (default 4443) anchored by the boot CA; unsigned debugging firmware initializes the address family with `ifconf --any`, obtains `boot.ipxe` or `/boot/ipxe` from DHCPv6 option 59, then fetches the menu and boot variables over nginx HTTPS (TOFU).
3. **Identity attestation**: the TPM AK produces a quote over PCR 0/2/4/7; after `/boot-vars` verifies attestation and binding, it returns `disk-nqn`, `storager-uri-host`, `nvmeof-secret`, `nvmeof-tls-psk` and related boot variables.
4. **NVMe/TCP connection**: `sanboot nvme://...` starts the `nvmetcp` driver: it opens a TCP connection, completes the TLS 1.3 PSK handshake when TLS is enabled, then runs ICReq/ICResp, the admin-queue Connect, DH-HMAC-CHAP (Negotiate → Challenge → Reply → Success1), Property Set (`CC.EN=1`), Identify Controller/Namespace, and establishes the I/O queue (qid 1) for block I/O.
5. **Hand-over**: the target disk is exposed as an EFI Block I/O device to the on-disk GRUB and kernel; firmware installs the NBCT table recording the session target, port, NQNs, host NQN, DHHC-1 key and TLS parameters, and after kernel start the initramfs `nvmeof-connect` reads NBFT/NBCT and reconnects to rootfs with `--tls`.

For firmware protocol phases, URI parameters and debug logs see [Firmware Implementation Reference · Firmware Boot Flow](../reference/firmware-implementation.md#firmware-boot-flow).

## First Hop

The device obtains its address and boot-server information first, then downloads the first stage `snponly.efi` over TFTP. IPv4 uses DHCP for the address and `next-server`; IPv6 uses RA/DHCPv6 for the address; DHCPv6 option 59 points UEFI PXE at `tftp://[<controller-ip>]/snponly.efi`, and TFTPv6 (UDP 69) serves first-stage firmware. The image must be signed with the site certificate in the target's `db` (written on the first network boot by the deployment enrollment window, see [Provision Target Trust Stores](../tasks/enroll-platform-keys.md); machines locked to vendor keys use the vendor flow), otherwise firmware refuses to run it; the signed image embeds the static scripts, the boot CA and the boot HTTPS port, and leaves the controller address out of the image by default. At runtime firmware resolves the controller in order from an explicit `CONTROLLER_IP` override, DHCPv4 `next-server`, or the host in the DHCPv6 option 59 HTTPS URL. The option 59 port and path are ignored, and signed firmware always uses the embedded boot CA and boot HTTPS port (default 4443) without requesting the `/boot/ipxe` URL from option 59. On IPv6 the dnsmasq DHCPv6 option 59 serves `tftp://[<controller-ip>]/snponly.efi` (`ipxe.efi` for `boot_firmware=full` devices) to UEFI PXE and `https://[<controller-ip>]:<port>/boot/ipxe` to the iPXE user class; default unsigned firmware initializes IPv6 and DHCPv4 concurrently with `ifconf --any` (bounded timeouts, cancelling the other family on the first success) and, when `${next-server}` is absent, chains `${netX.dhcpv6/filename}` from DHCPv6 option 59; the control plane returns a script that presets `controller_ip`, `https-port` and `https-url` before chaining `boot.ipxe.cfg`. Later variables and device endpoints are accessed only over 4443 HTTPS anchored by that CA; deployment signed images use the embedded menu and scripts, while unsigned debugging scripts use nginx HTTPS (`KURRENT_HTTPS_PORT`, default 443) with a TOFU-pinned leaf certificate.

Signature verification and embedded content are covered in [First Hop](./boot-chain/first-hop.md).

## Device Identity

On first boot, firmware creates an attestation key (AK) inside the local TPM; the private key is non-exportable. The device reports its fingerprint and AK, and the control plane admits it by MAC, but **registration grants no privilege**. The boot script reads the NIC MAC from `${netX/mac}` rather than the DHCPv4-only `${mac}`; on IPv6-only boots the hostname may be empty, and `/boot-vars` resolves the device through the MAC ledger, using the hostname only as a fallback for legacy records. There is no DUID model and no DHCPv6 static hostname or address binding. On every boot the device produces a quote over PCR 0/2/4/7, the control plane compares it with the platform baseline, and only a device that passes attestation can receive credentials.

AK creation, enrollment and attestation are covered in [Device Identity](./boot-chain/device-identity.md).

## Data Plane

`/boot-vars` checks resolution, binding, attestation and credential conditions in order, then projects the model into `disk-nqn`, `storager-ip`, `data-plane-adrfam`, `storager-uri-host`, the Host NQN, the DHHC-1 key and the derived TLS PSK. Firmware completes authentication and the TLS 1.3 handshake on the same port `4421`, with no plaintext fallback.

Admission conditions and boot variables are covered in [Data Plane](./boot-chain/data-plane.md).

## Hand-over to the Kernel

At `sanboot`, firmware installs an NBCT credentials table recording this session's target, NQNs and DHHC-1 key; the initramfs `nvmeof-connect` consumes NBCT and NBFT, reconnects on the same port with `--tls`, and mounts the root filesystem. No machine identity is written into the disk.

How credentials reach the kernel is covered in [Hand-over to the Kernel](./boot-chain/handover.md).

## Failures and Observability

No stage falls back to another path: when first-hop verification fails, firmware does not run the image; when identity or admission fails, `/boot-vars` returns an empty script; when credentials or the port are not ready, the payload is withheld; a device that keeps rebooting is usually unbound or has no default disk. Reason codes are written to the audit log and the device's attestation state; the operational entry points are in [Operations](../tasks/operations.md).

## Trust Boundary

The first hop (DHCP or DHCPv6/RA → TFTP/TFTPv6 `snponly.efi`) is verified by UEFI Secure Boot: the target's `db` trusts only the site signing certificate (installed by the deployment enrollment window), so an unsigned or tampered first stage never runs and the embedded static scripts cannot be replaced either. The 4443 HTTPS that follows is anchored by the embedded boot CA, and device identity is protected by the TPM AK and PCR baseline.

Attackers on the same Layer 2 are therefore limited to denial of service (forged DHCP/ARP, link disruption) and cannot replace the first stage, swap scripts or impersonate the boot server. A compromised host, a compromised running device or physical access is outside this boundary. See the [Security Model](../concepts/architecture/security.md) for the full threat model.

## Protocol Boundaries

- Only x86_64 UEFI and NVMe/TCP are supported; there is no Legacy/CSM form and no RDMA or FC.
- The boot path is single controller, single namespace; Identify parses 512 B and 4 KB blocks.
- DH-HMAC-CHAP is one-way authentication; mutual authentication is out of firmware scope.
- Boot HTTPS uses iPXE's native TLS, capped at TLS 1.2; the data plane uses TLS 1.3 PSK, independently of it.
- The first hop is dual-stack: IPv4 uses DHCPv4 `next-server` and TFTP; IPv6 uses RA/DHCPv6, TFTPv6 (UDP 69) and DHCPv6 option 59. There is no DHCPv6 static hostname or address binding and no DUID model.
- IPv4 and IPv6 first-hop scripts, config rendering, the `/boot/ipxe` endpoint, and IPv6-only, dual-stack and Secure Boot dynamic IPv6 controller boots have been validated in local QEMU/OVMF; all eight distributions have completed full cold-boot acceptance against the real control plane (seven with Secure Boot + TPM and Arch Linux without Secure Boot), IPv6 boot on the dual-stack deployment has been validated to a login prompt with TPM `proven` on the seven Secure Boot + TPM distributions, and IPv6-only control-plane deployment without an IPv4 declaration and the eight-distribution IPv6-only matrix (seven with Secure Boot + TPM and Arch Linux without Secure Boot) have also been validated. Real hardware remains unverified.
- Unsigned artifacts are only for local debugging; Secure Boot enabled machines refuse to load them and they do not satisfy the pool admission conditions.

## Firmware Split

| Capability | Provided by |
| --- | --- |
| DHCP/DHCPv6/RA/TFTP (including TFTPv6) client, HTTPS, boot CA pinning, NVRAM | Firmware |
| TPM AK creation and PCR quote | Firmware |
| NVMe/TCP driver, DH-HMAC-CHAP, NBCT | Firmware |
| Boot scripts, deployment enrollment window, `/boot-vars` admission | Platform control plane |
| System disks, credentials, menu generation | Platform control plane |

## What's next

- First-hop verification and embedded content: [First Hop](./boot-chain/first-hop.md)
- The three trust anchors and their rotation: [Boot Trust](./boot-chain/trust.md)
- Device AK, registration and attestation: [Device Identity](./boot-chain/device-identity.md)
- Admission, variables and connection: [Data Plane](./boot-chain/data-plane.md)
- Credentials and discovery passed to the kernel: [Hand-over to the Kernel](./boot-chain/handover.md)
- Device AK, quote format and trust anchors: [Firmware Contract](../reference/firmware-contract.md)
- Disks, credentials and the data plane: [Storage and Data Plane](./storage.md)
