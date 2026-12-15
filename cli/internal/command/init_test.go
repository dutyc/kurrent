// kurrent init / config print 沙盒测试：临时仓库 + fake docker，验证声明校验、
// 应用（--config 其他路径 → control_plane/kurrent.yaml）、收敛启动调用序列、
// 模板输出与 example 同源。
package command

import (
	"io"
	"kurrent/cli/internal/deploy"
	"kurrent/cli/internal/fsx"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// cpYAML 完整控制面声明（模板编辑后的形态：networking 五键 + 默认块可省）。
const cpYAML = `apiVersion: kurrent.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: kurrent-cp
spec:
  networking:
    interface: enp3s0
    subnet: 192.168.80.0/24
    dhcpRange: 192.168.80.50,192.168.80.100
    gateway: 192.168.80.2
    dns: 223.5.5.5
`

// writeControlPlaneConfig 把声明写入 control_plane/kurrent.yaml。
func writeControlPlaneConfig(t *testing.T, cpDir, content string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(cpDir, "kurrent.yaml"), []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestInitBasic(t *testing.T) {
	repo, cp, _, logFile := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "kurrent.yaml"), healthWait: 500 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	// 声明原样保留（init 不改写用户文件）
	data, err := os.ReadFile(filepath.Join(cp, "kurrent.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), "192.168.80.0/24") {
		t.Error("kurrent.yaml was overwritten by init")
	}
	// 收敛序列：compose up -d（仓库根）→ restart 控制面 → restart dnsmasq
	logData, err := os.ReadFile(logFile)
	if err != nil {
		t.Fatal(err)
	}
	log := string(logData)
	for _, want := range []string{
		"FAKE-DOCKER " + repo + " compose --project-name kurrent up -d",
		"FAKE-DOCKER " + repo + " compose --project-name kurrent restart kurrent-control-plane",
		"FAKE-DOCKER " + repo + " compose --project-name kurrent restart kurrent-dnsmasq",
	} {
		if !strings.Contains(log, want) {
			t.Errorf("docker call is missing %s\n%s", want, log)
		}
	}
}

func TestInitIdempotentRerun(t *testing.T) {
	// 声明收敛语义（配置即声明）：kurrent.yaml 已存在 = 正常重跑（改声明后重跑生效），不拒绝
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	for i := 0; i < 2; i++ {
		if err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "kurrent.yaml"), healthWait: 500 * time.Millisecond}); err != nil {
			t.Fatalf("rerun #%d failed: %v", i+1, err)
		}
	}
}

func TestInitMissingConfig(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "kurrent.yaml")})
	if err == nil || !strings.Contains(err.Error(), "print init-defaults") {
		t.Fatalf("err = %v, want print init-defaults guidance", err)
	}
}

func TestInitAppliesExternalConfig(t *testing.T) {
	repo, cp, _, _ := newFakeRepo(t)
	external := filepath.Join(repo, "cluster.yaml")
	if err := os.WriteFile(external, []byte(cpYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	// --config 指向其他路径：校验后应用为 control_plane/kurrent.yaml（compose 挂载权威位）
	if err := initRun(initOpts{dir: cp, configFile: external, healthWait: 500 * time.Millisecond}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(cp, "kurrent.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), "192.168.80.0/24") {
		t.Error("the external declaration was not applied to control_plane/kurrent.yaml")
	}
}

func TestInitValidatesSubnet(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, strings.Replace(cpYAML, "192.168.80.0/24", "192.168.80.0", 1))
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "kurrent.yaml")})
	if err == nil || !strings.Contains(err.Error(), "CIDR") {
		t.Fatalf("err = %v, want CIDR error", err)
	}
}

func TestInitValidatesDhcpRange(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, strings.Replace(cpYAML, "192.168.80.50,192.168.80.100", "192.168.80.50", 1))
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "kurrent.yaml")})
	if err == nil || !strings.Contains(err.Error(), "dhcpRange") {
		t.Fatalf("err = %v, want dhcpRange error", err)
	}
}

func TestInitValidatesGatewayDNS(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, strings.Replace(cpYAML, "192.168.80.2", "not-an-ip", 1))
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "kurrent.yaml")})
	if err == nil || !strings.Contains(err.Error(), "gateway") {
		t.Fatalf("err = %v, want gateway error", err)
	}
}

