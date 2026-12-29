// init 子命令：控制面初始化（配置即声明、CLI 即工具）。
//
// 首次部署是一个事务：预检（Docker/Compose、WebUI 构建产物、状态根属主）→
// 校验声明 → 准备仓库外的状态根 → 固定 compose 项目 → 等待控制面通过一次性
// 引导交换发布管理凭据 → 安装到 ~/.hexchora → mTLS 自检通过。任一步失败返回
// 非零；声明校验失败回滚声明，引导失败保留交换包并让重跑可续。
// 运行时状态不再放在仓库内：移动/改名仓库只改变代码位置，部署身份由部署记录
// （<state>/deployment.yaml）与固定项目名维持。
package command

import (
	"bytes"
	"fmt"
	"hexchora/cli/internal/cli"
	"hexchora/cli/internal/creds"
	"hexchora/cli/internal/deploy"
	"hexchora/cli/internal/fsx"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"
	"unicode"

	"gopkg.in/yaml.v3"
)

var initSpec = cmdSpec{
	usage: initUsage,
	flags: []flagSpec{
		{name: "config", kind: flagString},
		{name: "dir", kind: flagString},
		{name: "state-dir", kind: flagString},
		{name: "system", kind: flagBool},
		{name: "allow-home-state", kind: flagBool},
		{name: "adopt-state", kind: flagBool},
	},
	maxPos: 0,
}

func cmdInit(args []string) {
	p, help := mustParse(args, initSpec)
	if help {
		return
	}
	for _, flag := range []string{"dir", "config", "state-dir"} {
		if p.has(flag) && strings.TrimSpace(p.opt(flag, "")) == "" {
			cli.UsageError(initUsage, fmt.Errorf("--%s must not be empty", flag))
		}
	}
	dir, err := resolveControlPlaneDir(p.opt("dir", ""), p.opt("state-dir", ""))
	if err != nil {
		cli.Fatal("%v", err)
	}
	configFile := p.opt("config", filepath.Join(dir, "hexchora.yaml"))
	if !filepath.IsAbs(configFile) {
		if configFile, err = filepath.Abs(configFile); err != nil {
			cli.Fatal("resolve --config: %v", err)
		}
	}
	if err := initRun(initOpts{
		dir:        dir,
		configFile: configFile,
		stateDir:   p.opt("state-dir", ""),
		system:     p.bool("system"),
		allowHome:  p.bool("allow-home-state"),
		adoptState: p.bool("adopt-state"),
	}); err != nil {
		cli.Fatal("%v", err)
	}
}

type initOpts struct {
	dir        string        // control_plane 目录
	configFile string        // 控制面声明文件（缺省 <dir>/hexchora.yaml；其他路径 = 应用为控制面配置）
	stateDir   string        // 状态根（缺省：HEXCHORA_STATE_DIR ＞ /var/lib/hexchora；--system 要求 root）
	system     bool          // 系统部署：声明写入 /etc/hexchora/hexchora.yaml
	allowHome  bool          // 允许状态根位于用户主目录（一次性实验部署）
	adoptState bool          // 迁移仓库内旧布局
	healthWait time.Duration // 收敛时等待控制面 /healthz 的超时（0 = 默认 30s；测试注入缩短）
}

// resolveControlPlaneDir 定位 control_plane 目录：--dir 优先（也接受仓库根）；否则
// 部署记录指向的仓库；否则 cwd 下 control_plane/；cwd 已是 control_plane 时用 cwd。
func resolveControlPlaneDir(explicit, stateDir string) (string, error) {
	if explicit != "" {
		abs, err := filepath.Abs(explicit)
		if err != nil {
			return "", fmt.Errorf("resolve --dir: %w", err)
		}
		if fsx.IsDir(filepath.Join(abs, "control_plane")) {
			return filepath.Join(abs, "control_plane"), nil
		}
		return abs, nil
	}
	cwd, err := os.Getwd()
	if err != nil {
		return "", fmt.Errorf("get current directory: %w", err)
	}
	if fi, err := os.Stat(filepath.Join(cwd, "control_plane")); err == nil && fi.IsDir() {
		return filepath.Join(cwd, "control_plane"), nil
	}
	if fi, err := os.Stat(filepath.Join(cwd, "config")); err == nil && fi.IsDir() {
		return cwd, nil // 已位于 control_plane 内
	}
	if state, err := deploy.ResolveStateRoot(stateDir); err == nil {
		if rec, err := deploy.ReadDeploymentRecord(state); err == nil && rec != nil {
			if fsx.IsDir(filepath.Join(rec.RepoRoot, "control_plane")) {
				return filepath.Join(rec.RepoRoot, "control_plane"), nil
			}
		}
	}
	return "", fmt.Errorf("control_plane directory not found (run from the repository root or pass --dir)")
}

