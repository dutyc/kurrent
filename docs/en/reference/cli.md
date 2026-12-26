# CLI Reference

`kurrent` is the control-plane command-line client and deployment tool. It ships as a single binary and covers declaration templates, control-plane initialization, node join, credential issuance, and daily queries. Syntax, full arguments, and behavior are authoritative in the repository's `cli/README.md`; this page summarizes the command surface and common flows.

## Install and credentials

Build from the `main` branch of the main repository (Go 1.27+, or allow the `toolchain` download):

```bash
mkdir -p bin
cd cli
go build -o ../bin/kurrent .
sudo install -m 0755 ../bin/kurrent /usr/local/bin/kurrent
sudo kurrent init --system     # first system deployment: also installs management credentials into ~/.kurrent
kurrent credentials install    # refresh the snapshot after rotation
```

[Releases](https://github.com/dutyc/kurrent/releases) also ship `kurrent-linux-amd64`, `kurrent-linux-arm64` and `kurrent-windows-amd64.exe`. A release can lag `main`; building from source is authoritative for the deployment line.

`kurrent init` installs `~/.kurrent/admin.conf` and certificate copies through the one-shot exchange (directory 0700, files 0600), so a PATH-installed binary works outside the repository over 443 mTLS. Re-run `kurrent init` or `kurrent credentials install` after credential rotation.

Credential discovery order:

1. The file given by `--credentials`
2. The `KURRENT_CREDENTIALS` environment variable
3. The record's `<state>/control-plane/state/admin.conf`
4. Walking up from the current directory for the legacy `control_plane/state/admin.conf`
5. `<exe>/../control_plane/state/admin.conf` next to the binary
6. The user-level snapshot `~/.kurrent/admin.conf`

Without management credentials, `--server` and `--token` must be given explicitly for the Bearer channel.

### One-shot credential exchange

The exchange directory `<state>/control-plane/bootstrap` (0700, owned by the deploying process; root in system deployments) is mounted as `/app/bootstrap`:

1. `init` writes `request`.
2. Once PKI and `admin.conf` are ready, the control plane copies `admin.conf` and the server CA, admin certificate and key it references into `pki/`, rewrites the paths to be bundle-relative, writes them 0700/0600 with the exchange directory's owner, then writes `ready` (per-file SHA-256) last and removes `request`.
3. The CLI verifies that paths stay inside the bundle, that hashes match, that certificate and key pair up, and that the server URL is usable, then installs the snapshot; only a passing mTLS self-test writes `consumed` and deletes the copies.

The bundle is a copy — the authoritative file remains `<state>/control-plane/state/admin.conf`. Any failure leaves `consumed` unwritten, so a rerun resumes from that step. The trust boundary is same-host filesystem ownership: the directory belongs to the deploying user and the container root can write it; credentials never appear in logs, command-line arguments or environment variables.

## Command surface

```text
kurrent [--credentials PATH] [--server URL] [--token T] <group> <verb> [args]
```

| Group | Subcommands | Purpose |
| --- | --- | --- |
| `config` | `print init-defaults` / `print node-defaults` | Print control-plane or node declaration templates |
| | `validate [--node] [--config PATH]` | Validate against the runtime schema inside the component image |
| | `show [--node] [--config PATH]` | Print the effective declaration with defaults injected |
| | `status` | Runtime declaration, configHash, dnsmasq and certificate drift |
| `init` | — | First-deployment transaction: validate, prepare state, start, exchange credentials, self-test; roll back or resume |
| `join` | — | Node join: generate or merge the declaration, converge the Agent |
| `deployment` | `show [-o yaml\|env]` | Read-only deployment record, repository root, state root, and manual compose variables |
| `reset` | `[--role control\|storage\|all] [--dry-run] [--purge [--backup PATH]] [--force]` | Layered deployment teardown; keeps system disks and state by default, `--purge` deletes disks, state, and the user credential snapshot |
| `host` | `check` | Read-only host baseline: listeners, Docker exposure, firewall, credentials, state root, storage kernel prerequisites |
| `token` | `create` / `list` / `revoke` | Issue, list, and revoke bootstrap and management tokens |
| `sessions` | `list` / `revoke` / `revoke-all` | Management session ledger and one/all revocation |
| `cert` | `keygen` / `issue` / `list` / `revoke` | User certificates: local CSR, issuance, listing, revocation |
| | `components` / `revoke-component` | Storage-node component certificates: listing and revocation |
| `credentials` | `install` / `show` / `remove` | Management credential user snapshot |
| `agents` | `list` / `get` / `add` / `edit` / `remove` / `probe` | Storage Agent ledger and capability probing |
| | `nvmeof` subcommand group | Storage-node NVMe-oF resource and operation record management |
| `workers` | `list` / `get` | Worker ledger (read-only) |
| | `credential show` / `set` / `revoke` | View, rotate, and revoke NVMe-oF authentication keys |
| `ops` | `list` | Operation audit log |
| `version` | — | Print the version |

## Control-plane initialization

```bash
kurrent config print init-defaults > control_plane/kurrent.yaml
$EDITOR control_plane/kurrent.yaml
sudo kurrent config validate
sudo kurrent init --system
sudo kurrent config status
```

`init` does the following:

- preflights Docker/Compose v2, the WebUI build output, and ownership/writability of the state root and `~/.kurrent`;
- builds the validation image and fully validates the declaration, writing nothing on failure;
- creates the system state root `/var/lib/kurrent` (root 0700), seeds the compose mount points, and writes `<state>/deployment.yaml` as `bootstrapping`; `--system` also installs the declaration at `/etc/kurrent/kurrent.yaml`; idempotently creates the CA master key outside the state root (system `/etc/kurrent/ca-master.key`, root 0400; lab `~/.config/kurrent/ca-master.key`, 0600; existing keys are never overwritten, a missing key gets 32 random bytes) and mounts it read-only into the control plane via `KURRENT_CA_MASTER_KEY_FILE`;
- starts the stack under the pinned project `kurrent`, restarts the control plane, and waits for `/healthz`; rolls back to the previous declaration and restores service on startup failure;
- waits for the one-shot credential exchange, verifies it, installs it into `~/.kurrent`, and runs an mTLS `GET /whoami` self-test with the installed copy;
- consumes the bundle, restarts dnsmasq, confirms it stays up, and moves the record to `ready`;
- is idempotent: rerunning after an edit applies the change; after moving the checkout it reuses the recorded state root and recreates the containers.

`--config` can point at another declaration file and apply it as the control-plane configuration. `--state-dir` selects the state root; `--system` uses `/var/lib/kurrent` and `/etc/kurrent` (requires root); `--adopt-state` migrates legacy in-repository state (stops the old stack, copies and verifies every file, then removes the old copies after success). A non-root lab deployment must pass an explicit `--state-dir`; a home-directory state root also requires `--allow-home-state`. The CA master key can be overridden with `KURRENT_CA_MASTER_KEY_FILE` but must stay outside the state root. `reset --purge` removes the state root and user credential snapshot but not the external master key; delete the key manually after confirming no state backups remain.

## Node join

```bash
# Control plane: issue a bootstrap token bound to the node identity and print the full join command
kurrent token create --agent-id 3f2a9c1d8b7e --cp-url https://192.168.80.1 --storager-ip 192.168.80.10

# Node: run the command output in the previous step
kurrent join https://192.168.80.1 --token <token> --agent-id 3f2a9c1d8b7e --storager-ip 192.168.80.10
```

`--agent-id` is the node identity and accepts only 12 lowercase hex characters; when omitted, the control plane allocates it at bootstrap-token issuance (an explicit value binds an existing identity for recovery), and both `kurrent token create` and the WebUI only consume the returned `agent_id`. `--storager-ip` is only written into the printed join command and is not sent in the token request; when omitted, the output carries the `DATA_PLANE_IP` placeholder. The first join writes it to `storager/state/agent.id` under the node state root; reruns must match the state file. Nicknames belong to the control-plane ledger and are set with `kurrent agents edit <id> --remark <text>`. The control-plane address is an origin (a reverse-proxy path prefix is allowed); a mistakenly pasted `/api/cp` suffix is removed before the declaration is written. An IPv6 control-plane origin must use brackets (for example `https://[fd00:80::1]`). `--storager-ip` writes `spec.agent.storagerIp` (a bare IPv4/IPv6 literal without a zone id or IPv4-mapped IPv6, and not loopback, unspecified, link-local or multicast); it is required for the nvmet backend when generating a declaration or when the declaration leaves the field empty, and optional for stgt/lio.

`join` does the following:

- generates `storager/kurrent.yaml` from the template when missing, or reads it and syncs the control-plane address when present;
- creates `storager/{state,bootstrap,pki,logs,certs}` under the node state root (default `/var/lib/kurrent` for root; non-root must pass `--state-dir`) and writes the identity `state/agent.id` and `bootstrap/agent.token` (0600);
- resolves the controller trust anchor into `certs/cp-ca.crt`: `--cp-ca` > the co-located controller's `control-plane/state/certs/server.crt` > an existing node copy;
- injects `diskDir`, the node state root and the trust anchor as compose variables and converges the Agent under the pinned project `kurrent-storage`;
- on the nvmet backend, checks kernel modules, configfs, and `tlshd >= 1.5.0`, and points to `storager/nvmeof/host-prepare.sh` when not ready;
- waits for the derived `nvmet-host` credential to be written, then restarts that component;
- is idempotent and safe to rerun.

`--dir` may point at the repository root or the `storager` directory; `--state-dir` selects the node state root; `--cp-ca` supplies the controller trust anchor on split hosts; `--storager-ip` supplies or overrides the data-plane address; `--adopt-state` migrates legacy in-repository node state. When the default `diskDir` sits inside the checkout, join warns that moving the repository moves the disk images; a fixed location needs an absolute path outside the repository.

## Host check

```bash
sudo kurrent host check                        # role inferred from running compose services
sudo kurrent host check --role all             # co-located hosts, or before containers start
kurrent host check --role storage              # kernel nvmet prerequisites / configfs / tlshd
sudo kurrent host check --role control -o json --strict
```

A read-only local check that does not call the management API and works before the control plane starts. Public TCP/UDP listeners (using `ss -lnt` and `ss -lnu` respectively, covering IPv4 and IPv6), Docker daemon TCP exposure, and ufw/nft/iptables/ip6tables inbound rules are checked for both roles, with role- and protocol-specific port allowlists (control: TCP 22/53/80/443/4443, UDP 53/67/69/547; storage: TCP 22/4840/4421, no UDP). Unexpected entries carry a `tcp` / `udp` protocol prefix. `control` additionally checks control-plane container exposure, credential permissions, the state root (outside the repository, 0700, correct owner, matching the deployment record) and the CA master key (present, 32 bytes, mode 0400/0600, outside the state root); `storage` additionally checks the nvmet / nvmet-tcp modules, configfs, and `tlshd`; `all` is the union. Containers are identified by compose service labels, not fixed names. Statuses are `ok` / `warn` / `fail` / `skip`; exit codes are `0` pass, `1` FAIL, `2` usage error, and `--strict` also counts SKIP as failure. Fixing system state still uses `sudo bash storager/nvmeof/host-prepare.sh`.

## Credential issuance

### Bootstrap token

```bash
kurrent token create --agent-id 3f2a9c1d8b7e
kurrent token create --agent-id 3f2a9c1d8b7e --uses 20
kurrent token create --agent-id 3f2a9c1d8b7e --storager-ip 192.168.80.10
```

- Single-use by default, 60 minutes (TTL comes from the control-plane declaration `spec.pki.bootstrapTokenTtlMinutes`);
- bound to `agent_id` (12 lowercase hex); enroll accepts only the same identity;
- `--uses` opens up the use count (1..1000, and no higher than the control-plane `spec.pki.bootstrapTokenMaxUses`, default 100);
- `--storager-ip` places the storage-node data-plane address in the printed join command (it is not sent in the token request); when omitted, the command keeps the `DATA_PLANE_IP` placeholder;
- prints a join command carrying the control-plane address, node id and data-plane address.

### Management token

```bash
kurrent token create --usage admin
kurrent token create --usage admin --scope readonly --ttl 24h
```

- For scripts and WebUI sign-in;
- `--scope` is `admin` / `readonly` / `enroll`;
- 24 hours by default; the upper bound comes from the control-plane `spec.auth.tokenMaxTtlHours` (default 720 hours);
- only a SHA-256 digest is stored; plaintext appears once in the issuance response.

`token list` lists unexpired entries; `token revoke <token_id>` deletes the entry and invalidates it immediately. `token_id` is the 6-character prefix before the dot (shown by `token list` or at issuance); pasting the full token is rejected so the secret never reaches server access logs.

## Certificates

```bash
kurrent cert keygen alice --out ./certs
kurrent cert issue alice --csr ./certs/alice.csr --days 365
kurrent cert list
kurrent cert revoke alice --serial <hex>
kurrent cert components
kurrent cert revoke-component 3f2a9c1d8b7e
```

The private key is generated locally and never uploaded; only the CSR is submitted. `issue` requires the CN to be registered in the `users` table in `<state>/control-plane/state/kurrent.db`. Revocation re-signs the CRL, reloads nginx, and invalidates sessions bound to that certificate. Revoking a component also deletes that node's bootstrap tokens; recovery means issuing a new token and rerunning `join`.

## NVMe-oF credentials

The control plane issues a DHHC-1 key automatically when an nvmet system disk is created. The commands below are for explicit rotation and revocation:

```bash
kurrent workers credential show 0a1b2c3d4e5f
kurrent workers credential set 0a1b2c3d4e5f --generate
kurrent workers credential set 0a1b2c3d4e5f --secret-file /secure/dhhc1.key
kurrent workers credential revoke 0a1b2c3d4e5f
```

`--generate` asks the control plane to generate and set a new key (the management API must be reachable) without printing plaintext; an existing key is passed via `--secret-file` (mode 0600) or `--secret-stdin`, never as plaintext `--secret` on the command line. `set` reports per-Agent delivery status; the reconciliation thread retries failed deliveries. After revocation, the device's next boot is refused and established data-plane connections are dropped.

## Storage-Node NVMe-oF Resources

`kurrent agents nvmeof` manages volumes, ports, subsystems, namespaces, hosts, grants, and port links on nvmet nodes, and reads desired and actual state plus operation records. System-owned resources are read-only; recovery uses `retry` and `kick`.

```bash
kurrent agents nvmeof show <agent-id> [-o table|json]
kurrent agents nvmeof retry <agent-id>
kurrent agents nvmeof volumes create <agent-id> --name NAME (--size SIZE | --master MASTER)
kurrent agents nvmeof volumes delete <agent-id> <name>
kurrent agents nvmeof ports create <agent-id> --port-id ID --trsvcid PORT [--traddr ADDR] [--adrfam ipv4|ipv6]
kurrent agents nvmeof ports delete <agent-id> <port-id>
kurrent agents nvmeof subsystems create <agent-id> <nqn>
kurrent agents nvmeof subsystems delete <agent-id> <nqn>
kurrent agents nvmeof subsystems kick <agent-id> <nqn>
kurrent agents nvmeof namespaces create <agent-id> <nqn> --nsid N --volume VOLUME
kurrent agents nvmeof namespaces delete <agent-id> <nqn> <nsid>
kurrent agents nvmeof hosts create <agent-id> --hostnqn NQN [--credential-source local|worker:ID] (--secret-file FILE | --secret-stdin | --generate [local only])
kurrent agents nvmeof hosts set-credential <agent-id> <hostnqn> (--secret-file FILE | --secret-stdin | --generate)
kurrent agents nvmeof hosts delete <agent-id> <hostnqn>
kurrent agents nvmeof grants add <agent-id> <nqn> <hostnqn>
kurrent agents nvmeof grants remove <agent-id> <nqn> <hostnqn>
kurrent agents nvmeof port-links add <agent-id> <port-id> <nqn>
kurrent agents nvmeof port-links remove <agent-id> <port-id> <nqn>
kurrent agents nvmeof adopt <agent-id> <kind> <id> [--credential-source local|worker:ID] [--secret-file FILE | --secret-stdin]
kurrent agents nvmeof discard <agent-id> <kind> <id>
kurrent agents nvmeof operations <agent-id> [--operation-id ID] [--resource-kind KIND] [--resource-id ID]
                                [--actor ACTOR] [--status STATUS] [--op OP] [--since N] [--limit N]
                                [--order asc|desc] [-o table|json]
```

Host secrets are never accepted as command-line plaintext; use `--secret-file`, `--secret-stdin`, or `--generate` (generated by the control plane; the API must be reachable and only supported with `--credential-source local`). Write commands print `operation_id`, convergence status, and failure reasons; `failed` or `partial` exits with code 1 while desired state is retained for control-plane reconciliation; `skipped` succeeds without changes. Unmanaged node objects appear as `foreign` and can be adopted or discarded.

## Devices

```bash
kurrent devices set-mac 00:0c:29:b9:8b:2d 00:0c:29:b9:8b:2e
```

Moves the device record to a new MAC after a NIC replacement: the TPM identity, binding and attestation baseline stay with the record, and a bound device's DHCP projection is rewritten. Equal MACs and missing arguments are usage errors (exit code 2, no request sent).

## Output and exit codes

| Item | Convention |
| --- | --- |
| Default output | Table |
| `-o json` | Raw JSON for jq pipelines |
| Empty fields | Shown as `—` |
| Success/help | Exit code 0 |
| Runtime failure | Exit code 1, error on stderr |
| Usage error | Exit code 2, command usage printed |

Positional arguments can be mixed freely with `--key value`, `--key=value`, and `--flag`. Every command supports `-h`/`--help`; unknown flags, missing values, duplicate flags, and extra positional arguments are usage errors.

## Common errors

| Symptom | Triage |
| --- | --- |
| `No management credentials found` | Run `kurrent init` first; or run `credentials install` to refresh the snapshot; or pass `--server` + `--token` |
| mTLS certificate error | Credential file does not match the server; rerun `kurrent init` or `credentials install` |
| `config validate` fails | Fix the declaration per the error; unknown fields are rejected |
| `init` reports a foreign state-root owner | Run the suggested `sudo chown -R "$(id -u):$(id -g)" <path>`; do not rerun as root |
| `init` reports legacy state | Confirm the migration, then rerun with `--adopt-state` |
| `init` reports bad CA master-key mode or length | The master key must be 32 bytes, mode 0400/0600, and outside the state root; do not regenerate it for an existing state root; follow the `host check` hint or restore it from backup |
| Control-plane `/healthz` returns 503 and logs report a CA master-key/key error | Check `KURRENT_CA_MASTER_KEY_FILE` and the read-only mount; a missing or wrong master key cannot decrypt CA keys — restore it from backup or reset the state root and rerun `kurrent init` |
| `join` stops at host preflight | Run `kurrent host check --role storage` first, then `host-prepare.sh` as instructed |
| `join` reports a missing controller trust anchor | Supply the controller `server.crt` with `--cp-ca` (see the split-host step in deployment) |
| Token invalid or expired | Run `token create` again; confirm `--agent-id` matches `<state>/storager/state/agent.id` |

## What's next

- [Deployment](../setup/deployment.md)
- [Daily Operations](../tasks/operations.md)
- [Configuration Reference](./configuration.md)
- [API Reference](./api/index.md)
