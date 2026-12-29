// CLI 帮助文本与 help 主题索引。
// 每个叶子命令都有自己的 usage（由 mustParse 在 --help/用法错误时输出）；
// 命令组输出简短索引；hexchora help <group> [verb] 打印同一份文本。
// 帮助文本统一用英文；运行时错误与业务输出仍按项目语言约定。
package command

import (
	"fmt"
	"hexchora/cli/internal/cli"
	"strings"
)

const usageText = `hexchora - Hexchora control-plane CLI

Usage:
  hexchora [--credentials PATH] [--server URL] [--token T] <group> <verb> [args]
  hexchora help [group [verb]]

Global options (must precede the command group; defaults come from
HEXCHORA_CREDENTIALS / HEXCHORA_CP_URL / HEXCHORA_CP_TOKEN):
  --credentials  Management credential file (admin client certificate over 443 mTLS;
                 auto-discovered from the deployment record, then
                 control_plane/state/admin.conf, then next to the executable, then
                 ~/.hexchora/admin.conf)
  --server       Control-plane API root (overrides the server in the credential file;
                 required with --token when no management credential is found)
  --token        Management token (from hexchora token create --usage admin)

Commands:
  agents list [--no-live] [-o table|json]     List agents (with a live reachability probe)
  agents get <id>                             Show one agent
  agents add <id> --base-url URL [--role disk,cd] [--storager-ip IP] [--tags a,b] [--remark TEXT] [--disabled]
                                              <id> is the machine identity (12 lowercase hex
                                              characters); use --remark for a descriptive name
  agents edit <id> --base-url URL [...]       Replace an agent record (same flags as add;
                                              omitted --remark/--tags clear those fields)
  agents remove <id>                          Delete the agent record (including master tags)
  agents probe --base-url URL [--agent-id ID] Probe agent capabilities without persisting them
  agents nvmeof <verb> ...                    Manage NVMe-oF resources on a storage node
                                              (show/retry/volumes/ports/subsystems/namespaces/
                                              hosts/grants/port-links/adopt/discard/operations)
  token create [--usage bootstrap|admin] [--agent-id ID] [--cp-url URL]
               [--uses N] [--scope admin,readonly,enroll] [--ttl 24h]
                                              Issue a credential.
                                              bootstrap (default): --agent-id (12 lowercase hex
                                              characters; omit it and the control plane allocates
                                              a new identity; join never generates one),
                                              --cp-url, --uses
                                              (1..1000, bounded by the control-plane
                                              bootstrapTokenMaxUses setting); nicknames belong
                                              to the control-plane ledger.
                                              admin: --scope (admin/readonly/enroll), --ttl
                                              (default 24h; bounded by tokenMaxTtlHours,
                                              default 720h)
  token list [-o table|json]                  List unexpired tokens (plaintext is not returned)
  token revoke <token_id>                     Revoke a token: deleting the record invalidates it
  sessions list [-o table|json]               Management session ledger (admin; session_id = sha256(jti))
  sessions revoke <session_id>                Revoke one session; the next request fails with 401
  sessions revoke-all                         Sign out all sessions (clear the ledger, bump epoch)
  cert keygen <cn> [--out DIR] [--force]      Generate an RSA key and CSR locally (the key never
                                              leaves the host)
  cert issue <cn> --csr FILE [--days N] [--out DIR] [--force]
                                              Submit a CSR to the users CA and write <DIR>/<cn>.crt
  cert list [-o table|json]                   List certificates issued by the users CA (revoked and
                                              expired included)
  cert revoke <cn> [--serial HEX] [--reason REASON]
  cert components [-o table|json]             List nodes-domain certificates for agents and nvmet-host
  cert revoke-component <agent_id> [--serial HEX] [--reason REASON]
                                              Revoke a component certificate (--serial selects one):
                                              re-sign the CRL, reload nginx and drop sessions; the
                                              next TLS handshake is rejected
  credentials install | show | remove         User-level management credential snapshot: install
                                              copies admin.conf and its certificates to ~/.hexchora
                                              (re-run after rotation); show reports the active
                                              credential and snapshot status; remove deletes the
                                              snapshot (repository credentials are untouched)
  config print init-defaults|node-defaults    Print a declaration template (redirect to
                                              control_plane/hexchora.yaml or storager/hexchora.yaml)
  config validate [--node] [--config PATH] [--dir REPO]
  config show     [--node] [--config PATH] [--dir REPO]
                                              Validate against the runtime schema inside the
                                              component image / print the effective declaration
                                              with defaults injected; --node or
                                              kind=NodeConfiguration selects the node declaration
  config status                               Runtime declaration, configHash, dnsmasq.conf and
                                              server-certificate drift (via the management API)
  init [--config PATH] [--dir PATH] [--state-dir PATH] [--system]
       [--allow-home-state] [--adopt-state]
                                              Initialize the control plane: preflight, validate
                                              the declaration, converge services, install the
                                              bootstrapped management credential and verify it
                                              with mTLS; rolls back the previous declaration on
                                              health failure
  join <cp-url> [--agent-id ID] [--config PATH] [--token T] [--dir PATH]
       [--state-dir PATH] [--cp-ca PATH] [--storager-ip IP] [--adopt-state]
                                              Join a node: generate the declaration when missing
                                              or merge into the existing one and sync the address;
                                              validate inside the agent image before writing, then
                                              converge and start the agent (idempotent)
  deployment show [-o yaml|env] [--state-dir]   Show the deployment record, repo/state roots and
                                              the compose environment for manual runs
  reset [--role control|storage|all] [--dry-run] [--purge [--backup PATH]]
       [--force] [--dir REPO] [--state-dir PATH]
                                              Tear down the deployment; keeps system disks and
                                              state unless --purge
  host check [--role control|storage|all] [--dir REPO] [-o text|json] [--strict]
                                              Read-only host baseline (listeners, Docker exposure,
                                              firewall, credential modes, nvmet prerequisites);
                                              exit 1 on FAIL (or SKIP with --strict)
  workers list [-o table|json]                Worker ledger (read-only)
  workers get <id>                            Worker details (JSON)
  workers credential show <id> [-o table|json] Show the NVMe-oF authentication key and push status
  workers credential set <id> (--secret-file PATH | --secret-stdin | --generate)
                                              Rotate the authentication key (no plaintext in argv;
                                              --generate asks the control plane to generate and set
                                              a new key; the API must be reachable)
  workers credential revoke <id>              Revoke the authentication key (the next boot is
                                              refused; failed pushes are retried by reconciliation)
  devices set-mac <old> <new>                 Change a device MAC (NIC replacement): the TPM
                                              identity, binding and attestation baseline move with
                                              the record and a bound device's DHCP projection is
                                              rewritten
  ops list [--limit N] [-o table|json]        Operation audit log (read-only)
  version                                     Print the version (injected via -ldflags, e.g. v0.3.0)

All commands support -h/--help. Unknown flags, missing values, repeated flags and
unexpected positional arguments are usage errors.
Exit codes: 0 success/help; 1 runtime failure; 2 usage error.
When a value starts with a dash, use --key=value or end flag parsing with --.
`

