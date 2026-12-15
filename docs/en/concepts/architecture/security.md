# Security Model

Kurrent's security boundary consists of four independent trusts:

| Boundary | Protected object | Anchor |
| --- | --- | --- |
| Management plane | Who may call management APIs | users CA certificates / management tokens / server-side sessions |
| Component plane | Which storage-node components may join and renew | nodes CA + bootstrap token bound to a node identity + CRL |
| Device plane | Which machine may obtain boot credentials | TPM AK + PCR baseline + deployment enrollment window + binding; the boot chain adds a signed first hop and a fixed boot CA |
| Data plane | Who may connect and whether content is encrypted | DH-HMAC-CHAP + TLS 1.3 PSK |

They cannot substitute for each other. A compromised management plane does not let a device claim boot credentials; a non-exportable device identity key still grants no management access.

## Threat Model

### Assumptions

- Control-plane hosts, storage-node hosts and network equipment are managed by a trusted operator; host root compromise is treated as loss of the corresponding boundary.
- The PXE network is a dedicated trust boundary, and the deployment provides Layer-2 protection.
- Physical access to devices is controlled; clearing the TPM or replacing the mainboard is outside the defended range, and its consequences are listed under residual risks.
- Operators use management credentials with least privilege; backups and key storage are protected by the deployment.

### Goals

- Unauthorized principals cannot read ledgers, change bindings, issue credentials or perform writes through the management plane.
- An unclaimed, unbound or un-attested device cannot obtain another Worker's boot variables.
- Revoked components and users cannot continue over mTLS.
- NVMe/TCP data-plane content is encrypted in transit; missing credentials refuse the boot instead of falling back to plaintext.

### Residual Risks

- **Runtime compromise**: TPM attestation covers boot measurements only. A compromised operating system can still obtain the current PSK within the rotation window and read the mounted system disk; a shorter rotation period and revocation are the countermeasures.
- **Boot-plane and availability denial of service**: forged DHCP/ARP, link disruption, DHCP pool exhaustion and endpoint resource exhaustion can block or disturb boot; there is no complete DoS design.
- **Platform baseline acceptance**: per-model PCR behavior for discrete TPMs and AMD fTPM, and per-model signed-firmware acceptance, are not complete.
- **Host root and a single control plane**: control-plane or storage-host root is treated as loss of the corresponding boundary; the control plane is a single node with file state, and host failure requires backup recovery.
- **Physical access**: clearing the TPM or replacing the mainboard loses the original AK; the device degrades to an unregistered machine that must be deleted from the ledger and re-admitted during the deployment enrollment window. The original identity does not return.
- **Encryption of keys at rest**: users / nodes / control / boot CA private keys are stored inside the state root as AES-256-GCM ciphertext, with the master key outside the state root; DHHC-1 keys, derived PSKs and leaf private keys still exist in plaintext where the chain requires them (see the data plane), and disk/backup encryption belongs to the deployment. The master key and the running control-plane process can decrypt CA private keys, so host root or control-plane process compromise remains loss of the corresponding boundary.

## Management Plane

### Entry Convergence

- The only external entry is nginx `443`; the control-plane service has no TCP listener and listens on an in-container unix socket.
- Identity headers are trusted only when injected by nginx; other proxied locations clear them. Opening a second entry or allowing external header injection would bypass management authentication.
- The control-plane container does not mount `docker.sock`.

### Principal Classes

nginx derives the principal class from the certificate issuer:

- users CA → `human`;
- nodes CA → `component`;
- the control domain does not enter 443.

Every route declares its accepted classes; a route without a declaration fails at startup. Cross-class access returns 403: component certificates cannot enter the management plane, and human certificates cannot call component renewal.

### Credentials

