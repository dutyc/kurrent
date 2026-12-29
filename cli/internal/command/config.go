// config 子命令：声明模板输出、全量校验/展示与运行态状态。
//
// 模板（print）用于起草；validate/show 在组件镜像内执行与运行时同一份 pydantic
// schema（python -m app.config_tool，stdin 传入候选文件），CLI 不维护第二套字段
// 白名单；status 经已认证的 GET /config 读取运行态生效声明与派生件漂移。
//
//	hexchora config print init-defaults > control_plane/hexchora.yaml
//	hexchora config print node-defaults  > storager/hexchora.yaml
//	hexchora config validate [--node] [--config PATH] [--dir REPO]
//	hexchora config show     [--node] [--config PATH] [--dir REPO]
//	hexchora config status
package command

import (
	"bytes"
	"encoding/json"
	"fmt"
	"hexchora/cli/internal/cli"
	"hexchora/cli/internal/cpapi"
	"hexchora/cli/internal/deploy"
	"os"
	"os/exec"
	"path/filepath"
	"strings"

	"gopkg.in/yaml.v3"
)

var (
	configPrintSpec   = cmdSpec{usage: configPrintUsage, minPos: 1, maxPos: 1, posNames: []string{"template"}}
	configInspectSpec = cmdSpec{
		usage: configInspectUsage,
		flags: []flagSpec{
			{name: "node", kind: flagBool},
			{name: "config", kind: flagString},
			{name: "dir", kind: flagString},
		},
		maxPos: 0,
	}
	configStatusSpec = cmdSpec{usage: configStatusUsage, maxPos: 0}
)

func cmdConfig(args []string) {
	if groupHelp("config", args, configGroupUsage) {
		return
	}
	switch args[0] {
	case "print":
		configPrint(args[1:])
	case "validate", "show":
		configInspectCmd(args[0], args[1:])
	case "status":
		configStatus(args[1:])
	default:
		cli.UsageError(configGroupUsage, fmt.Errorf("unknown config subcommand: %s", args[0]))
	}
}

func configPrint(args []string) {
	p, help := mustParse(args, configPrintSpec)
	if help {
		return
	}
	switch p.pos[0] {
	case "init-defaults":
		fmt.Print(cpDefaultsTemplate)
	case "node-defaults":
		fmt.Print(nodeDefaultsTemplate)
	default:
		cli.UsageError(configPrintUsage, fmt.Errorf("unknown template %q: supported values are init-defaults and node-defaults", p.pos[0]))
	}
}

func configInspectCmd(cmd string, args []string) {
	p, help := mustParse(args, configInspectSpec)
	if help {
		return
	}
	for _, flag := range []string{"config", "dir"} {
		if p.has(flag) && strings.TrimSpace(p.opt(flag, "")) == "" {
			cli.UsageError(configInspectUsage, fmt.Errorf("--%s must not be empty", flag))
		}
	}
	if err := configInspect(cmd, p); err != nil {
		cli.Fatal("%v", err)
	}
}

func configStatus(args []string) {
	if _, help := mustParse(args, configStatusSpec); help {
		return
	}
	printPrettyJSON(cpapi.Do("GET", "/config", nil))
}

func printPrettyJSON(data []byte) {
	var buf bytes.Buffer
	if err := json.Indent(&buf, data, "", "  "); err != nil {
		os.Stdout.Write(data)
		if len(data) == 0 || data[len(data)-1] != '\n' {
			fmt.Println()
		}
		return
	}
	fmt.Println(buf.String())
}

