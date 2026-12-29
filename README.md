# Hexchora

![Cloud Native](https://img.shields.io/badge/Cloud%20Native-True%20Cloud%20Native-18181b) [![NVMe-oF](https://img.shields.io/badge/Data%20Plane-NVMe--oF%20First-00D4FF)](https://hexchora.github.io/docs/setup/deployment.html) [![Stars](https://img.shields.io/github/stars/hexchora/hexchora)](https://github.com/hexchora/hexchora/stargazers) [![License](https://img.shields.io/github/license/hexchora/hexchora)](LICENSE) [![Docs](https://img.shields.io/badge/Docs-GitHub%20Pages-2563eb)](https://hexchora.github.io/docs/)

[中文版](./README.zh-CN.md) | [English](./README.md)

**Make bare metal flow.**

*The six lines flow, above and below without constancy.* — the I Ching

K8s made applications cloud-native; Hexchora makes compute cloud-native.

Hexchora is a cloud-native, stateless bare-metal delivery paradigm. It carries "stateless" down to the physical compute layer: a compute node (Device) holds no persistent state, and identity (Worker), system and data are granted by the network and the control plane. Its unit of scheduling is not the application but the system itself — a system belongs to an identity, not to a machine. A device starts as soon as it is connected to the network, and compute flows between bare-metal nodes like current. See the [manifesto](./about/en/Manifesto.md).

## NVMe-oF: The Primary Data Plane

Storage is NVMe-oF-first: an in-kernel NVMe/TCP target exports system disks, with TLS 1.3 on a single port `4421` shared by the firmware and kernel boot stages. DHHC-1 credentials follow the Worker and are issued at disk creation on nvmet backends; the root path uses the full NQN from the disk record. iSCSI (stgt/lio) remains as a compatibility backend.

## Security

Device identity is an Attestation Key inside the TPM: the device reports its public key during a registration window, and on every boot answers a single-use nonce with a PCR 0/2/4/7 quote before the control plane releases credentials. Secure Boot verifies the signed first hop against the UEFI database, and boot HTTPS trusts only the boot CA embedded at build time. The management plane uses mutual TLS; the NVMe/TCP data plane uses TLS 1.3 with per-Worker DHHC-1 credentials. See the [security model](https://hexchora.github.io/docs/en/concepts/architecture/security.html).

## Getting Started

Deploy a control plane and join storage nodes in minutes — see [Deployment](https://hexchora.github.io/docs/en/setup/deployment.html) on the documentation site. The `hexchora` CLI builds from source; see the [CLI reference](https://hexchora.github.io/docs/en/reference/cli.html) for build and installation instructions.

## Documentation

The [documentation site](https://hexchora.github.io/docs/en/) covers deployment, system disk customization, operations, troubleshooting, and reference material: [CLI reference](https://hexchora.github.io/docs/en/reference/cli.html), [API reference](https://hexchora.github.io/docs/en/reference/api/), [architecture overview](https://hexchora.github.io/docs/en/concepts/architecture/).

## Delivery Flow

A device joins the pool on first boot; after binding a Worker, creating a system disk and setting the default disk in the Web UI, it boots. One Worker can carry multiple system disks and switch between them in the menu. [System Disk Customization](https://hexchora.github.io/docs/en/tasks/system-disk.html) and [Deployment](https://hexchora.github.io/docs/en/setup/deployment.html) cover image preparation and the first boot. Cold boot is verified on Debian 12/13, Ubuntu 24.04/26.04, Fedora 44, AlmaLinux 10.2, openSUSE Leap 16.0 and Arch Linux; see the [distribution matrix](https://hexchora.github.io/docs/en/reference/distributions.html) for details, and the verification set does not limit which distributions can boot.

## Firmware Repo

The boot-chain firmware is built by the companion repository **[Hexchora Firmware](https://github.com/hexchora/hexchora-firmware)**: Hexchora makes compute stateless, the firmware repository makes boot firmware stateless. Build and deployment steps are documented in [Build Signed Firmware](https://hexchora.github.io/docs/en/tasks/build-firmware.html) and [Deliver Signed Firmware](https://hexchora.github.io/docs/en/tasks/deploy-firmware.html).

## Roadmap

The direction is a cross-platform, cross-architecture cloud-native meta-protocol: one stateless semantics across bare metal and hypervisors. The vision lives in the **[Manifesto](./about/en/Manifesto.md)**; concrete directions are in the **[ROADMAP](./about/en/ROADMAP.md)** (中文: [about/zh/ROADMAP.md](./about/zh/ROADMAP.md)).

## Community & Contributing

Issues, Discussions and pull requests are welcome. AI may write the syntax, but architecture must be understood by a human; read [AI_POLICY.md](./about/en/AI_POLICY.md) before submitting.

## License

[Apache License 2.0](./LICENSE)

## Star History

<a href="https://www.star-history.com/?repos=hexchora%2Fhexchora&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=hexchora/hexchora&type=date&theme=dark&legend=top-left&sealed_token=zkQGmbPm0yH3EjnLTKc1DTe9hOaLnAeUdZlSlo92lycj2vyTy9VkyIW-uvH3P09ByCS5CiBI8QnhVbVNFyM211tGwSJ1yp7qE6ZsukdPCxJWkopIpVQepMXjrDwOAVENpL87Tr8qmmIYxQy6DawB8PaqrlfuVmGZPdnh9fPfJ8GtvnCIwkENEeVPSVp7" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=hexchora/hexchora&type=date&legend=top-left&sealed_token=zkQGmbPm0yH3EjnLTKc1DTe9hOaLnAeUdZlSlo92lycj2vyTy9VkyIW-uvH3P09ByCS5CiBI8QnhVbVNFyM211tGwSJ1yp7qE6ZsukdPCxJWkopIpVQepMXjrDwOAVENpL87Tr8qmmIYxQy6DawB8PaqrlfuVmGZPdnh9fPfJ8GtvnCIwkENEeVPSVp7" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=hexchora/hexchora&type=date&legend=top-left&sealed_token=zkQGmbPm0yH3EjnLTKc1DTe9hOaLnAeUdZlSlo92lycj2vyTy9VkyIW-uvH3P09ByCS5CiBI8QnhVbVNFyM211tGwSJ1yp7qE6ZsukdPCxJWkopIpVQepMXjrDwOAVENpL87Tr8qmmIYxQy6DawB8PaqrlfuVmGZPdnh9fPfJ8GtvnCIwkENEeVPSVp7" />
 </picture>
</a>
