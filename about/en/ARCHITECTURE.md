# Architecture

![Architecture](https://hexchora.github.io/docs/diagrams/en/architecture.svg)

## Control Plane / Data Plane Separation

The system is split along one clean line: the **control plane** handles identity, scheduling and configuration over HTTPS; the **data plane** carries NVMe-oF block I/O and never touches the control plane. A Worker's disk traffic flows directly between the device and its Storager host (TCP `4421`, TLS 1.3), so a control-plane outage degrades provisioning but never in-flight I/O.

## The Three Roles

### Controller

The brain. A containerized node running:

- the **Control Plane HTTP service** (in-container unix socket `/run/hexchora/cp.sock`, reached by nginx only; no TCP listener) — device ledger & pool, device↔Worker binding, worker lifecycle, storage scheduling (system disk create / delete), boot-variable projection, audit log
- **nginx** (host network; `:443` management entry, `:4443` boot HTTPS, `:80` redirect only) — WebUI SPA, management API (`/api/cp/`), boot-chain bare paths (`/devices/…`, `/boot-vars`) and iPXE menus (`/tftp/`); listener address families follow the `spec.networking` declaration
- **dnsmasq** (host network) — DHCP/DHCPv6, RA, TFTP/TFTPv6 and boot-file distribution
- the **Web UI** — one client of the REST API, not a separate system; it authenticates with a session cookie
- the **CLI** (`hexchora`) — `config print` emits the declaration → `init` converges the control plane → `token create` issues bootstrap credentials → `join` brings a node in

All runtime containers use host networking and listen directly on host ports.

Control-plane ledgers, sessions, users and both audit streams are persisted in `control-plane/state/hexchora.db` (SQLite, WAL, 0600) under the state root outside the repository; key material and derived files stay on disk. The system state root is `/var/lib/hexchora` (root 0700) and the deployment record is `<state>/deployment.yaml`. The in-repository `control_plane/hexchora.yaml` is the source declaration; a system deployment installs it at `/etc/hexchora/hexchora.yaml` through `hexchora init --system` and mounts it read-only, and artifacts such as `dnsmasq.conf` are rendered from it at control-plane startup. State is decoupled from the repository, so moving or renaming the checkout does not change the deployment. Every capability is exposed as REST — the Web UI and the CLI are just clients of it.

### Storager

Block storage. Each node runs two components:

- **API Agent** (host network `:4840`, mTLS) — disk-file lifecycle (master scan, reflink clone, delete) and the storage-scheduling client, driving the local backend over HTTP
- **nvmet-host** (shared-volume UDS, host-network host service, mTLS) — translates control-plane commands into kernel configfs operations (subsystem / namespace / port / `allowed_hosts` and `dhchap_key`) and injects TLS pre-shared keys into the kernel's global `.nvme` keyring; the data-plane port is **`4421` (TLS 1.3), shared by the firmware and kernel boot segments**

The backend of choice is **nvmet**; the iSCSI backends (stgt / lio) keep their code but have no live boot path on the main branch (the historical implementation lives in the `iscsi-classic` branch). Backend differences are encapsulated inside the Agent: the control plane only ever speaks HTTP, and the data-plane address and Host NQN are delivered to devices through boot variables.

### Devices

The stateless compute side. A physical device holds no persistent state: on PXE boot it reports its fingerprint (MAC / UUID / SMBIOS / CPU / memory / NIC — 11 fields) and is admitted into the **device pool**; after being bound to a Worker (its compute identity) and given a system disk, it boots with NVMe-oF as its root device (`nvme://<storager>:4421/<disk NQN>?tls_psk=…`). Block I/O travels the data plane, never the control plane.

## Three Entities: Device, Worker, System Disk

The role layer maps onto an entity layer of three objects:

| Entity | Identity | Notes |
|---|---|---|
| **Device** | MAC (unique) | Physical machine, ledger entry; the authoritative side of the binding |
| **Worker** | `worker_id` (== hostname) | Compute identity; a Device bound to a Worker becomes that Worker's booting node |
| **System Disk** | **NQN** (`<base>:<hostname>.<os>.<os_tag>`) | Storage volume (master-clone or empty); multiple disks per Worker |

The disk is identified by its **NQN**; the IQN is derived from it (used by the iSCSI compatibility backend). `os_tag` is 12 random hex digits — at once the disk-filename suffix and the last NQN segment.

The binding relationship is authoritative on the **device side** (`bound_worker_id`); the Worker only holds a projection. Disks are decoupled from machines: unbinding or rebinding returns the device to the pool while its system disks stay on the Worker.

- Device lifecycle: `pooled` (in pool, awaiting binding) → `bound` → `revoked`
- Rebinding with `force=true` is atomic: new binding persisted, old binding cleared, ledger snapshot restored on failure
- One Worker can carry multiple system disks (different systems) and switch the default boot system online
- `readiness` = bound device + system disk (`ready` / `partial` / `idle`)

## Boot Chain

1. Device powers on → DHCP (dnsmasq) → TFTP downloads iPXE and the `boot.ipxe` pointer → iPXE boots and fetches `boot.ipxe.cfg` over HTTPS
2. **Device identity**: `akgen` creates an AK inside the TPM (the private key cannot be exported) → `akpub` exports the public key and name, `ekpub` collects the EK fingerprint → `/devices/report` sends the fingerprint, AK, EK public-key fingerprint and Secure Boot state; an unknown MAC is admitted **only while the deployment enrollment window is open with a valid AK, a valid EK public-key fingerprint and Secure Boot enabled**, and the first valid report pins the TPM fingerprint
3. **Challenge-attestation**: `/devices/challenge` returns a one-shot nonce → `quote ${nonce}` produces a SHA-256 quote over PCR 0/2/4/7 → `/boot-vars?…&quote=&quote_sig=`
4. **`/boot-vars` admission**: identity match (MAC resolved through the device ledger; hostname is a fallback when no MAC is supplied or the ledger has no hit) → **binding is authentication** (the request MAC must belong to the matched Worker's bound device) → TPM attestation (enforcement is on by default; no AK / invalid quote / replayed nonce / PCR mismatch are all rejected) → credentials injected only when the key store has an entry (**on nvmet nodes the key is issued automatically when a system disk is created**); only then are root-path, NQN and key projected
5. A pooled-but-unbound device loops on `reboot` until bound
6. **Data-plane connect**: root-path is `nvme://<storager>:4421/<disk NQN>?secret=…&tls_psk=…&tls_trsvcid=4421`, authenticated with **DH-HMAC-CHAP** and encrypted with **TLS 1.3**; the key follows the Worker and lives only for this boot session — it is never written to disk
7. **Hand-off to the OS**: at sanboot the firmware installs the **NBCT** credentials table (a custom ACPI table, registered iBFT-style, one record per session: traddr / trsvcid / nqn / hostnqn / secret, plus the TLS PSK and TLS port when the control plane provisioned them); the initramfs `nvmeof-connect` consumes **NBFT** (network and subsystem discovery) and **NBCT** (credentials and hostnqn identity relay) to reconnect — with `--tls` on the TLS port, once a PSK is available — and mount the root filesystem
8. The system boots to a login prompt — **not a single byte of machine identity is written into the disk**

> Status: NBCT is produced by the firmware (patch `0009`); **iPXE-side NBFT generation is still pending** — the verified end-to-end chain (QEMU + nvmet, six rings, authenticated) injects an NBFT table to emulate the "firmware pre-generated" stage.

## Security Boundary

Two orthogonal layers of trust.

**① Management-plane authentication** — three credential types tried in order, all producing one `Identity{name, groups, method, class}`:

- mTLS client certificate (nginx validates the chain and passes DN / issuer / serial / fingerprint / class through; CN = user, groups resolved from the `users` table in `state/hexchora.db`; `POST /pki/users/{cn}` issues one for a registered user; users-CA revocation goes through a CRL (per serial is supported) and is rejected on the next handshake; the CRL is re-signed every 12 hours and reloaded by an in-container nginx watcher)
- management token (Bearer; only a sha256 digest is stored; scopes `admin` / `readonly` / `enroll`; TTL defaults to 24 hours, max 30 days; `last_used_at` is written back with throttling)
- server-side session (the `__Host-hexchora_session` cookie carries only `{jti, exp, epoch}`; identity and groups come from the `sessions` table in `state/hexchora.db`; 12-hour TTL, deleting the registry entry invalidates the next request, with per-session and sign-out-all revocation)

Credentials are split into three independent roots: `users` (human certificates), `nodes` (agent / nvmet-host), and `control` (control-plane clients). nginx trusts only the users + nodes public bundle and derives the principal class (`human` / `component`) from the certificate issuer; every control-plane route declares its accepted classes and **denies by default** — component certificates cannot reach the management plane, and human certificates cannot call `/enroll/renew`. Bootstrap tokens are bound to a node identity (`agent_id`) and are **single-use by default** (60-minute TTL; bulk onboarding opts into `max_uses` explicitly); the old "any node can use it" generic token no longer exists.

Component certificates are revocable immediately: they are registered by serial at issuance (enroll / renew), and `DELETE /pki/components/{agent_id}` marks the revocation, writes the nodes CRL (the second table in `clients.crl`), reloads nginx, and deletes that node's bootstrap tokens; `/enroll/renew` returns 403 for a revoked serial, closing the window where a certificate could be re-issued before the CRL reload.

Authorization: read requests only need to be authenticated; write requests require the `admin` group. A token with the `enroll` scope may only issue bootstrap tokens, never admin tokens. Self-bootstrap: at startup the control plane creates the three CAs, signs the admin certificate with the users CA (CN=admin, no O) and renders `admin.conf`, and records the admin group mapping in the `users` table.

**Audit and alarms**: every request appends one record to the auth audit table in `state/hexchora.db` (principal class / principal / issuer / serial / fingerprint / route / decision / reason / request_id) with no secrets or token plaintext; if the write fails the request returns `503` (fail-closed). Eight detections are written as `event=alarm`: boot credential `injected && !verified`, component/control on a management route, unknown issuer / CRL hit (CRL rejection happens at the nginx handshake layer; the audit
records issuer evidence that reaches the app), an authentication-failure burst, bootstrap identity/CN mismatch, user/admin certificate issuance / CRL update / CA generation, user-directory changes, and audit write failure.

**Trust premise**: `X-Client-Cert-*` and `X-Client-Class` headers are only trusted from nginx (cleared by default on every other proxied location), so **443 is the only external entry and the control plane listens on a unix socket only** — remove either one and an administrator identity can be forged.

**② Device identity trust root** — device authentication along the boot chain:

- the AK is created and persisted inside the TPM, and its private key cannot be exported; fingerprint reporting is unauthenticated but only feeds the pool and grants no privilege
- challenge-attestation (one-shot nonce bound to the MAC, PCR 0/2/4/7 against the platform baseline) proves the boot configuration has not drifted; the AK cannot be rotated online, and recovery deletes the ledger entry and re-admits the device; `report` / `challenge` / `boot-vars` are rate-limited per source IP (`boot-vars` is the most expensive attestation path)
- the first hop depends on Secure Boot verifying signed firmware; admission requires Secure Boot enabled
- boot CA single anchor: embedded into the signed firmware at build time; boot HTTPS accepts only certificates issued by that CA and never falls back to first-contact trust
- **binding is authentication**: `/boot-vars` validates that the requesting MAC belongs to the matched Worker's bound device, preventing another device from stealing a Worker's boot identity

**Authentication ≠ encryption — two separate layers**: DH-HMAC-CHAP answers "who may connect" and does not by itself protect data-plane content. Content protection is **TLS 1.3 on the data-plane port** (`4421`, `tsas=tls1.3`, `treq=required`), which both boot segments share: the firmware performs the TLS 1.3 PSK handshake itself, and the kernel/initramfs reconnects on the same port with `--tls` after the NBCT table hands it the PSK. The pre-shared key is a **pure function of the Worker's DHHC-1 key** (HMAC-SHA256, domain-separated): it is never stored as a separate field, so rotating or revoking the key rotates or revokes the PSK atomically. On the storage node the control plane's push lands it in the kernel's global `.nvme` keyring. Encryption is the default with **no plaintext fallback**: there is no second port to fall back to, so when the data port is not ready or the key is missing, the control plane withholds the boot variables (recording an audit event) and `menu.ipxe` drops to `failed` rather than assembling a plaintext URI.

## Protocol Evolution

The data plane has moved from iSCSI to **NVMe-oF (NVMe over TCP)**: the firmware main branch carries the full patch set (`0001`–`0014`, including the nvmetcp driver, TOFU fingerprinting, the device-key commands, NBCT, the firmware-side TLS 1.3 PSK client, `sbenroll`, DHCPv6 option 59 boot-host parsing and `ifconf --any` concurrent family initialization), and cold boot has passed whole-machine acceptance on several distributions.

The semantics — stateless compute, disk-machine decoupling, one identity chain from MAC to boot — do not depend on the protocol: Storager backends are already abstracted behind the Agent, so swapping the transport does not touch the architecture. iSCSI has no live boot path on the main branch (its historical implementation is kept in the `iscsi-classic` branch); cold boot over NVMe/TCP TLS — the firmware segment (iPXE `sanboot` performing the TLS 1.3 PSK handshake itself) and the kernel segment (`nvme connect --tls`) — has passed end-to-end acceptance for both, and what remains is aligning the NBCT table with distribution/upstream ecosystems.