// configInspect validate/show 共用入口：解析候选声明 → 选定组件镜像 → 容器内校验/展示。
func configInspect(cmd string, p parsedArgs) error {
	root, err := deploy.ResolveRepoRoot(p.opt("dir", ""))
	if err != nil {
		return err
	}
	configFile, err := resolveConfigFile(root, p.opt("config", ""), p.bool("node"))
	if err != nil {
		return err
	}
	data, err := os.ReadFile(configFile)
	if err != nil {
		return fmt.Errorf("read %s: %w", configFile, err)
	}
	kind, err := configKind(data)
	if err != nil {
		return fmt.Errorf("%s: %w", configFile, err)
	}
	var composeDir, image, module, label, project string
	var buildEnv []string
	query, err := deploy.ResolveDeployment(root, "")
	if err != nil {
		if _, stateErr := deploy.ResolveStateRoot(""); stateErr != nil {
			// Read-only declaration validation only needs non-empty compose interpolation values.
			query = deploy.DeployQuery{
				RepoRoot: root,
				StateDir: filepath.Join(os.TempDir(), "hexchora-config-inspect"),
			}
		} else {
			return err
		}
	}
	switch kind {
	case "ControlPlaneConfiguration":
		composeDir = root
		image = "hexchora-control-plane"
		module = "app.core.config_tool"
		label = "control_plane/hexchora.yaml"
		project = query.Project()
		buildEnv = query.ComposeEnv()
	case "NodeConfiguration":
		backend := nodeValueFromYAML(data, "spec", "agent", "backend")
		sub := "nvmeof"
		if backend == "stgt" || backend == "lio" {
			sub = "iscsi"
		}
		composeDir = filepath.Join(root, "storager", sub)
		image = "storager-agent"
		module = "app.config_tool"
		label = "storager/hexchora.yaml"
		project = query.StorageProject()
		// compose 的 ${VAR:?} 在 build 阶段同样参与渲染；校验镜像不挂载这些路径，
		// 只需满足插值（真实值由 join 在启动容器时注入）。
		diskDir := strings.TrimSpace(nodeValueFromYAML(data, "spec", "agent", "diskDir"))
		if diskDir == "" {
			diskDir = root
		}
		buildEnv = query.NodeComposeEnv("validation", diskDir, query.Storager("validation").CPCA)
	default:
		return fmt.Errorf("%s: kind = %q (expected ControlPlaneConfiguration|NodeConfiguration)",
			configFile, kind)
	}

	fmt.Fprintf(os.Stderr, "==> hexchora config %s: building the %s validation image\n", cmd, image)
	if err := composeRunStderr(composeDir, project, buildEnv, "build", image); err != nil {
		return err
	}
	out, err := runConfigTool(image, module, cmd, data)
	if err != nil {
		return fmt.Errorf("%s validation failed (%s):\n%s", configFile, label, err)
	}
	if cmd == "show" {
		fmt.Print(out)
		return nil
	}
	fmt.Fprintf(os.Stderr, "%s: valid (%s)\n", configFile, strings.TrimSpace(out))
	return nil
}

// resolveConfigFile 候选声明路径：--config 优先；否则按 --node 取节点/控制面默认位，
// 默认位不存在时给出模板生成指引。
func resolveConfigFile(root, explicit string, node bool) (string, error) {
	if explicit != "" {
		if !filepath.IsAbs(explicit) {
			abs, err := filepath.Abs(explicit)
			if err != nil {
				return "", fmt.Errorf("resolve --config: %w", err)
			}
			return abs, nil
		}
		return explicit, nil
	}
	var path, template string
	if node {
		path = filepath.Join(root, "storager", "hexchora.yaml")
		template = "hexchora config print node-defaults > storager/hexchora.yaml"
	} else {
		path = filepath.Join(root, "control_plane", "hexchora.yaml")
		template = "hexchora config print init-defaults > control_plane/hexchora.yaml"
	}
	if _, err := os.Stat(path); err != nil {
		return "", fmt.Errorf("declaration file does not exist: %s\nGenerate a template first and edit it: %s", path, template)
	}
	return path, nil
}

// configKind 读取声明根 kind（不做完整校验——完整校验在组件镜像内完成）。
func configKind(data []byte) (string, error) {
	var root yaml.Node
	if err := yaml.Unmarshal(data, &root); err != nil {
		return "", fmt.Errorf("parse YAML: %w", err)
	}
	kind := nodeValue(&root, "kind")
	if kind == "" {
		return "", fmt.Errorf("missing kind (ControlPlaneConfiguration|NodeConfiguration)")
	}
	return kind, nil
}

// nodeValueFromYAML 解析 YAML 后取路径标量（缺失返回空串）。
func nodeValueFromYAML(data []byte, path ...string) string {
	var root yaml.Node
	if err := yaml.Unmarshal(data, &root); err != nil {
		return ""
	}
	return nodeValue(&root, path...)
}