const helpUsage = `Usage:
  hexchora help                    Show the command overview
  hexchora help <group>            Show group help
  hexchora help <group> <verb>     Show help for one command

Example: hexchora help token create
`

const agentsGroupUsage = `Usage:
  hexchora agents list [--no-live] [-o table|json]
  hexchora agents get <id>
  hexchora agents add <id> --base-url URL [--role disk,cd] [--storager-ip IP] [--tags a,b] [--remark TEXT] [--disabled]
  hexchora agents edit <id> --base-url URL [--role disk,cd] [--storager-ip IP] [--tags a,b] [--remark TEXT] [--disabled]
  hexchora agents remove <id>
  hexchora agents probe --base-url URL [--agent-id ID]
  hexchora agents nvmeof <verb> ...            Manage NVMe-oF resources on a storage node

  <id> is the machine identity: 12 lowercase hex characters; use --remark for a
  descriptive name. edit fully replaces the record: omitted --remark / --tags
  clear those fields.
`

const agentsListUsage = `Usage: hexchora agents list [--no-live] [-o table|json]

  --no-live        Skip the live reachability probe
  -o, --output     Output format: table (default) | json
`

const agentsGetUsage = `Usage: hexchora agents get <id>

  <id> is the machine identity: 12 lowercase hex characters.
`