// initRun 校验声明并收敛启动控制面：预检 → 状态根准备 → 控制面镜像内按运行时
// schema 全量校验（写盘前）→ 应用声明 → 启动/重启 → 健康检查 → 引导凭据交换 →
// 安装凭据与 mTLS 自检 → dnsmasq 起服核验。声明变化失败时回滚旧文件并恢复上一份
// 声明的运行态；引导失败保留交换包，重跑可续。
func initRun(o initOpts) error {
	stateDir := o.stateDir
	if o.system {
		if os.Geteuid() != 0 {
			return fmt.Errorf("--system requires root (it uses %s and %s)", deploy.DefaultStateRoot, deploy.SystemConfigDir)
		}
		if flag := strings.TrimSpace(stateDir); flag != "" {
			abs, err := filepath.Abs(flag)
			if err != nil || filepath.Clean(abs) != deploy.DefaultStateRoot {
				return fmt.Errorf("--system uses the fixed state root %s; omit --state-dir", deploy.DefaultStateRoot)
			}
		}
		stateDir = deploy.DefaultStateRoot
	}
	q, err := deploy.ResolveDeployment(o.dir, stateDir)
	if err != nil {
		return err
	}
	if err := deploy.AssertStateRootPlacement(q.StateDir, o.allowHome); err != nil {
		return err
	}
	adopted, err := deploy.AdoptLegacyDeploymentRecord(q.StateDir)
	if err != nil {
		return err
	}
	if adopted {
		if q, err = deploy.ResolveDeployment(o.dir, stateDir); err != nil {
			return err
		}
	}
	target := q.ConfigFile()
	data, err := os.ReadFile(o.configFile)
	if err != nil {
		if os.IsNotExist(err) {
			return fmt.Errorf("control-plane declaration does not exist: %s\n"+
				"Generate a template first and edit it: hexchora config print init-defaults > %s", o.configFile, target)
		}
		return fmt.Errorf("read %s: %w", o.configFile, err)
	}
	if err := validateControlPlaneConfig(data, o.configFile); err != nil {
		return err
	}

	legacy := deploy.DetectLegacyControlPlaneState(q.RepoRoot)
	if err := deploy.PreflightControlPlane(q, legacy, o.adoptState); err != nil {
		return err
	}
	if err := rejectUnknownRunningDeployment(q, o.adoptState); err != nil {
		return err
	}

	masterKey, err := deploy.EnsureMasterKey(q)
	if err != nil {
		return err
	}
	fmt.Printf("==> hexchora init: CA master key ready at %s\n", masterKey)

	paths := q.ControlPlane()
	project := q.Project()
	env := q.ComposeEnv()

	fmt.Println("==> hexchora init: building the validation image (hexchora-control-plane)")
	if err := composeExec(q.RepoRoot, project, env, "build", "hexchora-control-plane"); err != nil {
		return fmt.Errorf("build control-plane image failed: %w", err)
	}
	out, err := runConfigTool("hexchora-control-plane", "app.core.config_tool", "validate", data)
	if err != nil {
		return fmt.Errorf("%s declaration validation failed (not applied):\n%s", o.configFile, err)
	}
	fmt.Printf("==> hexchora init: %s\n", strings.TrimSpace(out))

	previous, prevErr := os.ReadFile(target)
	hadPrevious := prevErr == nil
	changed := !hadPrevious || !bytes.Equal(previous, data)

	if o.configFile != target {
		if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
			return fmt.Errorf("create %s: %w", filepath.Dir(target), err)
		}
		if err := fsx.WriteFileAtomic(target, data, 0o644); err != nil {
			return fmt.Errorf("apply declaration to %s: %w", target, err)
		}
		fmt.Printf("==> hexchora init: applied %s -> %s\n", o.configFile, target)
	}

	// rollback 恢复上一份声明并尽力恢复运行态；无旧文件时保留候选供修正。
	rollback := func(reason error) error {
		notes := []string{}
		switch {
		case hadPrevious && changed:
			if err := fsx.WriteFileAtomic(target, previous, 0o644); err != nil {
				notes = append(notes, fmt.Sprintf("failed to roll back the previous declaration: %v", err))
				break
			}
			notes = append(notes, fmt.Sprintf("rolled back to the previous declaration (%s)", target))
			if err := composeExec(q.RepoRoot, project, env, "restart", "hexchora-control-plane"); err != nil {
				notes = append(notes, fmt.Sprintf("failed to restart the control plane after rollback: %v", err))
			} else if !waitControlPlaneHealthy(rollbackHealthWait) {
				notes = append(notes, "the control plane still fails the health check after rollback")
			}
			if err := composeExec(q.RepoRoot, project, env, "restart", "hexchora-dnsmasq"); err != nil {
				notes = append(notes, fmt.Sprintf("failed to restart dnsmasq after rollback: %v", err))
			}
		case hadPrevious:
			notes = append(notes, "the declaration did not change; no file rollback was needed")
		default:
			notes = append(notes, fmt.Sprintf("no previous declaration to roll back; %s was kept for correction", target))
		}
		return fmt.Errorf("%v\n%s", reason, strings.Join(notes, "\n"))
	}

	if o.adoptState && legacy.Present() {
		storagerDir := filepath.Join(q.RepoRoot, "storager")
		legacyStorage := deploy.DetectLegacyStorageState(storagerDir).Present()
		cpCommitted := deploy.ControlPlaneMigrationCommitted(q)
		storageCommitted := !legacyStorage || deploy.StorageMigrationCommitted(q)
		if !cpCommitted || !storageCommitted {
			fmt.Println("==> hexchora init: stopping the legacy stacks (state migration)")
			stopLegacyDeployment(q)
			fmt.Printf("==> hexchora init: migrating legacy state into %s\n", q.StateDir)
			if !cpCommitted {
				if err := deploy.MarkControlPlaneMigration(q); err != nil {
					return fmt.Errorf("mark control-plane migration: %w", err)
				}
				if err := deploy.AdoptControlPlaneState(q.RepoRoot, q); err != nil {
					return fmt.Errorf("migrate legacy state: %w", err)
				}
				if err := deploy.CommitControlPlaneMigration(q); err != nil {
					return fmt.Errorf("commit control-plane migration: %w", err)
				}
			}
			if legacyStorage && !storageCommitted {
				if err := deploy.MarkStorageMigration(q); err != nil {
					return fmt.Errorf("mark storage migration: %w", err)
				}
				if err := deploy.AdoptStorageState(storagerDir, q); err != nil {
					return fmt.Errorf("migrate legacy node state: %w", err)
				}
				if err := deploy.CommitStorageMigration(q); err != nil {
					return fmt.Errorf("commit storage migration: %w", err)
				}
			}
		}
	}
	if err := deploy.PrepareControlPlaneState(paths); err != nil {
		return fmt.Errorf("prepare the state root: %w", err)
	}
	if err := writeInitRecord(q, deploy.StatusBootstrapping); err != nil {
		return err
	}
	if err := creds.RequestBootstrapExchange(paths.Bootstrap); err != nil {
		return err
	}

	relocated := q.Record != nil && (q.Record.RepoRoot != q.RepoRoot || q.Record.StateDir != q.StateDir)
	upArgs := []string{"up", "-d"}
	if relocated || (o.adoptState && legacy.Present()) {
		upArgs = append(upArgs, "--force-recreate")
	}
	fmt.Printf("==> hexchora init: starting the control plane (docker compose -p %s up -d)\n", project)
	if err := composeExec(q.RepoRoot, project, env, upArgs...); err != nil {
		return rollback(err)
	}
	fmt.Println("==> hexchora init: restarting hexchora-control-plane (applying the declaration)")
	if err := composeExec(q.RepoRoot, project, env, "restart", "hexchora-control-plane"); err != nil {
		return rollback(err)
	}
	wait := o.healthWait
	if wait == 0 {
		wait = 30 * time.Second
	}
	fmt.Printf("==> hexchora init: waiting for the control-plane health check (%s)\n", wait)
	if !waitControlPlaneHealthy(wait) {
		logs := containerLogs("hexchora-control-plane", 40)
		return rollback(fmt.Errorf(
			"the control plane did not pass the health check within %s (declaration not applied)\nrecent logs:\n%s", wait, logs))
	}
	fmt.Println("==> hexchora init: waiting for the one-shot management credential exchange")
	if err := waitExchange(paths.Bootstrap, bootstrapExchangeTimeout); err != nil {
		logs := containerLogs("hexchora-control-plane", 40)
		return fmt.Errorf("%v\nrecent logs:\n%s", err, logs)
	}
	bundle, err := creds.ValidateExchangeBundle(paths.Bootstrap)
	if err != nil {
		return fmt.Errorf("the exchanged management credentials are unusable: %w", err)
	}
	if _, _, err := installCredentialsFrom(bundle.AdminConf, paths.AdminConf); err != nil {
		return fmt.Errorf("install management credentials: %w", err)
	}
	fmt.Println("==> hexchora init: verifying the installed credentials (mTLS GET /whoami)")
	if err := verifyInstalledCredentials(managementSelfTestTimeout); err != nil {
		return err
	}
	if err := creds.FinishBootstrapExchange(paths.Bootstrap); err != nil {
		return err
	}

	fmt.Println("==> hexchora init: restarting hexchora-dnsmasq (applying the rendered config)")
	if err := composeExec(q.RepoRoot, project, env, "restart", "hexchora-dnsmasq"); err != nil {
		return rollback(err)
	}
	if !waitContainerRunning("hexchora-dnsmasq", dnsmasqStartupWatch) {
		logs := containerLogs("hexchora-dnsmasq", 30)
		return rollback(fmt.Errorf(
			"dnsmasq did not stay running (dnsmasq.conf may be invalid)\nrecent logs:\n%s", logs))
	}

	if err := writeInitRecord(q, deploy.StatusReady); err != nil {
		return err
	}
	if o.adoptState && legacy.Present() {
		if storagerDir := filepath.Join(q.RepoRoot, "storager"); deploy.DetectLegacyStorageState(storagerDir).Present() {
			if err := deploy.RemoveLegacyStorageState(storagerDir); err != nil {
				return fmt.Errorf("deployment migrated, but removing the legacy node state failed: %w", err)
			}
		}
		if err := deploy.RemoveLegacyControlPlaneState(q.RepoRoot); err != nil {
			return fmt.Errorf("deployment migrated, but removing the legacy state failed: %w", err)
		}
		fmt.Println("==> hexchora init: legacy in-repository state removed")
	}
	if err := deploy.ClearControlPlaneMigration(q); err != nil {
		return fmt.Errorf("deployment migrated, but clearing the control-plane migration marker failed: %w", err)
	}
	if err := deploy.ClearStorageMigration(q); err != nil {
		return fmt.Errorf("deployment migrated, but clearing the storage migration marker failed: %w", err)
	}

	credentialsPath := fsx.UserCredentialsPath()
	if credentialsPath == "" {
		credentialsPath = "(home directory unavailable)"
	}
	fmt.Println("==> hexchora init: done. The control plane is running with the declaration:")
	fmt.Printf("    state root: %s (outside the repository; move the checkout freely)\n", q.StateDir)
	fmt.Printf("    deployment record: %s (compose project %s)\n", deploy.DeploymentRecordPath(q.StateDir), project)
	fmt.Printf("    management credentials: %s (mTLS; re-run hexchora init after rotation)\n", credentialsPath)
	fmt.Printf("    live server-side credential: %s\n", paths.AdminConf)
	fmt.Println("    WebUI: https://<host>/ (the only entry on 443); the management API listens only on a unix socket (no TCP port)")
	fmt.Println("    inspect: hexchora config status; next: hexchora token create or the WebUI Join Node action")
	fmt.Println("    manual compose: hexchora deployment show -o env")
	fmt.Println("    host baseline (read-only): sudo hexchora host check")
	return nil
}