// runConfigTool 在组件镜像内执行 config_tool：候选配置经 stdin 传入，不落临时文件，
// 不挂载宿主路径；--network none 保证校验过程无外部访问。
func runConfigTool(image, module, cmd string, configData []byte) (string, error) {
	args := []string{
		"run", "--rm", "-i", "--network", "none",
		"--entrypoint", "python", image,
		"-m", module, cmd,
	}
	command := exec.Command("docker", args...)
	command.Stdin = bytes.NewReader(configData)
	var stdout, stderr bytes.Buffer
	command.Stdout, command.Stderr = &stdout, &stderr
	if err := command.Run(); err != nil {
		msg := strings.TrimSpace(stderr.String())
		if msg == "" {
			msg = strings.TrimSpace(stdout.String())
		}
		if msg == "" {
			msg = err.Error()
		}
		return "", fmt.Errorf("%s", msg)
	}
	return stdout.String(), nil
}

// cpDefaultsTemplate 控制面声明模板（与 control_plane/hexchora.yaml.example 同源）。
const cpDefaultsTemplate = `# Control-plane declarative configuration: all business policy lives in this file.
# Container paths and container names belong to the deployment manifest (docker-compose.yml);
# runtime state (registration window, etc.) lives in state/settings.json and is not declarative.
# Runtime files are not committed: this template matches
# ` + "`" + `hexchora config print init-defaults` + "`" + `. Generate or copy it as hexchora.yaml, edit it,
# then run hexchora init to validate and start the control plane (.gitignore ignores hexchora.yaml).
apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: hexchora-cp
spec:
  # PXE deployment network declaration:
  # the control plane renders dnsmasq.conf from this block at startup (the YAML is authoritative;
  # the conf is derived). Do not edit dnsmasq.conf by hand.
  # interface is required; declare ipv4, ipv6, or both (at least one).
  networking:
    interface: enp3s0                  # Bind interface (dnsmasq interface= + bind-interfaces)
    ipv4:                              # DHCPv4 network on the declared interface
      subnet: 192.168.80.0/24          # Service subnet (CIDR; the netmask is derived)
      dhcpRange: 192.168.80.50,192.168.80.100   # DHCP pool start/end
      gateway: 192.168.80.2            # dhcp-option=3
      dns: 223.5.5.5                   # dhcp-option=6
    # ipv6:                            # DHCPv6 pool + router advertisements on the same interface
    #   subnet: fd00:80::/64           # IPv6 prefix (prefix length derived from the CIDR)
    #   dhcpRange: fd00:80::100,fd00:80::200   # DHCPv6 pool start/end
    #   dns: fd00:80::1                # DHCPv6 option6:dns-server
    #   bootServerIp: fd00:80::2       # Control-plane IPv6 address (added to the server certificate SAN)
  # Component PKI policy (three root CAs users/nodes/control, agent_id-bound bootstrap
  # tokens, and certificate rotation)
  pki:
    bootstrapTokenTtlMinutes: 60
    bootstrapTokenMaxTtlMinutes: 1440
    bootstrapTokenMaxUses: 100
    componentCertDays: 90
    renewThreshold: 0.2
    crlRefreshHours: 12
  # TOFU boot-chain server certificate (self-signed, generated idempotently at startup;
  # nginx mounts state/certs read-only)
  serverCert:
    # Empty san derives the effective SAN from networking (IPv4 default loopback/localhost
    # plus ipv6.bootServerIp when declared); set explicit IP:/DNS: entries to override.
    san: ""
    days: 3650
    # Re-issue when the declaration changes (default false: report drift only; re-issuing
    # changes the TOFU fingerprint)
    rotateOnChange: false
  # iPXE boot behavior
  boot:
    defaultArch: x86_64
    menuTimeoutMs: 5000
    autoBootTimeoutMs: 1
  # Management policy: session TTL, certificate lifetimes, automation token TTL cap
  auth:
    sessionTtlHours: 12
    adminCertDays: 365
    userCertDaysMax: 3650
    tokenTtlHours: 24
    tokenMaxTtlHours: 720
  # Device registration window limits (the window is opened briefly during deployment;
  # it cannot be configured as permanent)
  registration:
    windowMaxTtlMinutes: 60
    windowMaxDevices: 1000
  # DHHC-1 periodic rotation and push reconciliation (0 disables the corresponding background task)
  credentials:
    rotationHours: 24
    reconcileIntervalSeconds: 60
  # Storage agent call timeout (seconds)
  agentTimeoutSec: 10
`

