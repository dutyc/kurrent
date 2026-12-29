// host.go：hexchora host 命令组（只读宿主基线检查）。
package command

import (
	"fmt"
	"hexchora/cli/internal/cli"
	"hexchora/cli/internal/deploy"
	"hexchora/cli/internal/hostcheck"
	"os"
	"path/filepath"
	"strings"
)

const hostGroupUsage = `Usage:
  hexchora host check [--role control|storage|all] [--dir REPO] [-o text|json] [--strict]

  Runs the read-only host baseline locally; it does not call the management API.
  Exit codes: 0 all checks pass, 1 FAIL (or SKIP with --strict), 2 usage error.
`

const hostCheckUsage = `Usage: hexchora host check [--role control|storage|all] [--dir REPO] [--state-dir PATH]
                       [-o text|json] [--strict]

  --role       Role to check (default: inferred from running compose services)
  --dir        Repository root (default: discovered from the working directory)
  --state-dir  State root to inspect (default: deployment record, then HEXCHORA_STATE_DIR)
  -o           Output format: text (default) or json
  --strict     Treat SKIP as a failure (for unattended checks)

  Read-only: no system state is modified. Storage checks (kernel modules, configfs,
  tlshd) are the same ones hexchora join preflights; complete them with
  storager/nvmeof/host-prepare.sh.
`

var hostCheckSpec = cmdSpec{
	usage: hostCheckUsage,
	flags: []flagSpec{
		{name: "role", kind: flagString},
		{name: "dir", kind: flagString},
		{name: "state-dir", kind: flagString},
		{name: "output", aliases: []string{"o"}, kind: flagString},
		{name: "strict", kind: flagBool},
	},
}

func cmdHost(args []string) {
	if groupHelp("host", args, hostGroupUsage) {
		return
	}
	switch args[0] {
	case "check":
		hostCheckCmd(args[1:])
	default:
		cli.UsageError(hostGroupUsage, fmt.Errorf("unknown host subcommand: %s", args[0]))
	}
}

func hostCheckCmd(args []string) {
	p, help := mustParse(args, hostCheckSpec)
	if help {
		return
	}
	root, err := deploy.ResolveRepoRoot(p.opt("dir", ""))
	if err != nil {
		cli.Fatal("%v", err)
	}
	env := buildHostCheckEnv(root, p.opt("state-dir", ""))

	var role hostcheck.HostRole
	if raw := p.opt("role", ""); raw != "" {
		role, err = hostcheck.ParseHostRole(raw)
		if err != nil {
			cli.UsageError(hostCheckUsage, err)
		}
	} else {
		role, err = hostcheck.InferHostRole(env)
		if err != nil {
			cli.Fatal("%v", err)
		}
	}

	format := p.opt("output", "text")
	if format != "text" && format != "json" {
		cli.UsageError(hostCheckUsage, fmt.Errorf("invalid output format %q (expected text|json)", format))
	}

	report := hostcheck.RunHostChecks(env, root, role)
	report.Strict = p.flags["strict"]
	if err := hostcheck.PrintHostReport(os.Stdout, report, format == "json"); err != nil {
		cli.Fatal("write report: %v", err)
	}
	if report.Blocks(report.Strict) {
		cli.Exit(1)
	}
}

func buildHostCheckEnv(root, stateDirFlag string) hostcheck.HostEnv {
	env := hostcheck.HostEnvPaths
	var q deploy.DeployQuery
	q, qerr := deploy.ResolveDeployment(root, stateDirFlag)
	stateRoot, stateErr := deploy.ResolveStateRoot(stateDirFlag)
	env.Deployment = q.Record
	env.ConfigFile = hostCheckConfigFile(q, qerr, stateErr, stateRoot, root, stateDirFlag)
	switch {
	case stateErr != nil:
		// No state root configured for a read-only check: skip deployment-specific checks.
		env.DeploymentChecked = false
		env.ControlStateDir = filepath.Join(root, "control_plane", "state")
		env.StateRoot = root
	case qerr != nil:
		env.DeploymentChecked = true
		env.DeploymentErr = qerr.Error()
		env.ControlStateDir = filepath.Join(root, "control_plane", "state")
		env.StateRoot = root
	case q.Record == nil && stateDirFlag == "" && strings.TrimSpace(os.Getenv("HEXCHORA_STATE_DIR")) == "":
		// 旧布局（无记录、未指定状态根）：按仓库内状态检查，并把“状态在仓库内”报为失败
		env.DeploymentChecked = true
		env.ControlStateDir = filepath.Join(root, "control_plane", "state")
		env.StateRoot = root
	default:
		env.DeploymentChecked = true
		env.ControlStateDir = q.ControlPlane().State
		env.StateRoot = q.StateDir
	}
	return env
}

// hostCheckConfigFile 按实际布局选声明路径：系统状态根（/var/lib/hexchora）用
// /etc/hexchora/hexchora.yaml；旧布局/无可用部署记录时读仓库内 control_plane/hexchora.yaml
// （HEXCHORA_CONFIG_FILE 覆盖）；新布局沿用部署记录解析。
func hostCheckConfigFile(q deploy.DeployQuery, qerr, stateErr error, stateRoot, root, stateDirFlag string) string {
	if override := strings.TrimSpace(os.Getenv("HEXCHORA_CONFIG_FILE")); override != "" {
		if abs, err := filepath.Abs(override); err == nil {
			return abs
		}
		return override
	}
	if stateErr == nil && filepath.Clean(stateRoot) == filepath.Clean(deploy.DefaultStateRoot) {
		return filepath.Join(deploy.SystemConfigDir, "hexchora.yaml")
	}
	switch {
	case stateErr != nil,
		qerr != nil,
		q.Record == nil && stateDirFlag == "" && strings.TrimSpace(os.Getenv("HEXCHORA_STATE_DIR")) == "":
		return filepath.Join(root, "control_plane", "hexchora.yaml")
	default:
		return q.ConfigFile()
	}
}