func TestInitMissingNetworkingKeys(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, strings.Replace(cpYAML, "    interface: enp3s0\n", "", 1))
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "kurrent.yaml")})
	if err == nil || !strings.Contains(err.Error(), "spec.networking.interface") {
		t.Fatalf("err = %v, want a missing networking.interface error", err)
	}
}

func TestResolveControlPlaneDir(t *testing.T) {
	repo, cp, _, _ := newFakeRepo(t)
	// --dir 显式
	if got, err := resolveControlPlaneDir(cp, ""); err != nil || got != cp {
		t.Fatalf("resolveControlPlaneDir(%s) = %q, %v", cp, got, err)
	}
	// 仓库根（cwd 下存在 control_plane/）
	t.Chdir(repo)
	if got, err := resolveControlPlaneDir("", ""); err != nil || got != cp {
		t.Fatalf("repo root resolution = %q, %v, want %q", got, err, cp)
	}
	// 已位于 control_plane 内（cwd 下存在 config/）
	t.Chdir(cp)
	if got, err := resolveControlPlaneDir("", ""); err != nil || got != cp {
		t.Fatalf("resolution inside control_plane = %q, %v, want %q", got, err, cp)
	}
	// 找不到
	t.Chdir(t.TempDir())
	if _, err := resolveControlPlaneDir("", ""); err == nil {
		t.Fatal("expected an error for the missing control_plane directory")
	}
}

// captureStdout 捕获 fn 执行期间的 os.Stdout 输出。
func captureStdout(t *testing.T, fn func()) string {
	t.Helper()
	old := os.Stdout
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	os.Stdout = w
	fn()
	w.Close()
	os.Stdout = old
	data, err := io.ReadAll(r)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func TestPrintInitDefaults(t *testing.T) {
	got := captureStdout(t, func() { cmdConfig([]string{"print", "init-defaults"}) })
	example, err := os.ReadFile(filepath.Join("..", "..", "..", "control_plane", "kurrent.yaml.example"))
	if err != nil {
		t.Fatalf("read example: %v", err)
	}
	if got != string(example) {
		t.Errorf("print init-defaults output differs from kurrent.yaml.example (edit the example first)")
	}
	for _, want := range []string{
		"kind: ControlPlaneConfiguration", "interface:", "dhcpRange:", "bootstrapTokenTtlMinutes:",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("print init-defaults is missing %q", want)
		}
	}
}

func TestPrintNodeDefaults(t *testing.T) {
	got := captureStdout(t, func() { cmdConfig([]string{"print", "node-defaults"}) })
	example, err := os.ReadFile(filepath.Join("..", "..", "..", "storager", "kurrent.yaml.example"))
	if err != nil {
		t.Fatalf("read example: %v", err)
	}
	if got != string(example) {
		t.Errorf("print node-defaults output differs from kurrent.yaml.example (edit the example first)")
	}
	for _, want := range []string{
		"kind: NodeConfiguration", "backend:", "diskDir:", "nqnBase:", "controlPlane:",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("print node-defaults is missing %q", want)
		}
	}
}

// ── 声明生命周期：全量校验先于写盘、健康失败回滚、dnsmasq 起服核验 ──