var (
	bootstrapExchangeTimeout  = 90 * time.Second
	managementSelfTestTimeout = 30 * time.Second
	// 变量化供测试注入：真实交换/自检由专门用例覆盖。
	waitExchange      = creds.WaitBootstrapExchange
	verifyCredentials = creds.ManagementSelfTest
)

// verifyInstalledCredentials 用 ~/.hexchora 的安装副本做 mTLS 自检（不是交换包里的临时副本）。
func verifyInstalledCredentials(timeout time.Duration) error {
	cc := creds.LoadCredentialsFile(fsx.UserCredentialsPath())
	if cc == nil {
		return fmt.Errorf("the installed management credential is missing (%s)", fsx.UserCredentialsPath())
	}
	if err := verifyCredentials(cc.Server, cc.CAFile, cc.CertFile, cc.KeyFile, timeout); err != nil {
		return fmt.Errorf("%v\n  the credential snapshot is kept at %s; fix the control plane, then rerun hexchora init (the exchange is resumable)",
			err, fsx.UserCredentialsPath())
	}
	return nil
}

// writeInitRecord 写入/更新部署记录；storage 角色沿用已有记录（join 负责维护）。
func writeInitRecord(q deploy.DeployQuery, status string) error {
	rec := deploy.DeploymentRecord{
		Project:        q.Project(),
		StorageProject: q.StorageProject(),
		RepoRoot:       q.RepoRoot,
		StateDir:       q.StateDir,
		Roles:          deploy.DeploymentRoles{ControlPlane: true},
		Status:         status,
	}
	if q.Record != nil {
		rec.Roles.Storage = q.Record.Roles.Storage
	}
	return deploy.WriteDeploymentRecord(&rec)
}