// nodeDefaultsTemplate 节点声明模板（与 storager/hexchora.yaml.example 同源）。
const nodeDefaultsTemplate = `# Node declarative configuration
#
# Authoritative source: this template matches ` + "`" + `hexchora config print node-defaults` + "`" + `.
# Generate or copy it as storager/hexchora.yaml, then edit it (hexchora.yaml is not committed).
# hexchora join <cp-url> --token <token> --agent-id <id> validates it and converges the agent
# (the address and node id are carried by the printed command; join generates hexchora.yaml
# when missing). The agent and nvmet-host containers mount the same file
# (/etc/hexchora/hexchora.yaml, read-only) and each loads its own spec subtree.
#
# Layering: this file declares node-level business configuration (data-plane parameters) only.
# - Container paths (pki/cp-ca/logs/cache/disk mounts) and listen/internal addresses belong
#   to the deployment manifest (docker-compose.yml); the application fixes mount targets in constants.
# - Node identity is node state, not declaration: <state>/storager/state/agent.id holds the
#   12 lowercase hex agent_id (written once by join from --agent-id, printed by hexchora token create).
# - The nickname is owned by the control-plane ledger (agents.yml); edit it in the WebUI or CLI.
# - Bootstrap credentials live in separate files under <state>/storager/bootstrap/: agent.token (bound to the
#   node identity; written by join, single-use, 60 minutes) and nvmet-host.token (derived by the
#   control plane when an agent enrolls with backend=nvmet and returned in the response; bound to
#   agent_id, without knowing the backend in advance).
# - diskDir = host storage path (declaration; join passes it to compose as the HEXCHORA_DISK_DIR
#   interpolation variable for the mount source; no .env file is written).
#
# Validation semantics (pydantic v2): unknown fields are rejected (extra="forbid"), missing
# required fields fail, defaults are injected, and path/NQN semantics are validated.
# hexchora join and hexchora config validate use the same schema inside the agent image before
# writing, so configuration errors do not wait for container startup.
# The container path is fixed at /etc/hexchora/hexchora.yaml (HEXCHORA_CONFIG_FILE can override
# it for test injection).
apiVersion: hexchora.io/v1
kind: NodeConfiguration
spec:
  agent:
    # Data-plane backend (required): nvmet (preferred/default) | stgt | lio
    backend: nvmet
    # Data-plane IP address (required for backend nvmet; IPv4 or IPv6 literal without a
    # zone id, e.g. 192.168.1.10 or fd00:80::10; join writes --storager-ip here)
    storagerIp: fd00:80::10
    # Control-plane reachable address (enroll registers it as agents.yml base_url; hexchora join
    # derives https://<cp-host>:4840 by default, preserving IPv6 brackets; edit this key for
    # NAT and similar cases; the agent listens on port 4840 under host networking)
    # advertiseUrl: https://[fd00:80::10]:4840
    # Host storage path (required, absolute; join passes it to compose as the mount source)
    diskDir: /storager_img
    # Disk identifier namespace (required; NQN is authoritative; the iSCSI data-plane IQN is derived from it)
    # The control plane does not declare an NQN domain: both host NQN and disk NQN bases use
    # this field (reported through capabilities.base_nqn during enroll; the control plane
    # reassembles it from the disk NQN prefix)
    nqnBase: nqn.2026-12.com.hexchora
  controlPlane:
    # Control-plane API endpoint (the mTLS target for agent/nvmet-host enroll/renew; points at
    # the declared control-plane address; unrelated to the WebUI/nginx entry; hexchora join
    # <cp-url> syncs the command address into this key, so a pre-filled value is allowed but
    # the command wins; IPv6 hosts must be bracketed, e.g. https://[fd00:80::2])
    url: https://[fd00:80::2]
`