const agentsAddUsage = `Usage: hexchora agents add <id> --base-url URL [--role disk,cd] [--storager-ip IP] [--tags a,b] [--remark TEXT] [--disabled]

  <id> is the machine identity: 12 lowercase hex characters; use --remark for a
  descriptive name.
  --base-url       Agent address reachable from the control plane (http(s)://, required)
  --role           Role set: disk,cd (default disk)
  --storager-ip    Data-plane address (IP; defaults to the base_url host)
  --tags           Comma-separated tags
  --remark         Human-readable remark (the only place for a descriptive name)
  --disabled       Disable the agent (drain semantics; enabled by default)
`

const agentsEditUsage = `Usage: hexchora agents edit <id> --base-url URL [--role disk,cd] [--storager-ip IP] [--tags a,b] [--remark TEXT] [--disabled]

  Full replacement: omitted --remark / --tags clear those fields.
  <id> is the machine identity: 12 lowercase hex characters.
`

const agentsRemoveUsage = `Usage: hexchora agents remove <id>

  Deletes the registration and master tags; certificates and disk files on the
  node are untouched.
`

const agentsProbeUsage = `Usage: hexchora agents probe --base-url URL [--agent-id ID]

  --base-url   Agent address to probe (http(s)://, required)
  --agent-id   Optional: registered node identity (12 lowercase hex characters)
               whose token should be reused
`

const tokenGroupUsage = `Usage:
  hexchora token create [--usage bootstrap|admin] [flags]
  hexchora token list [-o table|json]
  hexchora token revoke <token_id>

  bootstrap accepts only --agent-id / --cp-url / --uses;
  admin accepts only --scope / --ttl. The two sets cannot be mixed.
`

const tokenCreateUsage = `Usage: hexchora token create [--usage bootstrap|admin] [flags]

  bootstrap (default):
    --agent-id ID      Existing node identity to bind (12 lowercase hex).
                       Omit it and the control plane allocates a new one;
                       the response returns the id used in the join command
    --cp-url URL       Control-plane entry written into the join command
                       (http(s)://; a mistakenly pasted /api/cp suffix is removed)
    --storager-ip IP   Storage-node data-plane address (bare IPv4/IPv6) included
                       in the printed join command; required by join when it
                       generates a new nvmet declaration
    --uses N           Maximum uses, 1..1000 and not above the control-plane
                       bootstrapTokenMaxUses setting (default 100; single use by
                       default)
  admin:
    --scope LIST       Comma-separated scopes: admin,readonly,enroll (default admin)
    --ttl DURATION     Lifetime (default 24h; capped by the control-plane
                       tokenMaxTtlHours setting, default 720h)
`

const tokenListUsage = `Usage: hexchora token list [-o table|json]

  Lists the ledger only; plaintext is never returned.
`

const tokenRevokeUsage = `Usage: hexchora token revoke <token_id>

  token_id is the 6-character prefix shown at issuance (see hexchora token list).
`

const sessionsGroupUsage = `Usage:
  hexchora sessions list [-o table|json]
  hexchora sessions revoke <session_id>
  hexchora sessions revoke-all
`

const sessionsListUsage = `Usage: hexchora sessions list [-o table|json]

  Lists unexpired sessions; session_id = sha256(jti).
`

const sessionsRevokeUsage = `Usage: hexchora sessions revoke <session_id>

  Deletes the registration; the next request fails with 401.
`

const sessionsRevokeAllUsage = `Usage: hexchora sessions revoke-all

  Clears every registration and bumps the epoch; replayed old cookies fail too.
`