// rejectUnknownRunningDeployment 无部署记录但已有同名容器时拒绝：旧部署必须先迁移，
// 否则 compose 会因固定 container_name 冲突而失败（且状态位置无人知晓）。
func rejectUnknownRunningDeployment(q deploy.DeployQuery, adopt bool) error {
	if adopt || q.Record != nil {
		return nil
	}
	out, err := exec.Command("docker", "ps", "-a", "--format", "{{.Names}}").Output()
	if err != nil {
		return nil // 预检已确认 docker 可用；这里失败按无容器处理
	}
	names := map[string]bool{}
	for _, line := range strings.Split(string(out), "\n") {
		names[strings.TrimSpace(line)] = true
	}
	var found []string
	for _, name := range []string{"hexchora-control-plane", "hexchora-dnsmasq", "hexchora-webui", "storager-agent", "hexchora-nvmet-host", "storager-iscsi"} {
		if names[name] {
			found = append(found, name)
		}
	}
	if len(found) > 0 {
		return fmt.Errorf("containers from an existing deployment are present (%s) but no deployment record exists;\n"+
			"rerun with --adopt-state to migrate the in-repository state, or remove them first if they are stale", strings.Join(found, ", "))
	}
	return nil
}

// stopLegacyDeployment 尽力停止旧项目（仓库 basename / nvmeof / iscsi）与新固定项目：
// 固定 container_name 下，旧容器不清掉就无法以新项目名重建。
func stopLegacyDeployment(q deploy.DeployQuery) {
	nodeEnv := q.NodeComposeEnv("unknown", q.RepoRoot, q.Storager("unknown").CPCA)
	projects := []struct {
		dir, project string
		env          []string
	}{
		{q.RepoRoot, deploy.NormalizeComposeProject(filepath.Base(q.RepoRoot)), q.ComposeEnv()},
		{filepath.Join(q.RepoRoot, "storager", "nvmeof"), "nvmeof", nodeEnv},
		{filepath.Join(q.RepoRoot, "storager", "iscsi"), "iscsi", nodeEnv},
		{q.RepoRoot, q.Project(), q.ComposeEnv()},
		{filepath.Join(q.RepoRoot, "storager", "nvmeof"), q.StorageProject(), nodeEnv},
		{filepath.Join(q.RepoRoot, "storager", "iscsi"), q.StorageProject(), nodeEnv},
	}
	seen := map[string]bool{}
	for _, p := range projects {
		key := p.dir + "|" + p.project
		if seen[key] {
			continue
		}
		seen[key] = true
		composeBestEffort(p.dir, p.project, p.env, "down", "--remove-orphans")
	}
}

// containerLogs 读取容器最近日志（失败返回提示文本，不阻断错误上报）。
func containerLogs(name string, tail int) string {
	out, err := exec.Command("docker", "logs", "--tail", strconv.Itoa(tail), name).CombinedOutput()
	if len(out) == 0 {
		return fmt.Sprintf("(cannot read %s logs: %v)", name, err)
	}
	return strings.TrimSpace(string(out))
}

// 起服/回滚观察窗（测试注入缩短，避免沙盒等待真实时间）。
var (
	dnsmasqStartupWatch = 2 * time.Second
	rollbackHealthWait  = 20 * time.Second
)

// waitContainerRunning 在 hold 窗口内持续确认容器处于 running：
// 进程读到非法配置会立即退出，短暂观察窗能把它判为失败。
func waitContainerRunning(name string, hold time.Duration) bool {
	deadline := time.Now().Add(hold)
	for {
		out, err := exec.Command("docker", "inspect", "--format", "{{.State.Running}}", name).Output()
		if err != nil || strings.TrimSpace(string(out)) != "true" {
			return false
		}
		if !time.Now().Before(deadline) {
			return true
		}
		time.Sleep(250 * time.Millisecond)
	}
}