func TestInitFullSchemaValidationFailureDoesNotApply(t *testing.T) {
	repo, cp, _, logFile := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	external := filepath.Join(repo, "cluster.yaml")
	newBody := strings.Replace(cpYAML, "192.168.80.50,192.168.80.100", "192.168.80.60,192.168.80.90", 1)
	if err := os.WriteFile(external, []byte(newBody), 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FAKE_DOCKER_RUN_EXIT", "3")
	err := initRun(initOpts{dir: cp, configFile: external, healthWait: 100 * time.Millisecond})
	if err == nil || !strings.Contains(err.Error(), "declaration validation failed") ||
		!strings.Contains(err.Error(), "unknownField") {
		t.Fatalf("err = %v, want full validation failure with field errors", err)
	}
	data, _ := os.ReadFile(filepath.Join(cp, "kurrent.yaml"))
	if !strings.Contains(string(data), "192.168.80.50,192.168.80.100") {
		t.Error("validation failed but control_plane/kurrent.yaml was overwritten")
	}
	log := readLog(t, logFile)
	if strings.Contains(log, "up -d") || strings.Contains(log, "compose --project-name kurrent restart") {
		t.Errorf("the control plane was started despite the validation failure:\n%s", log)
	}
}

func TestInitRollsBackOnHealthFailure(t *testing.T) {
	repo, cp, _, logFile := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	external := filepath.Join(repo, "cluster.yaml")
	newBody := strings.Replace(cpYAML, "192.168.80.50,192.168.80.100", "192.168.80.60,192.168.80.90", 1)
	if err := os.WriteFile(external, []byte(newBody), 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FAKE_DOCKER_HEALTH", "unhealthy")
	err := initRun(initOpts{dir: cp, configFile: external, healthWait: 100 * time.Millisecond})
	if err == nil || !strings.Contains(err.Error(), "rolled back to the previous declaration") {
		t.Fatalf("err = %v, want rollback guidance", err)
	}
	data, _ := os.ReadFile(filepath.Join(cp, "kurrent.yaml"))
	if !strings.Contains(string(data), "192.168.80.50,192.168.80.100") {
		t.Error("the previous declaration was not restored after the health check failure")
	}
	log := readLog(t, logFile)
	if n := strings.Count(log, "compose --project-name kurrent restart kurrent-control-plane"); n < 2 {
		t.Errorf("expected restart on apply plus restart on rollback, got %d:\n%s", n, log)
	}
	if !strings.Contains(log, "compose --project-name kurrent restart kurrent-dnsmasq") {
		t.Errorf("dnsmasq must be restarted to load the old conf after rollback:\n%s", log)
	}
}

func TestInitFailsWhenDnsmasqDoesNotStayRunning(t *testing.T) {
	repo, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	external := filepath.Join(repo, "cluster.yaml")
	newBody := strings.Replace(cpYAML, "192.168.80.50,192.168.80.100", "192.168.80.60,192.168.80.90", 1)
	if err := os.WriteFile(external, []byte(newBody), 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FAKE_DOCKER_RUNNING", "false")
	err := initRun(initOpts{dir: cp, configFile: external, healthWait: 100 * time.Millisecond})
	if err == nil || !strings.Contains(err.Error(), "dnsmasq did not stay running") {
		t.Fatalf("err = %v, want a dnsmasq startup failure", err)
	}
	data, _ := os.ReadFile(filepath.Join(cp, "kurrent.yaml"))
	if !strings.Contains(string(data), "192.168.80.50,192.168.80.100") {
		t.Error("the previous declaration was not restored after the dnsmasq startup failure")
	}
}

func TestInitBuildFailureBeforeApply(t *testing.T) {
	repo, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	external := filepath.Join(repo, "cluster.yaml")
	if err := os.WriteFile(external, []byte(cpYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FAKE_DOCKER_FAIL", "build")
	err := initRun(initOpts{dir: cp, configFile: external, healthWait: 100 * time.Millisecond})
	if err == nil || !strings.Contains(err.Error(), "build control-plane image failed") {
		t.Fatalf("err = %v, want a build failure", err)
	}
}

func readLog(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func TestInitCreatesMasterKeyIdempotently(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	if err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "kurrent.yaml"), healthWait: 500 * time.Millisecond}); err != nil {
		t.Fatal(err)
	}
	keyPath := filepath.Join(fsx.UserHomeDir(), ".config", "kurrent", "ca-master.key")
	data, err := os.ReadFile(keyPath)
	if err != nil {
		t.Fatal(err)
	}
	if len(data) != deploy.MasterKeyBytes {
		t.Fatalf("master key length = %d, want %d", len(data), deploy.MasterKeyBytes)
	}
	fi, err := os.Stat(keyPath)
	if err != nil || fi.Mode().Perm() != 0o600 {
		t.Fatalf("master key mode = %v, %v; want 0600", fi.Mode().Perm(), err)
	}
	if err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "kurrent.yaml"), healthWait: 500 * time.Millisecond}); err != nil {
		t.Fatal(err)
	}
	after, _ := os.ReadFile(keyPath)
	if string(after) != string(data) {
		t.Fatal("re-running init must not overwrite the CA master key")
	}
}