const certGroupUsage = `Usage:
  hexchora cert keygen <cn> [--out DIR] [--force]
  hexchora cert issue <cn> --csr FILE [--days N] [--out DIR] [--force]
  hexchora cert list [-o table|json]
  hexchora cert revoke <cn> [--serial HEX] [--reason REASON]
  hexchora cert components [-o table|json]
  hexchora cert revoke-component <agent_id> [--serial HEX] [--reason REASON]

  keygen creates the private key and CSR locally (the key is never uploaded);
  issue submits the CSR to the users CA.
`

const certKeygenUsage = `Usage: hexchora cert keygen <cn> [--out DIR] [--force]

  --out     Output directory (default .); writes <DIR>/<cn>.key (0600) and <cn>.csr
  --force   Overwrite an existing key/CSR (the old private key cannot be recovered)
`

const certIssueUsage = `Usage: hexchora cert issue <cn> --csr FILE [--days N] [--out DIR] [--force]

  --csr     Local CSR file (required; run cert keygen first)
  --days    Certificate lifetime in days (>0; defaults to the control-plane policy)
  --out     Certificate output directory (default .); writes <DIR>/<cn>.crt
  --force   Overwrite an existing certificate file
`

const certListUsage = `Usage: hexchora cert list [-o table|json]

  Lists certificates issued by the users CA (revoked and expired included).
`

const certRevokeUsage = `Usage: hexchora cert revoke <cn> [--serial HEX] [--reason REASON]

  --serial   Revoke only the given serial (hex, optional 0x prefix); when omitted,
             revoke every unrevoked certificate for the CN
  --reason   unspecified (default) | key_compromise | superseded | cessation_of_operation
`

const certComponentsUsage = `Usage: hexchora cert components [-o table|json]

  Lists nodes-domain certificates for agents and nvmet-host (revoked and expired
  included).
`

const certRevokeComponentUsage = `Usage: hexchora cert revoke-component <agent_id> [--serial HEX] [--reason REASON]

  <agent_id> is 12 lowercase hex characters; --serial targets a single certificate
  (hex, optional 0x prefix).
  --reason   unspecified (default) | key_compromise | superseded | cessation_of_operation
`

const credentialsGroupUsage = `Usage:
  hexchora credentials install    Install management credentials into ~/.hexchora (self-contained snapshot)
  hexchora credentials show       Show the active credential and the user-level snapshot
  hexchora credentials remove     Delete the user-level snapshot (repository credentials are untouched)
`

const credentialsInstallUsage = `Usage: hexchora credentials install

  Copies the discovered management credential (admin.conf and its certificates)
  into ~/.hexchora; re-run after credential rotation.
`

const credentialsShowUsage = `Usage: hexchora credentials show

  Prints the active credential path, server and certificate file availability.
`

const credentialsRemoveUsage = `Usage: hexchora credentials remove

  Deletes only the user-level snapshot; repository credentials and issued tokens
  are unaffected.
`

const configGroupUsage = `Usage:
  hexchora config print init-defaults|node-defaults
  hexchora config validate [--node] [--config PATH] [--dir REPO]
  hexchora config show     [--node] [--config PATH] [--dir REPO]
  hexchora config status
`

const configPrintUsage = `Usage: hexchora config print init-defaults|node-defaults

  Prints a declaration template (redirect to control_plane/hexchora.yaml or
  storager/hexchora.yaml, then edit it).
`

const configInspectUsage = `Usage: hexchora config validate [--node] [--config PATH] [--dir REPO]
       hexchora config show     [--node] [--config PATH] [--dir REPO]

  --node          Validate as a node declaration (auto-detected when
                  kind=NodeConfiguration)
  --config PATH   Candidate declaration file (default depends on --node)
  --dir REPO      Repository root (default: discovered upward from the cwd)
`

const configStatusUsage = `Usage: hexchora config status

  Reads the runtime state: loaded declaration, configHash, dnsmasq.conf and
  server-certificate drift.
`