// composeExec 在指定目录以固定项目名执行 docker compose；env 为插值变量覆盖。
func composeExec(dir, project string, env []string, args ...string) error {
	cmd := exec.Command("docker", append([]string{"compose", "--project-name", project}, args...)...)
	cmd.Dir = dir
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	if env != nil {
		cmd.Env = envWithOverrides(env)
	}
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("docker compose %s failed (directory %s): %w", strings.Join(args, " "), dir, err)
	}
	return nil
}

// composeBestEffort 同 composeExec，但忽略失败（清理旧栈/尽力停止）。
func composeBestEffort(dir, project string, env []string, args ...string) {
	cmd := exec.Command("docker", append([]string{"compose", "--project-name", project}, args...)...)
	cmd.Dir = dir
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	if env != nil {
		cmd.Env = envWithOverrides(env)
	}
	_ = cmd.Run()
}

// envWithOverrides 合并进程环境与覆盖项：同名键只保留覆盖值，避免子进程读到旧值。
func envWithOverrides(overrides []string) []string {
	drop := map[string]bool{}
	for _, kv := range overrides {
		if i := strings.IndexByte(kv, '='); i > 0 {
			drop[kv[:i]] = true
		}
	}
	env := make([]string, 0, len(os.Environ())+len(overrides))
	for _, kv := range os.Environ() {
		if i := strings.IndexByte(kv, '='); i > 0 && drop[kv[:i]] {
			continue
		}
		env = append(env, kv)
	}
	return append(env, overrides...)
}

// composeRunStderr 同 composeExec，但把构建进度送到 stderr——config show 的 stdout
// 只承载生效声明，可直接重定向为文件。extraEnv 为 nil 时不改动进程环境。
func composeRunStderr(dir, project string, extraEnv []string, args ...string) error {
	cmd := exec.Command("docker", append([]string{"compose", "--project-name", project}, args...)...)
	cmd.Dir = dir
	cmd.Stdout, cmd.Stderr = os.Stderr, os.Stderr
	if extraEnv != nil {
		cmd.Env = envWithOverrides(extraEnv)
	}
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("docker compose %s failed (directory %s): %w", strings.Join(args, " "), dir, err)
	}
	return nil
}

// waitControlPlaneHealthy 轮询控制面容器的健康状态（healthcheck 经 unix socket
// 请求 /healthz，启动期派生失败时 healthz 为 503）；超时返回 false（调用方回滚）。
func waitControlPlaneHealthy(timeout time.Duration) bool {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		out, err := exec.Command("docker", "inspect", "--format",
			"{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
			"hexchora-control-plane").Output()
		if err == nil {
			status := strings.TrimSpace(string(out))
			if status == "healthy" || status == "running" {
				return true
			}
		}
		time.Sleep(500 * time.Millisecond)
	}
	return false
}

// validateControlPlaneConfig 结构预检（快速失败）：apiVersion/kind 匹配 +
// spec.networking 对称地址族声明（interface 必填，ipv4/ipv6 至少一个，块内字段齐全
// 且格式/网段/地址池合法）；旧平铺字段直接拒绝。完整 schema（未知字段、跨字段语义、
// 策略上限）由组件镜像内的 config_tool 校验。
func validateControlPlaneConfig(data []byte, path string) error {
	var root yaml.Node
	if err := yaml.Unmarshal(data, &root); err != nil {
		return fmt.Errorf("parse %s: %w", path, err)
	}
	if v := nodeValue(&root, "apiVersion"); v != "hexchora.io/v1" {
		return fmt.Errorf("%s: apiVersion = %q, must be hexchora.io/v1", path, v)
	}
	if kind := nodeValue(&root, "kind"); kind != "ControlPlaneConfiguration" {
		return fmt.Errorf("%s: kind = %q, must be ControlPlaneConfiguration", path, kind)
	}
	specNode := pathMapping(&root, "spec")
	if specNode == nil {
		return fmt.Errorf("%s: spec must be a mapping", path)
	}
	netNode := mapValue(specNode, "networking")
	if netNode == nil {
		return fmt.Errorf("%s: spec.networking is required", path)
	}
	if netNode.Kind != yaml.MappingNode {
		return fmt.Errorf("%s: spec.networking must be a mapping", path)
	}
	if err := validateNetworkingFields(path, netNode); err != nil {
		return err
	}
	ipv4Node := mapValue(netNode, "ipv4")
	ipv6Node := mapValue(netNode, "ipv6")
	if ipv4Node == nil && ipv6Node == nil {
		return fmt.Errorf("%s: spec.networking must declare at least one of spec.networking.ipv4 or spec.networking.ipv6", path)
	}
	if ipv4Node != nil {
		if err := validateIPv4Networking(path, ipv4Node); err != nil {
			return err
		}
	}
	if ipv6Node != nil {
		if err := validateIPv6Networking(path, ipv6Node); err != nil {
			return err
		}
	}
	return nil
}