| Credential | Protection |
| --- | --- |
| User certificate | The private key is generated and kept locally; the control plane only signs CSRs; revocation by serial |
| Management token | Only a digest is stored; scopes narrow permissions; TTL and revocation |
| Session | Cookie carries only jti/exp/epoch; identity comes from the server ledger; per-session and sign-out-all revocation |
| Management credential handoff | One-shot exchange directory: per-file SHA-256, 0700 directory / 0600 files, owner alignment; the CLI consumes and deletes the copies only after its self-test, while the authoritative file stays in the state root |
| CA private keys | users / nodes / control / boot CA private keys are stored as AES-256-GCM envelopes under `state/pki/ca` (0600, AAD bound to CA kind and root ID); the 32-byte master key sits outside the state root and is mounted read-only at `/run/secrets/ca-master.key` |

Reads require authentication; writes require the `admin` group; session-authenticated writes additionally require same-origin.

### Audit

Every management request writes an audit record to the separate `state/audit.db` through a dedicated writer thread with batched commits, without contending for the business ledger write lock; if the write fails or the queue is unavailable the request returns 503 (fail-closed). Authenticated principals are rate limited per principal, anonymous failures are sampled per source within a global budget, and over-limit requests return 429 with only throttled alarms. Alarms cover credentials injected without attestation, cross-class access, unknown issuer/CRL hits, authentication-failure bursts, bootstrap identity mismatch, certificate and CRL changes, user-file changes and audit failure.

## Component Plane

- Component certificates are issued by the nodes CA; first join requires a bootstrap token bound to `agent_id`, single-use by default.
- Components renew before expiry; the control plane checks the peer serial against the CRL.
- Components periodically fetch the nodes CRL; a missing or expired CRL fails closed instead of allowing traffic.
- Revoking a component also deletes its bootstrap tokens, closing the window where a certificate could be reissued immediately.
- A revoked node is recovered by issuing a new token and running `kurrent join`; the old certificate does not need manual deletion.

## Device Plane

### Three Trust Objects

Admission at boot rests on three trust objects that cannot substitute for each other: the first-hop code (the site signing certificate in the UEFI `db`), the boot server (the boot CA embedded in the signed firmware) and the device identity (a TPM AK whose private key is not exportable). Their anchors, verification timing and failure results are in [Boot Trust](../boot-chain/trust.md).

The first hop signs the static scripts, boot CA and boot HTTPS port into one binary and leaves the controller address out by default, and TFTP delivers only that binary, so its contents cannot be replaced separately. The boot CA only issues the 4443 leaf; rotating it requires re-signing the firmware, and the platform keys do not change with it. Platform keys (PK / KEK / db) are written on the first network boot by the deployment enrollment window (see [Provision Target Trust Stores](../../tasks/enroll-platform-keys.md)); once the window closes the PK is fixed and later changes need the offline keys. Admission requires Secure Boot enabled, so a deployment cannot bypass first-hop protection by disabling it.

With all three anchors in place, an attacker on the same Layer 2 is limited to denial of service: forged DHCP/ARP or a link disruption can stall a device or make it retry, but cannot replace the first hop, swap scripts or impersonate the boot server.

### Device Identity and Admission

- Device identity is a TPM 2.0 attestation key (AK): the private key is created inside the TPM, is not exportable, and cannot be read by a booted system. The first report also pins the firmware-collected TPM fingerprint (EK public-key fingerprint + AK identity) and rejects later mismatches; the fingerprint is self-reported data and, without a vendor EK certificate chain, does not constitute a hardware trust-root proof.
- The deployment enrollment window only decides whether a device enters the pool; admission requires a valid AK, an EK public-key fingerprint and Secure Boot enabled, and devices without a TPM, without a fingerprint, or with Secure Boot off are rejected. TOFU is used because general-purpose hardware does not guarantee a vendor EK certificate chain; TOFU pinning provides first-use binding and later continuity checks only, and the first-use race inside the window is treated as residual risk bounded by the provisioning environment and the window TTL.
- The binding is `bound_worker_id` on the device side; `/boot-vars` verifies that the requesting MAC belongs to that Worker's bound device.
- Challenge-attestation uses a one-shot nonce and a PCR quote with the nonce copied verbatim into `extraData`; enforcement is on by default, and no AK, an invalid quote, a replayed nonce or a PCR digest that does not match the baseline is rejected.
- The control plane validates the quote structure and signature without side effects, then consumes the nonce, and only then compares the baseline, so a malformed quote does not burn the nonce.