const initUsage = `Usage: hexchora init [--config PATH] [--dir PATH] [--state-dir PATH] [--system]
                    [--allow-home-state] [--adopt-state]

  --config       Control-plane declaration file (default <dir>/hexchora.yaml)
  --dir          Checkout root or control_plane directory (default: deployment
                 record, then discovered from the cwd)
  --state-dir    State root outside the repository (default: HEXCHORA_STATE_DIR,
                 then /var/lib/hexchora for root; non-root must pass this flag)
  --system       System deployment: use /var/lib/hexchora and install the
                 declaration at /etc/hexchora/hexchora.yaml (requires root)
  --allow-home-state
                 Allow a state root inside the user home directory (lab only)
  --adopt-state  Migrate the legacy in-repository runtime state into the state root

  First run is a transaction: it prepares the state root, starts the stack, waits
  for the one-shot management credential exchange, installs ~/.hexchora/admin.conf
  and verifies it with mTLS GET /whoami before reporting success.
`

const joinUsage = `Usage: hexchora join <cp-url> [--agent-id ID] [--config PATH] [--token T] [--dir PATH]
                   [--state-dir PATH] [--cp-ca PATH] [--storager-ip IP] [--adopt-state]

  <cp-url>       Control-plane HTTPS entry (already carried by the command printed
                 by token create; a mistakenly pasted /api/cp suffix is removed)
  --agent-id     Node identity (12 lowercase hex characters; required on the first
                 run, must match <state>/storager/state/agent.id on reruns)
  --config       Node declaration file (default <dir>/hexchora.yaml)
  --token        Bootstrap token (when omitted, the node bootstrap token file must exist)
  --dir          Checkout root or storager directory (required when running outside
                 the repository)
  --state-dir    Node state root outside the repository (default: HEXCHORA_STATE_DIR,
                 then /var/lib/hexchora for root; non-root must pass this flag)
  --cp-ca        Control-plane trust anchor (default: this host's control-plane
                 state/certs/server.crt, then the existing node copy)
  --storager-ip  Data-plane IP address written to spec.agent.storagerIp (required
                 for the nvmet backend when the declaration has no value)
  --adopt-state  Migrate the legacy in-repository node state into the state root
`

const deploymentGroupUsage = `Usage:
  hexchora deployment show [-o yaml|env] [--state-dir PATH]
                                              Show the deployment record and effective paths
`

const deploymentShowUsage = `Usage: hexchora deployment show [-o yaml|env] [--state-dir PATH]

  --state-dir  State root holding deployment.yaml (default: HEXCHORA_STATE_DIR, then /var/lib/hexchora)
  -o yaml   Deployment record (default)
  -o env    Shell exports for manual docker compose (state roots, CP CA, disk directory)
`

const resetUsage = `Usage: hexchora reset [--role control|storage|all] [--dry-run]
       [--purge [--backup PATH]] [--force]
       [--dir REPO] [--state-dir PATH]

  Removes the deployment in order: Worker targets (fencing/credentials),
  agent registration, compose projects, then state. System disks and the state
  root are kept unless --purge is given. Steps that fail are reported and the
  remaining layers still run; the command exits 1 if any step failed.

  --role          control, storage, or all (default all); control leaves Worker
                  and agent entries in place
  --dry-run       Print the plan; no control-plane writes or local changes
  --purge         Delete the Worker system disks of removed workers (master
                  images are never deleted) and remove control-plane/storage
                  state roots plus the user-level credential snapshot (~/.hexchora)
  --backup PATH   Archive the state root to PATH before purging; a directory
                  receives a timestamped tarball. Requires --purge
  --force         Proceed when the control-plane ledger is not empty, or when
                  the control plane is unreachable but local state exists
  --dir           Checkout root or control_plane directory (default: deployment record)
  --state-dir     State root holding deployment.yaml (default: HEXCHORA_STATE_DIR, then /var/lib/hexchora)
`

const workersGroupUsage = `Usage:
  hexchora workers list [-o table|json]
  hexchora workers get <id>
  hexchora workers credential show <id> [-o table|json]
  hexchora workers credential set <id> (--secret-file PATH | --secret-stdin | --generate)
  hexchora workers credential revoke <id>
`

const workersListUsage = `Usage: hexchora workers list [-o table|json]

  Lists the worker ledger.
`