// validateNetworkingFields 校验 spec.networking 顶层：interface 必填且合法，
// 拒绝旧平铺 IPv4 字段与未知字段。
func validateNetworkingFields(path string, netNode *yaml.Node) error {
	allowed := map[string]bool{"interface": true, "ipv4": true, "ipv6": true}
	legacy := map[string]bool{"subnet": true, "dhcpRange": true, "gateway": true, "dns": true}
	for i := 0; i+1 < len(netNode.Content); i += 2 {
		key := netNode.Content[i].Value
		switch {
		case legacy[key]:
			return fmt.Errorf("%s: spec.networking.%s is a legacy flat IPv4 field; declare it under spec.networking.ipv4", path, key)
		case !allowed[key]:
			return fmt.Errorf("%s: spec.networking.%s: unknown field", path, key)
		}
	}
	ifaceNode := mapValue(netNode, "interface")
	if ifaceNode == nil {
		return fmt.Errorf("%s: spec.networking.interface is required", path)
	}
	if ifaceNode.Kind != yaml.ScalarNode || ifaceNode.Tag != "!!str" {
		return fmt.Errorf("%s: spec.networking.interface must be a scalar string", path)
	}
	raw := ifaceNode.Value
	iface := strings.TrimSpace(raw)
	if iface == "" {
		return fmt.Errorf("%s: spec.networking.interface is required", path)
	}
	if strings.IndexFunc(raw, unicode.IsSpace) >= 0 || len(iface) > 15 {
		return fmt.Errorf("%s: spec.networking.interface must be a name of at most 15 characters without whitespace: %s", path, raw)
	}
	return nil
}

func validateIPv4Networking(path string, node *yaml.Node) error {
	const block = "spec.networking.ipv4"
	if node.Kind != yaml.MappingNode {
		return fmt.Errorf("%s: %s must be a mapping when present", path, block)
	}
	if err := rejectUnknownBlockFields(path, block, node, "subnet", "dhcpRange", "gateway", "dns"); err != nil {
		return err
	}
	var missing []string
	for _, k := range []string{"subnet", "dhcpRange", "gateway", "dns"} {
		if v := mapValue(node, k); v == nil || v.Kind != yaml.ScalarNode || strings.TrimSpace(v.Value) == "" {
			missing = append(missing, block+"."+k)
		}
	}
	if len(missing) > 0 {
		return fmt.Errorf("%s: required networking fields are missing: %s", path, strings.Join(missing, ", "))
	}
	subnetField := block + ".subnet"
	subnet := nodeValue(node, "subnet")
	network, ok := parseIPv4CIDR(subnet)
	if !ok {
		return fmt.Errorf("%s: %s must be an IPv4 CIDR (e.g. 192.168.80.0/24): %s", path, subnetField, subnet)
	}
	if reason := ipv4ReservedSubnetReason(network); reason != "" {
		return fmt.Errorf("%s: %s must not be or overlap a %s IPv4 subnet: %s", path, subnetField, reason, subnet)
	}
	gatewayField := block + ".gateway"
	gateway := nodeValue(node, "gateway")
	gatewayIP, ok := parseIPv4Literal(gateway)
	if !ok {
		return fmt.Errorf("%s: %s must be an IPv4 address: %s", path, gatewayField, gateway)
	}
	if reason := ipv4ReservedReason(gatewayIP); reason != "" {
		return fmt.Errorf("%s: %s must not be the %s IPv4 address: %s", path, gatewayField, reason, gateway)
	}
	if !network.Contains(gatewayIP) {
		return fmt.Errorf("%s: %s %s is outside subnet %s", path, gatewayField, gateway, subnet)
	}
	if gatewayIP.Equal(network.IP) || gatewayIP.Equal(ipv4Broadcast(network)) {
		return fmt.Errorf("%s: %s must not be the subnet network or broadcast address: %s", path, gatewayField, gateway)
	}
	dnsField := block + ".dns"
	dns := nodeValue(node, "dns")
	dnsIP, ok := parseIPv4Literal(dns)
	if !ok {
		return fmt.Errorf("%s: %s must be an IPv4 address: %s", path, dnsField, dns)
	}
	if reason := ipv4ReservedReason(dnsIP); reason != "" {
		return fmt.Errorf("%s: %s must not be the %s IPv4 address: %s", path, dnsField, reason, dns)
	}
	return validateDHCPRange(path, block+".dhcpRange", nodeValue(node, "dhcpRange"), network, false)
}

func validateIPv6Networking(path string, node *yaml.Node) error {
	const block = "spec.networking.ipv6"
	if node.Kind != yaml.MappingNode {
		return fmt.Errorf("%s: %s must be a mapping with subnet, dhcpRange, dns and bootServerIp when present", path, block)
	}
	if err := rejectUnknownBlockFields(path, block, node, "subnet", "dhcpRange", "dns", "bootServerIp"); err != nil {
		return err
	}
	var missing []string
	for _, k := range []string{"subnet", "dhcpRange", "dns", "bootServerIp"} {
		if v := mapValue(node, k); v == nil || v.Kind != yaml.ScalarNode || strings.TrimSpace(v.Value) == "" {
			missing = append(missing, block+"."+k)
		}
	}
	if len(missing) > 0 {
		return fmt.Errorf("%s: required IPv6 networking fields are missing: %s", path, strings.Join(missing, ", "))
	}
	subnetField := block + ".subnet"
	subnet := nodeValue(node, "subnet")
	network, ok := parseIPv6CIDR(subnet)
	if !ok {
		return fmt.Errorf("%s: %s must be an IPv6 CIDR (e.g. fd00:80::/64): %s", path, subnetField, subnet)
	}
	if reason := ipv6ReservedSubnetReason(network); reason != "" {
		return fmt.Errorf("%s: %s must not be a %s subnet: %s", path, subnetField, reason, subnet)
	}
	if _, err := validateIPv6UnicastLiteral(path, block+".dns", nodeValue(node, "dns")); err != nil {
		return err
	}
	dhcpRange := nodeValue(node, "dhcpRange")
	if err := validateDHCPRange(path, block+".dhcpRange", dhcpRange, network, true); err != nil {
		return err
	}
	start, end, err := parseIPv6Range(dhcpRange)
	if err != nil {
		return fmt.Errorf("%s: %s must be a start,end IPv6 address pair: %s", path, block+".dhcpRange", dhcpRange)
	}
	return validateIPv6BootServerIP(path, nodeValue(node, "bootServerIp"), network, start, end)
}

