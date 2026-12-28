# Deployment

> From blank hosts to a device cold-booting to a login prompt. The deployment units are a **controller server + storage nodes**, separate or co-located; one Agent per storage server.

**Done when** the cold boot reaches a login prompt.

References: [Configuration](../reference/configuration.md) (declarations), [CLI](../reference/cli.md) (commands), [Architecture](../concepts/architecture/index.md) (ports), [Security Model](../concepts/architecture/security.md) (trust boundaries).

## Preparation

- Hosts and devices meet the [deployment prerequisites](../setup/host-prerequisites.md): x86_64 UEFI, TPM 2.0, Secure Boot, SNP NIC;
- the PXE segment is dedicated and the controller is its only DHCP/DHCPv6, TFTP/TFTPv6 and 4443 provider;
- the repository, `kurrent` CLI and WebUI build dependencies are ready (installation in the [CLI Reference](../reference/cli.md#install-and-credentials));
- both repositories use `main`; devices without a TPM use `legacy/no-tpm` on both sides (see [Repositories and Branches](../reference/branches.md)).

Run the commands below from the main repository root; to fetch it:

```bash
git clone https://github.com/dutyc/kurrent && cd kurrent
```

A co-located deployment shares one system state root, `/var/lib/kurrent` (root 0700), with the deployment record at `<state>/deployment.yaml`; backup is in [Operations](../tasks/operations.md#backup-and-restore).

### Network

| Path | Content | Ports |
| --- | --- | --- |
| Management | Browsers, storage nodes | 443 |
| Boot | DHCP, DHCPv6, TFTP, boot HTTPS (`spec.networking.interface` binds this side) | 67, 69, 547, 4443 |
| Data | Devices to storage nodes | 4421 |

Example: PXE `192.168.80.0/24`, controller `192.168.80.1`, pool `.50–.100`, gateway `.2`, DNS `223.5.5.5`; management `192.168.1.10`, storage `192.168.1.20`.

The full port table is in [Architecture](../concepts/architecture/index.md#ports).

### Host dependencies

Both hosts: Docker, Compose v2, `git`, `curl`, `jq` and `openssl`, plus Go to build the CLI (1.27+, or allow the `toolchain` download); the controller additionally needs Node.js 22.23.4+, 24.22.1+ or 26.12.1+ and npm.

```bash
sudo apt install -y git curl jq openssl
docker --version && docker compose version && go version && node --version && npm --version
```

Docker/Compose and Node.js are not covered by the apt command above; install them beforehand through the distribution's method.

Storage nodes prepare the data-plane host and mount a data disk (`mkfs` targets an empty disk only):

```bash
sudo bash storager/nvmeof/host-prepare.sh
kurrent host check --role storage

sudo mkfs.btrfs /dev/sdb
sudo mkdir -p /pool1 && sudo mount /dev/sdb /pool1
```

Persist the mount in `/etc/fstab` (UUID) or a systemd mount, or `diskDir` lands on the root filesystem.

## Step 1: Controller Server

### 1.1 Declare

```bash
kurrent config print init-defaults > control_plane/kurrent.yaml
```

```yaml
apiVersion: kurrent.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: kurrent-cp
spec:
  networking:
    interface: enp3s0
    ipv4:
      subnet: 192.168.80.0/24
      dhcpRange: 192.168.80.50,192.168.80.100
      gateway: 192.168.80.2
      dns: 223.5.5.5
```

- `interface`: the PXE-facing interface, not the management NIC.
- At least one of `ipv4` and `ipv6` is required: keep only `ipv4` for IPv4-only, replace it with `ipv6` for IPv6-only (see the [Configuration Reference](../reference/configuration.md)), and declare both for dual-stack.
- `dhcpRange`: one `start,end` string.

The default SAN already covers local management and the IPv6 boot address (with `ipv4` it includes `IP:127.0.0.1,DNS:localhost`; with `ipv6` it appends `bootServerIp`). To open the WebUI by management IP, add that address to the server certificate SAN while keeping the loopback entry needed for local management:

```yaml
  serverCert:
    san: "IP:192.168.1.10,IP:192.168.80.1,IP:127.0.0.1,DNS:localhost"
```

An IPv6-only deployment defaults to a SAN containing only `[bootServerIp]`, and `admin.conf` defaults to `https://[bootServerIp]/api/cp`; add any other IPv6 management address to `san`.

```bash
sudo kurrent config validate && sudo kurrent config show
```

### 1.2 Start

```bash
(cd webui/app && npm ci && npm run build && test -f dist/index.html)
sudo kurrent init --system
```

A system deployment also installs the in-repository declaration at `/etc/kurrent/kurrent.yaml` and idempotently generates the CA master key outside the state root at `/etc/kurrent/ca-master.key` (root 0400, mounted read-only into the control plane at `/run/secrets/ca-master.key`). Lab deployments keep the master key at `~/.config/kurrent/ca-master.key` (0600). Back up the master key separately from the state root: losing it makes CA private keys in the state root undecryptable, and existing CAs plus signed firmware embedding the boot CA must be rebuilt. A failure rolls back to the previous declaration; a failed credential exchange resumes when re-run. The full flow is in the [CLI Reference](../reference/cli.md#control-plane-initialization). If a state-root reset or replacement regenerates the CAs, the boot CA changes and firmware embedding the new boot CA must be rebuilt and redeployed per Step 3.

### 1.3 Verify

```bash
STATE=/var/lib/kurrent
CP=https://127.0.0.1     # IPv6-only: https://[fd00:80::2]
curl -k "$CP/healthz"
curl -ks "$CP/" | grep -q '<div id="root">'
sudo kurrent config status
```

Open `https://<controller-management-address>/` and sign in with a token from `kurrent token create --usage admin`; browser mTLS import is in [Operations](../tasks/operations.md#management-entry-points).

The CLI credential is installed into the invoking user's home by `kurrent init` (`/root/.kurrent` for system deployments). Other administrators can copy `admin.conf` into their own `~/.kurrent/`; after rotation re-run `kurrent init --system` or `kurrent credentials install`.

Later steps use:

```bash
STATE=/var/lib/kurrent
P=$STATE/control-plane/state
api() { sudo curl -sS --cert "$P/pki/users/admin/client.crt" --key "$P/pki/users/admin/client.key" \
  --cacert "$STATE/control-plane/state/certs/server.crt" "https://<controller-management-address>/api/cp$1" "${@:2}"; }
```

Bracket IPv6 literals in the management URL (for example `https://[fd00:80::2]/api/cp`).

### 1.4 Firewall and host baseline

All containers use host networking and listen directly on host ports, so `ufw`/`nft` rules apply to the management, boot and data-plane ports:

```bash
sudo ufw allow 67/udp && sudo ufw allow 69/udp && sudo ufw allow 547/udp
sudo ufw allow 80/tcp && sudo ufw allow 443/tcp && sudo ufw allow 4443/tcp
sudo ufw allow 53 && sudo ufw reload    # only when spec.networking.ipv4.dns or ipv6.dns points at the controller
sudo kurrent host check
```

Per the [Security Checklist](#security-checklist), further restrict 4443 to the boot segment.

### 1.5 Issue the node token

```bash
sudo kurrent token create --agent-id 3f2a9c1d8b7e --cp-url https://192.168.1.10 --storager-ip 192.168.1.20
```

- `--agent-id`: 12 lowercase hex; allocated by the control plane when omitted.
- The token is single-use with a 60-minute TTL; use `--uses N` for bulk onboarding.

The nvmet-host credential is derived at enroll. The output is the join command for the next step.

## Step 2: Storage Node

### 2.1 Declare

```bash
kurrent config print node-defaults > storager/kurrent.yaml
```

```yaml
apiVersion: kurrent.io/v1
kind: NodeConfiguration
spec:
  agent:
    backend: nvmet
    storagerIp: 192.168.1.20
    advertiseUrl: https://192.168.1.20:4840
    diskDir: /pool1/storager_img
    nqnBase: nqn.2026-07.com.kurrent
  controlPlane:
    url: https://192.168.1.10
```

- `advertiseUrl`: controller → Agent HTTPS address on port 4840; must be the storage management address on split hosts, with IPv6 bracketed (for example `https://[fd00:80::3]:4840`).
- `storagerIp`: address devices use for data-plane 4421 (bare IPv4 or IPv6 literal, required for nvmet); `join --storager-ip` overrides it.
- `diskDir`: absolute path on a mounted data disk.
- `nqnBase`: consistent across the cluster.

Co-located deployment (controller and storage node on one host): the Agent uses host networking and listens directly on host 4840; set `advertiseUrl` to a controller-reachable address on that host (usually the same host as the controller, for example `https://192.168.1.10:4840`, or `https://[fd00:80::2]:4840` on IPv6-only). Set `storagerIp` to the PXE-side address (for example `192.168.80.1`) so devices reach 4421 (it can be adjusted on the WebUI Agents detail page after registration); run the host baseline with `kurrent host check --role all`.

The identity is not in the declaration; join writes it to `storager/state/agent.id`.

### 2.2 Join

```bash
sudo kurrent join https://192.168.1.10 --token <token> --agent-id 3f2a9c1d8b7e --storager-ip 192.168.1.20
```

Split hosts supply the controller trust anchor on the first join. The system state root is `/var/lib/kurrent`; use an absolute remote path:

```bash
ssh admin@192.168.1.10 'sudo cat /var/lib/kurrent/control-plane/state/certs/server.crt' > /tmp/cp-ca.crt
sudo kurrent join https://192.168.1.10 --token <token> --agent-id 3f2a9c1d8b7e --storager-ip 192.168.1.20 --cp-ca /tmp/cp-ca.crt
```

Bracket IPv6 controller addresses (for example `kurrent join https://[fd00:80::2] ...`); `--storager-ip` stays bare.

Validation failures write nothing; reruns are idempotent. The flow is in the [CLI Reference](../reference/cli.md#node-join).

### 2.3 Verify

```bash
docker logs storager-agent 2>&1 | grep pki
docker exec kurrent-nvmet-host python /app/healthcheck.py; echo $?
```

Expect `pki: client cert ok` and a health check exit of 0. On the controller:

```bash
sudo kurrent agents list    # HEALTH=ok
```

`advertiseUrl` (controller → 4840) and `storager_ip` (devices → 4421) are distinct; set the latter in the WebUI Agent detail when the data plane uses a separate segment.

Firewall (storage node):

```bash
sudo ufw allow 4840,4421/tcp && sudo ufw reload
```

## Step 3: Firmware and Device Admission

Before starting, prepare Secure Boot: the boot CA is created by `kurrent init` (`<state-root>/control-plane/state/pki/ca/boot/ca.crt`); the signed image embeds the platform keys (PK / KEK) and the artifact signing certificate, and the target's `db` is written by the deployment enrollment window on the first network boot, with no per-machine import.

### 3.1 Firmware

Build `snponly-sb.efi` and `ipxe-sb.efi` following [Build Signed Firmware](../tasks/build-firmware.md), then place them in the TFTP root and restart dnsmasq following [Deliver Signed Firmware](../tasks/deploy-firmware.md). Verify the artifacts:

```bash
api /boot-assets | jq '{firmware, secureboot}'   # secureboot.status=ok
```

### 3.2 Admit

Open one deployment enrollment window in WebUI → **Devices**, let the target network-boot to write the platform keys, reboot, report its TPM fingerprint and join the pool (see [Provision Target Trust Stores](../tasks/enroll-platform-keys.md)). Or:

```bash
api /settings/enrollment-window -X POST -H 'Content-Type: application/json' \
  -d '{"ttl_minutes": 30, "max_devices": 20}'
docker logs -f kurrent-dnsmasq 2>&1 | grep -E "DHCPACK|pxe|ipxe"
```

Chain: DHCP → TFTP first hop → `/boot/phase` runs `sbenroll` in the deployment enrollment window and writes PK / KEK / db → automatic reboot → verified boot → report and nonce over 4443 → TPM creates the AK and reports the EK fingerprint → `/devices/report` pins `tpm_fingerprint` and admits the device; later boots require a PCR quote. The first network boot only writes keys and reboots; admission happens after the reboot. A fingerprint mismatch is rejected without overwriting; recovery uses the device layer — unbind if bound, revoke, purge the revoked entry, then re-register in a new window.

```bash
api /settings/enrollment-window -X DELETE
```

Disable enforcement only for migration or troubleshooting: `api /settings/enforcement -X PUT -H 'Content-Type: application/json' -d '{"enabled": false}'`, then restore it.

## Step 4: System Disks and the First Boot

Run these on the controller with the `api` helper from 1.3; every step also works in the WebUI.

### 4.1 Master image

The master must be a whole-disk image (GPT, ESP and root partition) with `_tpl_` in the filename, placed in the storage node's `diskDir`; partition images, archives and installation media cannot be used directly. Building it is in [System Disk Customization](../tasks/system-disk.md).

```bash
# Build host: convert qcow2 to a whole-disk raw image (skip if already raw)
qemu-img convert -O raw master.qcow2 _tpl_ubuntu2404.img
scp _tpl_ubuntu2404.img admin@192.168.1.20:/pool1/storager_img/
```

```bash
api /masters | jq '.agents[] | {agent, masters: [.masters[] | {name, gpt}]}'
```

`gpt` must be `4k`, otherwise boot fails with `0x7f22208e`.

### 4.2 Bind a Worker

WebUI Devices page, or:

```bash
WORKER_ID=$(api /workers -X POST -H 'Content-Type: application/json' \
  -d '{"hostname":"worker-01","mac":"00:0c:29:b9:8b:2d"}' | jq -r '.worker_id')
```

`worker_id` is allocated by the control plane (12 lowercase hex); use the returned ID in subsequent requests.

### 4.3 Create a system disk

```bash
api "/workers/$WORKER_ID/luns/disk" -X POST -H 'Content-Type: application/json' \
  -d '{"type":"master","os":"ubuntu","os_version":"24.04","name":"_tpl_ubuntu2404.img"}'
```

Placement is decided by the control plane; the response carries the `os_tag` and disk NQN; the first disk becomes the default.

### 4.4 Switch the default disk (optional)

The first disk already becomes the default; pick another only when a Worker has multiple disks:

```bash
api "/workers/$WORKER_ID/default-disk" -X PUT -H 'Content-Type: application/json' \
  -d '{"disk":"<os_tag>"}'
```

Without a default disk `/boot-vars` returns `menu-default=reboot`.

### 4.5 Cold-boot acceptance

```text
DHCP → iPXE → /boot-vars → NVMe/TCP TLS 1.3 → GRUB → kernel → initramfs (NBFT/NBCT) → rootfs → login
```

For an empty menu, a data-plane connection failure, an authentication failure or `0x7f22208e`, see [Troubleshooting](../tasks/troubleshooting.md); for `0x7f22208e` check that `gpt` is `4k` in `/masters` first.

## Security Checklist

| Item | Requirement |
| --- | --- |
| Network and switching | Dedicated PXE segment with the control plane as the only DHCP/DHCPv6 and TFTP/TFTPv6 provider; TFTP root mounts only the first-stage images (`snponly.efi` / `ipxe.efi`) and `boot.ipxe`; switches enable DHCP snooping, DAI, RA guard and port security |
| Exposed ports | Control plane 22, 53/67/69/547, 80/443/4443 (4443 boot segment only); storage nodes 4840/4421 |
| Host baseline | `sudo kurrent host check --strict` with no FAIL or SKIP; CA ciphertext, `admin.conf`, credentials and audit files at 600; the CA master key is outside the state root, mode 0400/0600 and 32 bytes long |
| Registration and attestation | deployment enrollment window opened on demand with a quota and closed afterwards; TPM attestation on by default; devices without a TPM are not admitted |
| Secure Boot and artifacts | Site signing certificate and the Microsoft UEFI CA in `db`; artifacts from a `build-sb.sh` signed build, with `secureboot.status=ok` in `/boot-assets` |
| Certificates and audit | User certificates issued on demand and revoked on departure or compromise; CRL refresh, credential pushes and audit alarms reviewed regularly |
| Backup and firmware | Back up the state root and CA master key separately, encrypted and with tested recovery; losing the master key makes CA keys undecryptable; firmware artifacts verified with `SHA256SUMS` |
