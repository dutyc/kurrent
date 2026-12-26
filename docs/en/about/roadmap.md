# Roadmap

The roadmap is organized by technical direction, not by version or date commitments. Each direction lists what exists and what remains; completion is judged by end-to-end verification, not by whether code has merged.

## Direction 1: NVMe-oF protocol stack and authentication

**Goal**: NVMe/TCP as the only primary data plane, with authentication, encryption, and credential lifecycle covering both the firmware and kernel segments.

Available today:

- Firmware-side `nvmetcp` driver, DH-HMAC-CHAP authentication, and NBCT credential relay;
- A single data-plane port 4421 with NVMe/TCP TLS 1.3 and PSK derived from the authentication key;
- Control-plane issuance, push, reconciliation, rotation, and revocation;
- Cold-boot verification from power-on to a login prompt.

Remaining:

- iPXE-side NBFT generation, replacing the injected simulation used in current verification chains;
- A broader distribution matrix;
- More NICs with native drivers and an expanded firmware support matrix.

## Direction 2: IPv6 and state storage

**Goal**: IPv6 dual-stack across the boot chain, with ledgers and audit evolving smoothly from single-host files.

Available today:

- IPv4/IPv6 dual-stack first hop: IPv4 uses DHCPv4 `next-server` and TFTP; IPv6 uses RA/DHCPv6, TFTPv6 (UDP 69) and DHCPv6 option 59;
- `/boot/ipxe` and boot scripts that reuse preset variables, with device identity from `${netX/mac}` rather than the DHCPv4-only `${mac}`;
- All eight distributions have completed full cold-boot acceptance against the real control plane (seven with Secure Boot + TPM and Arch Linux without Secure Boot);
- IPv6 management-plane access, optional DHCPv6/RA address assignment, and an NVMe-oF data plane that selects IPv4 or IPv6 per storage node `storagerIp`;
- Single-host YAML/JSONL state with no external deployment dependency.

Remaining:

- The Arch Linux IPv6 matrix, IPv6-only control-plane deployment without an IPv4 declaration, and real-hardware validation (IPv6 boot on the dual-stack deployment has been validated to a login prompt with TPM `proven` on the seven Secure Boot + TPM distributions);
- A migration path for existing environments;
- State and audit ingestion into a database while preserving the zero-ops single-host starting point.

## Direction 3: High availability and storage management

**Goal**: Redundant control plane and boot services; storage nodes that can be pooled, migrated, and healed.

Available today:

- A single control plane with file state;
- Storage-node health probing, drain, and credential reconciliation;
- Device-to-Worker rebinding (cold migration, fenced manually);

Remaining:

- Multi-node redundancy and failover for the control plane and boot services;
- Storage-node redundancy and failover;
- Further convergence of disk lifecycle, storage pools, and configuration consistency.

## Direction 4: ARM

**Goal**: ARM64 devices get stateless boot and protocol capabilities on par with x86.

Available today:

- x86_64 UEFI boot chain and firmware artifacts.

Remaining:

- ARM64 network boot chain and distribution adaptation;
- ARM nodes aligned with NVMe-oF, IPv6, and authentication capabilities.

## Current boundaries

- **Boot architecture** — x86_64 UEFI.
- **Network** — Dual-stack IPv4/IPv6 for the PXE first hop and boot scripts (IPv4 DHCPv4/TFTP; IPv6 RA/DHCPv6/TFTPv6 and DHCPv6 option 59); IPv4/IPv6 for the management plane and NVMe-oF data plane.
- **IPv6 first-hop validation** — IPv4 and IPv6 first-hop scripts, config rendering, the control-plane endpoint, and IPv6-only, dual-stack and Secure Boot dynamic IPv6 controller boots have been validated in local QEMU/OVMF; all eight distributions have completed full cold-boot acceptance against the real control plane (seven with Secure Boot + TPM and Arch Linux without Secure Boot), and IPv6 boot on the dual-stack deployment has been validated to a login prompt with TPM `proven` on the seven Secure Boot + TPM distributions. IPv6-only control-plane deployment without an IPv4 declaration, the Arch Linux IPv6 matrix and real hardware remain unverified.
- **Data plane** — NVMe/TCP primary; the iSCSI compatibility backend is outside the main boot path.
- **Control plane** — Single host, file state.
- **High availability** — Not provided.
- **Post-boot orchestration** — Out of scope; can be provided by a layer above.
- **Firmware signing** — Deployment artifacts must be site-signed and enrolled in the target trust store; per-model validation on real hardware is not complete.
- **Verified distributions** — See the [Distribution Matrix](../reference/distributions.md).

## How progress is judged

A direction is complete only when:

- a real machine completes a cold boot to a usable system;
- failure paths have explicit refusal semantics and do not rely on manual intervention;
- configuration, credentials, and state do not acquire a second source of truth;
- regression tests cover the new boundary and fail under mutation.

Progress is not measured by commit count, lines of code, or checked roadmap boxes.

## What's next

- [Project Overview](../concepts/overview.md)
- [Architecture Overview](../concepts/architecture/index.md)
- [Security Model](../concepts/architecture/security.md)
- [Contributing](./contributing.md)