// rejectUnknownBlockFields 拒绝地址族块内的未知字段（与 pydantic extra="forbid" 对齐）。
func rejectUnknownBlockFields(path, block string, node *yaml.Node, allowed ...string) error {
	set := map[string]bool{}
	for _, k := range allowed {
		set[k] = true
	}
	for i := 0; i+1 < len(node.Content); i += 2 {
		key := node.Content[i].Value
		if !set[key] {
			return fmt.Errorf("%s: %s.%s: unknown field", path, block, key)
		}
	}
	return nil
}

// pathMapping 返回 YAML 路径最终节点（必须是 mapping，否则 nil）。
func pathMapping(root *yaml.Node, keys ...string) *yaml.Node {
	cur := rootMapping(root)
	for _, key := range keys {
		if cur == nil || cur.Kind != yaml.MappingNode {
			return nil
		}
		cur = mapValue(cur, key)
	}
	if cur == nil || cur.Kind != yaml.MappingNode {
		return nil
	}
	return cur
}

// ipv4ReservedReason 返回不允许出现在网络声明里的 IPv4 特殊地址类别。
func ipv4ReservedReason(ip net.IP) string {
	switch {
	case ip == nil:
		return ""
	case ip.IsLoopback():
		return "loopback"
	case ip.IsUnspecified():
		return "unspecified"
	case ip.IsMulticast():
		return "multicast"
	case ip.IsLinkLocalUnicast() || ip.IsLinkLocalMulticast():
		return "link-local"
	}
	return ""
}

var ipv4ReservedSubnets = []struct {
	prefix string
	reason string
}{
	{"127.0.0.0/8", "loopback"},
	{"0.0.0.0/8", "unspecified"},
	{"169.254.0.0/16", "link-local"},
	{"224.0.0.0/4", "multicast"},
}

// ipv4ReservedSubnetReason 返回与保留 IPv4 前缀重叠的原因（空串表示合法）。
func ipv4ReservedSubnetReason(network *net.IPNet) string {
	for _, item := range ipv4ReservedSubnets {
		_, reserved, err := net.ParseCIDR(item.prefix)
		if err != nil {
			continue
		}
		if network.Contains(reserved.IP) || reserved.Contains(network.IP) {
			return item.reason
		}
	}
	return ""
}

var ipv6ReservedSubnets = []struct {
	prefix string
	reason string
}{
	{"::/128", "unspecified"},
	{"::1/128", "loopback"},
	{"ff00::/8", "multicast"},
	{"fe80::/10", "link-local"},
}

// ipv6ReservedSubnetReason 返回与保留 IPv6 前缀重叠的原因（空串表示合法）。
func ipv6ReservedSubnetReason(network *net.IPNet) string {
	for _, item := range ipv6ReservedSubnets {
		_, reserved, err := net.ParseCIDR(item.prefix)
		if err != nil {
			continue
		}
		if network.Contains(reserved.IP) || reserved.Contains(network.IP) {
			return item.reason
		}
	}
	return ""
}

func ipv6ReservedReason(ip net.IP) string {
	switch {
	case ip == nil:
		return ""
	case ip.IsLoopback():
		return "loopback"
	case ip.IsUnspecified():
		return "unspecified"
	case ip.IsMulticast():
		return "multicast"
	case ip.IsLinkLocalUnicast() || ip.IsLinkLocalMulticast():
		return "link-local"
	}
	return ""
}

func parseIPv4Literal(value string) (net.IP, bool) {
	if strings.Contains(value, ":") {
		return nil, false
	}
	ip := net.ParseIP(value)
	if ip == nil {
		return nil, false
	}
	v4 := ip.To4()
	if v4 == nil {
		return nil, false
	}
	return v4, true
}

func parseIPv6Literal(value string) (net.IP, bool) {
	if !strings.Contains(value, ":") || strings.Contains(value, "%") {
		return nil, false
	}
	ip := net.ParseIP(value)
	if ip == nil || ip.To4() != nil {
		return nil, false
	}
	return ip.To16(), true
}

func parseIPv4CIDR(value string) (*net.IPNet, bool) {
	if strings.Contains(value, ":") {
		return nil, false
	}
	_, network, err := net.ParseCIDR(value)
	if err != nil || network.IP.To4() == nil {
		return nil, false
	}
	return network, true
}

func parseIPv6CIDR(value string) (*net.IPNet, bool) {
	if !strings.Contains(value, ":") || strings.Contains(value, "%") {
		return nil, false
	}
	_, network, err := net.ParseCIDR(value)
	if err != nil || network.IP.To4() != nil {
		return nil, false
	}
	mapped := &net.IPNet{
		IP:   net.ParseIP("::ffff:0:0").To16(),
		Mask: net.CIDRMask(96, 128),
	}
	if network.Contains(mapped.IP) || mapped.Contains(network.IP) {
		return nil, false
	}
	return network, true
}