const workersGetUsage = `Usage: hexchora workers get <id>

  Prints worker details (JSON).
`

const workersCredentialGroupUsage = `Usage:
  hexchora workers credential show <id> [-o table|json]
  hexchora workers credential set <id> (--secret-file PATH | --secret-stdin | --generate)
  hexchora workers credential revoke <id>

  set never accepts a plaintext key on the command line (it would leak into the
  process list and shell history); use --secret-file (0600 recommended) or
  --secret-stdin instead.
`

const workersCredentialShowUsage = `Usage: hexchora workers credential show <id> [-o table|json]

  Shows whether the authentication key exists and its per-agent push status.
`

const workersCredentialSetUsage = `Usage: hexchora workers credential set <id> (--secret-file PATH | --secret-stdin | --generate)

  --secret-file PATH   Read the DHHC-1 key from a file (group/other read
                       permission is rejected)
  --secret-stdin       Read the key from stdin (avoids argv leakage)
  --generate           Ask the control plane to generate and set a new key
                       (the API must be reachable; no plaintext is printed)

  Exactly one source is required.
`

const workersCredentialRevokeUsage = `Usage: hexchora workers credential revoke <id>

  Revokes the authentication key (the next boot is refused; failed pushes are
  retried by reconciliation).
`

const opsGroupUsage = `Usage:
  hexchora ops list [--limit N] [-o table|json]
`

const opsListUsage = `Usage: hexchora ops list [--limit N] [-o table|json]

  --limit   Number of entries (>0, default 50)
  -o        Output format: table (default) | json
`

const versionUsage = `Usage: hexchora version

  Prints the version.
`

const devicesGroupUsage = `Usage:
  hexchora devices set-mac <old> <new>
`

const devicesSetMacUsage = `Usage: hexchora devices set-mac <old> <new>

  Moves the device record to a new MAC after a NIC replacement. The TPM identity,
  binding and attestation baseline move with the record; a bound device's DHCP
  projection is rewritten.
`