### Platform Baseline and Firmware Changes

The PCR baseline covers firmware, Secure Boot policy and boot configuration. Upgrading firmware, changing Secure Boot keys or adjusting boot entries changes the PCRs; attestation is then rejected with `pcr_mismatch` and boot credentials stop flowing. After verifying the change, an administrator approves the device's latest reported digest in the device detail page, and the next boot is checked against the new baseline. This separates legitimate platform changes from unexplained measurement drift and never allows a silent pass.

The baseline is recorded when the first attestation succeeds. If that first attestation happens under attacker control, the baseline is poisoned, so first enrollment must be verified against the provisioning environment; before the first pass there is no trusted history to compare against, which makes the provisioning environment the premise of the baseline, and later digest changes only go through administrator approval.

## Data Plane

- Authentication: DH-HMAC-CHAP; the target restricts initiator Host NQNs through `allowed_hosts`.
- Encryption: TLS 1.3 on a single port `4421`, shared by firmware and kernel segments.
- The PSK is derived from the authentication key and not stored separately; rotating or revoking the key rotates or revokes the PSK atomically.
- On the storage node the PSK lands in the kernel `.nvme` keyring; `tlshd >= 1.5.0` with process-keyring priority is required so a stale key cannot shadow a new one.
- On nvmet, a missing key or an unready port withholds the full boot-variable payload; non-nvmet backends project no NVMe-oF credentials. `menu.ipxe` fails when required variables are missing rather than assembling a plaintext URI.

### Keys at Rest

CA private keys are stored as ciphertext inside the state root:

- Root private keys for the users, nodes and control CAs and the boot CA key are `KURRENT-CA-KEY-V1` AES-256-GCM envelopes with mode 0600; associated data (AAD) binds `kurrent-ca-key:v1|<kind>|<root_id>` or `kurrent-ca-key:v1|boot`, so moving a ciphertext to another root or kind fails authentication.
- The master key is 32 random bytes outside the state root: `/etc/kurrent/ca-master.key` (root 0400) for system deployments, `~/.config/kurrent/ca-master.key` (0600) for lab deployments, overridable with `KURRENT_CA_MASTER_KEY_FILE`; compose mounts it read-only into the control plane at `/run/secrets/ca-master.key`, referenced by `KURRENT_CP_CA_MASTER_KEY_FILE`.
- A missing, wrong-length, over-permissive, tampered or mismatched key makes the control plane fail closed without plaintext fallback: `/healthz` returns 503 and the startup error is recorded. Plaintext CA private keys are rejected and require resetting the state root and re-running `kurrent init`.
- Back up the master key separately from the state root; losing it makes the CA keys in state backups undecryptable, and regenerating the CAs invalidates existing certificates and signed firmware that embeds the boot CA. Host root or a running control-plane process can still read the master key and decrypt CA keys; that is the boundary of this at-rest encryption.

DHHC-1 keys, derived PSKs and leaf private keys (including the boot-server leaf, management/component/client leaf keys) still exist in plaintext where the chain requires them:

- control-plane state files (0600);
- Agent cache (0600);
- storage-node configfs and kernel keyring.

Deployments own disk/backup encryption, host root boundaries and physical security for these locations.

## What's next

- Admission decisions at boot: [Boot Chain](../boot-chain.md)
- Firmware trust boundary and residual risk: [Boot Trust](../boot-chain/trust.md)
- Identity types and lifecycle: [Identity and Access](../identity.md)
- Credentials and the data plane: [Storage and Data Plane](../storage.md)
- Deployment steps and the security checklist: [Deployment](../../setup/deployment.md)
- Components and ports: [Architecture](./index.md)