func ipv4Broadcast(network *net.IPNet) net.IP {
	ip := network.IP.To4()
	if ip == nil || len(network.Mask) != 4 {
		return nil
	}
	broadcast := make(net.IP, 4)
	for i := range broadcast {
		broadcast[i] = ip[i] | ^network.Mask[i]
	}
	return broadcast
}

func validateDHCPRange(path, field, value string, network *net.IPNet, ipv6 bool) error {
	label := "IPv4"
	parse := parseIPv4Literal
	if ipv6 {
		label = "IPv6"
		parse = parseIPv6Literal
	}
	parts := strings.Split(value, ",")
	if len(parts) != 2 {
		return fmt.Errorf("%s: %s must be a start,end %s address pair", path, field, label)
	}
	rawStart, rawEnd := strings.TrimSpace(parts[0]), strings.TrimSpace(parts[1])
	if ipv6 {
		for _, part := range []string{rawStart, rawEnd} {
			if strings.Contains(part, "%") {
				return fmt.Errorf("%s: %s must not include a zone id: %s", path, field, part)
			}
			if strings.Contains(part, ":") {
				if ip := net.ParseIP(part); ip != nil && ip.To4() != nil {
					return fmt.Errorf("%s: %s must not include an IPv4-mapped IPv6 address: %s", path, field, part)
				}
			}
		}
	}
	start, okStart := parse(rawStart)
	end, okEnd := parse(rawEnd)
	if !okStart || !okEnd {
		return fmt.Errorf("%s: %s must be a start,end %s address pair", path, field, label)
	}
	if bytes.Compare(start, end) > 0 {
		return fmt.Errorf("%s: %s start must not exceed end", path, field)
	}
	if !network.Contains(start) || !network.Contains(end) {
		return fmt.Errorf("%s: %s is outside subnet %s", path, field, network.String())
	}
	if start.Equal(network.IP) || end.Equal(network.IP) {
		return fmt.Errorf("%s: %s must not include the subnet network address", path, field)
	}
	if ipv6 {
		for _, ip := range []net.IP{start, end} {
			if reason := ipv6ReservedReason(ip); reason != "" {
				return fmt.Errorf("%s: %s must not include a %s IPv6 address: %s", path, field, reason, ip.String())
			}
		}
		return nil
	}
	for _, ip := range []net.IP{start, end} {
		if reason := ipv4ReservedReason(ip); reason != "" {
			return fmt.Errorf("%s: %s must not include a %s IPv4 address: %s", path, field, reason, ip.String())
		}
	}
	broadcast := ipv4Broadcast(network)
	if start.Equal(broadcast) || end.Equal(broadcast) {
		return fmt.Errorf("%s: %s must not include the subnet broadcast address", path, field)
	}
	return nil
}

// parseIPv6Range 解析已通过校验的 IPv6 DHCP 起止对（无逗号、无非法值）。
func parseIPv6Range(value string) (net.IP, net.IP, error) {
	parts := strings.Split(value, ",")
	if len(parts) != 2 {
		return nil, nil, fmt.Errorf("not a pair")
	}
	start, okStart := parseIPv6Literal(strings.TrimSpace(parts[0]))
	end, okEnd := parseIPv6Literal(strings.TrimSpace(parts[1]))
	if !okStart || !okEnd {
		return nil, nil, fmt.Errorf("not IPv6 literals")
	}
	return start, end, nil
}

// validateIPv6UnicastLiteral 校验单个 IPv6 单播地址字面量，排除 zone id、CIDR、
// IPv4-mapped、链路本地、未指定、组播与回环地址。
func validateIPv6UnicastLiteral(path, field, value string) (net.IP, error) {
	if strings.Contains(value, "%") {
		return nil, fmt.Errorf("%s: %s must not include a zone id: %s", path, field, value)
	}
	if strings.Contains(value, "/") {
		return nil, fmt.Errorf("%s: %s must be an IPv6 address, not a CIDR: %s", path, field, value)
	}
	if strings.Contains(value, ":") {
		if ip := net.ParseIP(value); ip != nil && ip.To4() != nil {
			return nil, fmt.Errorf("%s: %s must not be an IPv4-mapped IPv6 address: %s", path, field, value)
		}
	}
	ip, ok := parseIPv6Literal(value)
	if !ok {
		return nil, fmt.Errorf("%s: %s must be an IPv6 address: %s", path, field, value)
	}
	if reason := ipv6ReservedReason(ip); reason != "" {
		return nil, fmt.Errorf("%s: %s must not be a %s IPv6 address: %s", path, field, reason, value)
	}
	return ip, nil
}

// validateIPv6BootServerIP 校验 spec.networking.ipv6.bootServerIp：网段内的单个
// IPv6 地址，排除网段网络地址、zone id、CIDR、IPv4-mapped、链路本地、未指定、
// 组播与回环地址，且不得落在 DHCP 地址池内。
func validateIPv6BootServerIP(path, value string, network *net.IPNet, start, end net.IP) error {
	field := "spec.networking.ipv6.bootServerIp"
	ip, err := validateIPv6UnicastLiteral(path, field, value)
	if err != nil {
		return err
	}
	if !network.Contains(ip) {
		return fmt.Errorf("%s: %s %s is outside subnet %s", path, field, value, network.String())
	}
	if ip.Equal(network.IP) {
		return fmt.Errorf("%s: %s must not be the subnet network address: %s", path, field, value)
	}
	if start != nil && end != nil && bytes.Compare(ip, start) >= 0 && bytes.Compare(ip, end) <= 0 {
		return fmt.Errorf("%s: %s must not be inside the DHCP range %s,%s: %s", path, field, start, end, value)
	}
	return nil
}