var helpTopics = map[string]string{
	"":                                   usageText,
	"help":                               helpUsage,
	"agents":                             agentsGroupUsage,
	"agents list":                        agentsListUsage,
	"agents get":                         agentsGetUsage,
	"agents add":                         agentsAddUsage,
	"agents edit":                        agentsEditUsage,
	"agents remove":                      agentsRemoveUsage,
	"agents probe":                       agentsProbeUsage,
	"agents nvmeof":                      nvmeofGroupUsage,
	"agents nvmeof show":                 nvmeofGroupUsage,
	"agents nvmeof retry":                nvmeofGroupUsage,
	"agents nvmeof adopt":                nvmeofGroupUsage,
	"agents nvmeof discard":              nvmeofGroupUsage,
	"agents nvmeof operations":           nvmeofGroupUsage,
	"agents nvmeof volumes create":       nvmeofGroupUsage,
	"agents nvmeof volumes delete":       nvmeofGroupUsage,
	"agents nvmeof ports create":         nvmeofGroupUsage,
	"agents nvmeof ports delete":         nvmeofGroupUsage,
	"agents nvmeof subsystems create":    nvmeofGroupUsage,
	"agents nvmeof subsystems delete":    nvmeofGroupUsage,
	"agents nvmeof subsystems kick":      nvmeofGroupUsage,
	"agents nvmeof namespaces create":    nvmeofGroupUsage,
	"agents nvmeof namespaces delete":    nvmeofGroupUsage,
	"agents nvmeof hosts create":         nvmeofGroupUsage,
	"agents nvmeof hosts set-credential": nvmeofGroupUsage,
	"agents nvmeof hosts delete":         nvmeofGroupUsage,
	"agents nvmeof grants add":           nvmeofGroupUsage,
	"agents nvmeof grants remove":        nvmeofGroupUsage,
	"agents nvmeof port-links add":       nvmeofGroupUsage,
	"agents nvmeof port-links remove":    nvmeofGroupUsage,
	"agents nvmeof volumes":              nvmeofGroupUsage,
	"agents nvmeof ports":                nvmeofGroupUsage,
	"agents nvmeof subsystems":           nvmeofGroupUsage,
	"agents nvmeof namespaces":           nvmeofGroupUsage,
	"agents nvmeof hosts":                nvmeofGroupUsage,
	"agents nvmeof grants":               nvmeofGroupUsage,
	"agents nvmeof port-links":           nvmeofGroupUsage,
	"token":                              tokenGroupUsage,
	"token create":                       tokenCreateUsage,
	"token list":                         tokenListUsage,
	"token revoke":                       tokenRevokeUsage,
	"sessions":                           sessionsGroupUsage,
	"sessions list":                      sessionsListUsage,
	"sessions revoke":                    sessionsRevokeUsage,
	"sessions revoke-all":                sessionsRevokeAllUsage,
	"cert":                               certGroupUsage,
	"cert keygen":                        certKeygenUsage,
	"cert issue":                         certIssueUsage,
	"cert list":                          certListUsage,
	"cert revoke":                        certRevokeUsage,
	"cert components":                    certComponentsUsage,
	"cert revoke-component":              certRevokeComponentUsage,
	"credentials":                        credentialsGroupUsage,
	"credentials install":                credentialsInstallUsage,
	"credentials show":                   credentialsShowUsage,
	"credentials remove":                 credentialsRemoveUsage,
	"config":                             configGroupUsage,
	"config print":                       configPrintUsage,
	"config validate":                    configInspectUsage,
	"config show":                        configInspectUsage,
	"config status":                      configStatusUsage,
	"init":                               initUsage,
	"join":                               joinUsage,
	"deployment":                         deploymentGroupUsage,
	"deployment show":                    deploymentShowUsage,
	"reset":                              resetUsage,
	"host":                               hostGroupUsage,
	"host check":                         hostCheckUsage,
	"workers":                            workersGroupUsage,
	"devices":                            devicesGroupUsage,
	"devices set-mac":                    devicesSetMacUsage,
	"workers list":                       workersListUsage,
	"workers get":                        workersGetUsage,
	"workers credential":                 workersCredentialGroupUsage,
	"workers credential show":            workersCredentialShowUsage,
	"workers credential set":             workersCredentialSetUsage,
	"workers credential revoke":          workersCredentialRevokeUsage,
	"ops":                                opsGroupUsage,
	"ops list":                           opsListUsage,
	"version":                            versionUsage,
}

func helpCommand(args []string) {
	if len(args) == 0 {
		fmt.Print(usageText)
		return
	}
	if args[0] == "-h" || args[0] == "-help" || args[0] == "--help" {
		fmt.Print(helpUsage)
		return
	}
	topic := strings.Join(args, " ")
	if text, ok := helpTopics[topic]; ok {
		fmt.Print(text)
		return
	}
	cli.UsageError(usageText, fmt.Errorf("unknown help topic: %s", topic))
}

func isHelpArg(a string) bool {
	return a == "help" || a == "-h" || a == "-help" || a == "--help"
}

// groupHelp 处理命令组的空参数/help：无参数或 help 后无主题时打印组帮助；
// “<group> help <verb>”转到 hexchora help <group> <verb>。返回 true 表示已处理。
func groupHelp(group string, args []string, usage string) bool {
	if len(args) == 0 {
		fmt.Print(usage)
		return true
	}
	if strings.HasPrefix(args[0], "-") && !isHelpArg(args[0]) {
		raw := strings.TrimLeft(args[0], "-")
		name, _, _ := strings.Cut(raw, "=")
		if global, ok := globalFlagNames[name]; ok {
			cli.UsageError(usage, fmt.Errorf("global flag %s must precede the command group", global))
		}
		cli.UsageError(usage, fmt.Errorf("unknown flag %s (%s accepts only subcommands)", args[0], group))
	}
	if !isHelpArg(args[0]) {
		return false
	}
	if len(args) == 1 {
		fmt.Print(usage)
		return true
	}
	helpCommand(append([]string{group}, args[1:]...))
	return true
}
