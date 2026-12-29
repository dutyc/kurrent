// hexchora init / config print 沙盒测试：临时仓库 + fake docker，验证声明校验、
// 应用（--config 其他路径 → control_plane/hexchora.yaml）、收敛启动调用序列、
// 模板输出与 example 同源。
package command

import (
	"io"
	"hexchora/cli/internal/deploy"
	"hexchora/cli/internal/fsx"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// cpYAML 完整控制面声明（模板编辑后的形态：networking.interface + 地址族块）。
const cpYAML = `apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: hexchora-cp
spec:
  networking:
    interface: enp3s0
    ipv4:
      subnet: 192.168.80.0/24
      dhcpRange: 192.168.80.50,192.168.80.100
      gateway: 192.168.80.2
      dns: 223.5.5.5
`

// writeControlPlaneConfig 把声明写入 control_plane/hexchora.yaml。
func writeControlPlaneConfig(t *testing.T, cpDir, content string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(cpDir, "hexchora.yaml"), []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestInitBasic(t *testing.T) {
	repo, cp, _, logFile := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "hexchora.yaml"), healthWait: 500 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	// 声明原样保留（init 不改写用户文件）
	data, err := os.ReadFile(filepath.Join(cp, "hexchora.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), "192.168.80.0/24") {
		t.Error("hexchora.yaml was overwritten by init")
	}
	// 收敛序列：compose up -d（仓库根）→ restart 控制面 → restart dnsmasq
	logData, err := os.ReadFile(logFile)
	if err != nil {
		t.Fatal(err)
	}
	log := string(logData)
	for _, want := range []string{
		"FAKE-DOCKER " + repo + " compose --project-name hexchora up -d",
		"FAKE-DOCKER " + repo + " compose --project-name hexchora restart hexchora-control-plane",
		"FAKE-DOCKER " + repo + " compose --project-name hexchora restart hexchora-dnsmasq",
	} {
		if !strings.Contains(log, want) {
			t.Errorf("docker call is missing %s\n%s", want, log)
		}
	}
}

func TestInitAdoptStateAllowsSharedStateRoot(t *testing.T) {
	repo, cp, storager, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	stateRoot := nodeStateRoot(t, storager)
	if err := deploy.WriteDeploymentRecord(&deploy.DeploymentRecord{
		RepoRoot: repo, StateDir: stateRoot,
		Roles:  deploy.DeploymentRoles{Storage: true},
		Status: deploy.StatusReady,
	}); err != nil {
		t.Fatal(err)
	}
	storageState := filepath.Join(stateRoot, "storager", "state")
	if err := os.MkdirAll(storageState, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(storageState, "agent.id"),
		[]byte(nodeAgentID+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	legacyState := filepath.Join(cp, "state")
	if err := os.MkdirAll(legacyState, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(legacyState, "workers.yml"),
		[]byte("workers: {}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := initRun(initOpts{
		dir: cp, configFile: filepath.Join(cp, "hexchora.yaml"),
		adoptState: true, healthWait: 100 * time.Millisecond,
	}); err != nil {
		t.Fatalf("shared-root adoption failed: %v", err)
	}
	data, err := os.ReadFile(filepath.Join(storageState, "agent.id"))
	if err != nil || strings.TrimSpace(string(data)) != nodeAgentID {
		t.Fatalf("storage state was disturbed: %q, %v", data, err)
	}
	if _, err := os.Stat(filepath.Join(stateRoot, "control-plane", "state", "workers.yml")); err != nil {
		t.Fatalf("legacy control-plane state was not adopted: %v", err)
	}
	if _, err := os.Stat(filepath.Join(legacyState, "workers.yml")); !os.IsNotExist(err) {
		t.Fatalf("legacy control-plane state should be removed: %v", err)
	}
	rec, err := deploy.ReadDeploymentRecord(stateRoot)
	if err != nil || rec == nil {
		t.Fatalf("deployment record = %+v, %v", rec, err)
	}
	if !rec.Roles.ControlPlane || !rec.Roles.Storage || rec.Status != deploy.StatusReady {
		t.Fatalf("record = %+v, want both roles ready", rec)
	}
}

func TestInitAdoptStateSkipsCompletedCopyDuringCleanupRetry(t *testing.T) {
	_, cp, storager, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	opts := initOpts{
		dir: cp, configFile: filepath.Join(cp, "hexchora.yaml"),
		healthWait: 100 * time.Millisecond,
	}
	if err := initRun(opts); err != nil {
		t.Fatal(err)
	}
	stateRoot := nodeStateRoot(t, storager)
	liveState := filepath.Join(stateRoot, "control-plane", "state")
	legacyState := filepath.Join(cp, "state")
	if err := os.MkdirAll(liveState, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(liveState, "workers.yml"), []byte("live-value\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(legacyState, "workers.yml"), []byte("stale-legacy\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	q, err := deploy.ResolveDeployment(cp, "")
	if err != nil {
		t.Fatal(err)
	}
	if err := deploy.MarkControlPlaneMigration(q); err != nil {
		t.Fatal(err)
	}
	if err := deploy.CommitControlPlaneMigration(q); err != nil {
		t.Fatal(err)
	}
	opts.adoptState = true
	if err := initRun(opts); err != nil {
		t.Fatalf("cleanup retry failed: %v", err)
	}
	data, err := os.ReadFile(filepath.Join(liveState, "workers.yml"))
	if err != nil || string(data) != "live-value\n" {
		t.Fatalf("completed migration was re-copied over live state: %q, %v", data, err)
	}
	if _, err := os.Stat(legacyState); !os.IsNotExist(err) {
		t.Fatalf("legacy state should be removed on cleanup retry: %v", err)
	}
	if deploy.ControlPlaneMigrationCommitted(q) {
		t.Fatal("migration marker should be cleared on cleanup retry")
	}
}

func TestInitAdoptStateRecoversAfterBootstrapFailure(t *testing.T) {
	repo, cp, storager, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	stateRoot := nodeStateRoot(t, storager)
	legacy := filepath.Join(cp, "state")
	if err := os.WriteFile(filepath.Join(legacy, "workers.yml"),
		[]byte("workers: {}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	opts := initOpts{
		dir: cp, configFile: filepath.Join(cp, "hexchora.yaml"),
		adoptState: true, healthWait: 100 * time.Millisecond,
	}
	t.Setenv("FAKE_DOCKER_FAIL", "up -d")
	if err := initRun(opts); err == nil {
		t.Fatal("a compose up failure after writing the bootstrapping record must fail")
	}
	rec, err := deploy.ReadDeploymentRecord(stateRoot)
	if err != nil || rec == nil || rec.Status != deploy.StatusBootstrapping {
		t.Fatalf("record after bootstrap failure = %+v, %v; want bootstrapping", rec, err)
	}
	if _, err := os.Stat(deploy.DeploymentRecordPath(stateRoot)); err != nil {
		t.Fatalf("bootstrapping record missing: %v", err)
	}
	if _, err := os.Stat(filepath.Join(stateRoot, "control-plane", ".adopt-state.json")); err != nil {
		t.Fatalf("control-plane migration marker was cleared too early: %v", err)
	}
	if _, err := os.Stat(filepath.Join(legacy, "workers.yml")); err != nil {
		t.Fatalf("legacy state was removed before a successful start: %v", err)
	}
	t.Setenv("FAKE_DOCKER_FAIL", "")
	if err := initRun(opts); err != nil {
		t.Fatalf("retry after bootstrapping failure failed: %v", err)
	}
	rec, err = deploy.ReadDeploymentRecord(stateRoot)
	if err != nil || rec == nil || rec.Status != deploy.StatusReady {
		t.Fatalf("record after retry = %+v, %v; want ready", rec, err)
	}
	if _, err := os.Stat(legacy); !os.IsNotExist(err) {
		t.Fatalf("legacy state should be removed after a successful retry: %v", err)
	}
	if _, err := os.Stat(filepath.Join(stateRoot, "control-plane", ".adopt-state.json")); !os.IsNotExist(err) {
		t.Fatalf("control-plane marker should be cleared after a successful retry: %v", err)
	}
	_ = repo
}

func TestInitAdoptStatePreservesRunningStoragePKI(t *testing.T) {
	repo, cp, storager, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	stateRoot := nodeStateRoot(t, storager)
	if err := deploy.WriteDeploymentRecord(&deploy.DeploymentRecord{
		RepoRoot: repo, StateDir: stateRoot,
		Roles:  deploy.DeploymentRoles{Storage: true},
		Status: deploy.StatusReady,
	}); err != nil {
		t.Fatal(err)
	}
	legacy := filepath.Join(cp, "state")
	legacyPKI := filepath.Join(legacy, "pki", "components", "agent-111111111111")
	if err := os.MkdirAll(legacyPKI, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(legacy, "workers.yml"),
		[]byte("workers: {}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(legacyPKI, "client.crt"),
		[]byte("legacy-crt"), 0o600); err != nil {
		t.Fatal(err)
	}
	livePKI := filepath.Join(stateRoot, "storager", "pki", "agent-111111111111")
	if err := os.MkdirAll(livePKI, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(livePKI, "client.crt"),
		[]byte("live-crt"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := initRun(initOpts{
		dir: cp, configFile: filepath.Join(cp, "hexchora.yaml"),
		adoptState: true, healthWait: 100 * time.Millisecond,
	}); err != nil {
		t.Fatalf("shared-root adoption failed: %v", err)
	}
	data, err := os.ReadFile(filepath.Join(livePKI, "client.crt"))
	if err != nil || string(data) != "live-crt" {
		t.Fatalf("running storage node PKI was overwritten: %q, %v", data, err)
	}
	if _, err := os.Stat(filepath.Join(legacy, "pki")); !os.IsNotExist(err) {
		t.Fatalf("legacy control-plane state should be removed after adoption: %v", err)
	}
}

func TestInitAdoptStateResumesInterruptedAdoption(t *testing.T) {
	repo, cp, storager, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	stateRoot := nodeStateRoot(t, storager)
	legacyControl := filepath.Join(cp, "state")
	if err := os.MkdirAll(legacyControl, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(legacyControl, "workers.yml"),
		[]byte("workers: {}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	legacyStorage := filepath.Join(storager, "state")
	if err := os.MkdirAll(legacyStorage, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(legacyStorage, "agent.id"),
		[]byte(nodeAgentID+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(legacyStorage, "broken-link")
	if err := os.Symlink(filepath.Join(t.TempDir(), "outside"), link); err != nil {
		t.Fatal(err)
	}
	opts := initOpts{
		dir: cp, configFile: filepath.Join(cp, "hexchora.yaml"),
		adoptState: true, healthWait: 100 * time.Millisecond,
	}
	if err := initRun(opts); err == nil || !strings.Contains(err.Error(), "migrate legacy node state") {
		t.Fatalf("err = %v, want storage adoption failure", err)
	}
	for _, marker := range []string{
		filepath.Join(stateRoot, "control-plane", ".adopt-state.json"),
		filepath.Join(stateRoot, "storager", ".adopt-state.json"),
	} {
		if _, err := os.Stat(marker); err != nil {
			t.Fatalf("interrupted migration marker missing %s: %v", marker, err)
		}
	}
	if _, err := os.Stat(deploy.DeploymentRecordPath(stateRoot)); !os.IsNotExist(err) {
		t.Fatalf("failed adoption before record write left a deployment record: %v", err)
	}

	if err := os.Remove(link); err != nil {
		t.Fatal(err)
	}
	if err := initRun(opts); err != nil {
		t.Fatalf("resuming interrupted adoption failed: %v", err)
	}
	for _, marker := range []string{
		filepath.Join(stateRoot, "control-plane", ".adopt-state.json"),
		filepath.Join(stateRoot, "storager", ".adopt-state.json"),
	} {
		if _, err := os.Stat(marker); !os.IsNotExist(err) {
			t.Fatalf("migration marker should be cleared after completion: %s, %v", marker, err)
		}
	}
	if _, err := os.Stat(legacyControl); !os.IsNotExist(err) {
		t.Fatalf("legacy control-plane state should be removed: %v", err)
	}
	if _, err := os.Stat(legacyStorage); !os.IsNotExist(err) {
		t.Fatalf("legacy storage state should be removed: %v", err)
	}
	rec, err := deploy.ReadDeploymentRecord(stateRoot)
	if err != nil || rec == nil || !rec.Roles.ControlPlane || rec.Status != deploy.StatusReady {
		t.Fatalf("record = %+v, %v; want control plane ready", rec, err)
	}
	_ = repo
}

func TestInitIdempotentRerun(t *testing.T) {
	// 声明收敛语义（配置即声明）：hexchora.yaml 已存在 = 正常重跑（改声明后重跑生效），不拒绝
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAML)
	for i := 0; i < 2; i++ {
		if err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "hexchora.yaml"), healthWait: 500 * time.Millisecond}); err != nil {
			t.Fatalf("rerun #%d failed: %v", i+1, err)
		}
	}
}

func TestInitMissingConfig(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "hexchora.yaml")})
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
	// --config 指向其他路径：校验后应用为 control_plane/hexchora.yaml（compose 挂载权威位）
	if err := initRun(initOpts{dir: cp, configFile: external, healthWait: 500 * time.Millisecond}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(cp, "hexchora.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), "192.168.80.0/24") {
		t.Error("the external declaration was not applied to control_plane/hexchora.yaml")
	}
}

func TestInitValidatesSubnet(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, strings.Replace(cpYAML, "192.168.80.0/24", "192.168.80.0", 1))
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "hexchora.yaml")})
	if err == nil || !strings.Contains(err.Error(), "CIDR") {
		t.Fatalf("err = %v, want CIDR error", err)
	}
}

func TestInitValidatesDhcpRange(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, strings.Replace(cpYAML, "192.168.80.50,192.168.80.100", "192.168.80.50", 1))
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "hexchora.yaml")})
	if err == nil || !strings.Contains(err.Error(), "dhcpRange") {
		t.Fatalf("err = %v, want dhcpRange error", err)
	}
}

func TestInitValidatesGatewayDNS(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, strings.Replace(cpYAML, "192.168.80.2", "not-an-ip", 1))
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "hexchora.yaml")})
	if err == nil || !strings.Contains(err.Error(), "gateway") {
		t.Fatalf("err = %v, want gateway error", err)
	}
}

func TestInitMissingNetworkingKeys(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, strings.Replace(cpYAML, "    interface: enp3s0\n", "", 1))
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "hexchora.yaml")})
	if err == nil || !strings.Contains(err.Error(), "spec.networking.interface") {
		t.Fatalf("err = %v, want a missing networking.interface error", err)
	}
}

func TestInitRejectsInterfaceWhitespace(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, strings.Replace(cpYAML,
		"    interface: enp3s0\n", "    interface: \" enp3s0 \"\n", 1))
	err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "hexchora.yaml")})
	if err == nil || !strings.Contains(err.Error(), "spec.networking.interface") ||
		!strings.Contains(err.Error(), "without whitespace") {
		t.Fatalf("err = %v, want interface whitespace error", err)
	}
}

// cpYAMLIPv6 可选 IPv6 地址族块（同接口 DHCPv6/RA）。
const cpYAMLIPv6 = cpYAML + `    ipv6:
      subnet: fd00:80::/64
      dhcpRange: fd00:80::100,fd00:80::200
      dns: fd00:80::1
      bootServerIp: fd00:80::2
`

// cpYAMLIPv6Only 仅声明 IPv6 地址族（无 ipv4 块）。
const cpYAMLIPv6Only = `apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: hexchora-cp
spec:
  networking:
    interface: enp3s0
    ipv6:
      subnet: fd00:80::/64
      dhcpRange: fd00:80::100,fd00:80::200
      dns: fd00:80::1
      bootServerIp: fd00:80::2
`

// cpYAMLLegacyFlat 旧平铺 IPv4 字段（必须拒绝）。
const cpYAMLLegacyFlat = `apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: hexchora-cp
spec:
  networking:
    interface: enp3s0
    subnet: 192.168.80.0/24
    dhcpRange: 192.168.80.50,192.168.80.100
    gateway: 192.168.80.2
    dns: 223.5.5.5
`

// cpYAMLNoFamily 只有 interface、没有任何地址族块（必须拒绝）。
const cpYAMLNoFamily = `apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: hexchora-cp
spec:
  networking:
    interface: enp3s0
`

// cpYAMLNetworkingScalar spec.networking 不是 mapping（必须拒绝）。
const cpYAMLNetworkingScalar = `apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: hexchora-cp
spec:
  networking: disabled
`

func TestInitAcceptsIPv4IPv6Networking(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAMLIPv6)
	if err := initRun(initOpts{
		dir: cp, configFile: filepath.Join(cp, "hexchora.yaml"), healthWait: 100 * time.Millisecond,
	}); err != nil {
		t.Fatalf("valid IPv4+IPv6 declaration rejected: %v", err)
	}
}

func TestInitAcceptsIPv6OnlyNetworking(t *testing.T) {
	_, cp, _, _ := newFakeRepo(t)
	writeControlPlaneConfig(t, cp, cpYAMLIPv6Only)
	if err := initRun(initOpts{
		dir: cp, configFile: filepath.Join(cp, "hexchora.yaml"), healthWait: 100 * time.Millisecond,
	}); err != nil {
		t.Fatalf("valid IPv6-only declaration rejected: %v", err)
	}
	if err := validateControlPlaneConfig([]byte(cpYAML), "hexchora.yaml"); err != nil {
		t.Fatalf("valid IPv4-only declaration rejected: %v", err)
	}
}

func TestValidateControlPlaneConfigIPv6(t *testing.T) {
	cases := []struct {
		name    string
		body    string
		wantErr string
	}{
		{name: "valid IPv4+IPv6", body: cpYAMLIPv6},
		{name: "valid IPv6-only", body: cpYAMLIPv6Only},
		{name: "valid IPv4-only", body: cpYAML},
		{
			name:    "legacy flat IPv4 fields rejected",
			body:    cpYAMLLegacyFlat,
			wantErr: "legacy flat",
		},
		{
			name:    "no address family declared",
			body:    cpYAMLNoFamily,
			wantErr: "at least one of spec.networking.ipv4 or spec.networking.ipv6",
		},
		{
			name:    "networking not a mapping",
			body:    cpYAMLNetworkingScalar,
			wantErr: "spec.networking must be a mapping",
		},
		{
			name:    "ipv4 block is null",
			body:    strings.Replace(cpYAML, "    ipv4:\n      subnet: 192.168.80.0/24\n      dhcpRange: 192.168.80.50,192.168.80.100\n      gateway: 192.168.80.2\n      dns: 223.5.5.5\n", "    ipv4:\n", 1),
			wantErr: "spec.networking.ipv4 must be a mapping",
		},
		{
			name:    "ipv4 block is not a mapping",
			body:    strings.Replace(cpYAML, "  networking:\n    interface: enp3s0\n", "  networking:\n    interface: enp3s0\n    ipv4: not-a-mapping\n", 1),
			wantErr: "spec.networking.ipv4 must be a mapping",
		},
		{
			name:    "ipv4 missing gateway",
			body:    strings.Replace(cpYAML, "      gateway: 192.168.80.2\n", "", 1),
			wantErr: "spec.networking.ipv4.gateway",
		},
		{
			name:    "ipv4 unknown field",
			body:    strings.Replace(cpYAML, "      dns: 223.5.5.5\n", "      dns: 223.5.5.5\n      extra: 1\n", 1),
			wantErr: "spec.networking.ipv4.extra: unknown field",
		},
		{
			name:    "ipv4 loopback subnet",
			body:    strings.Replace(cpYAML, "192.168.80.0/24", "127.0.0.0/24", 1),
			wantErr: "loopback",
		},
		{
			name:    "ipv4 link-local subnet",
			body:    strings.Replace(cpYAML, "192.168.80.0/24", "169.254.0.0/16", 1),
			wantErr: "link-local",
		},
		{
			name:    "ipv4 multicast subnet",
			body:    strings.Replace(cpYAML, "192.168.80.0/24", "224.0.0.0/24", 1),
			wantErr: "multicast",
		},
		{
			name:    "ipv4 subnet overlaps loopback",
			body:    strings.Replace(cpYAML, "192.168.80.0/24", "0.0.0.0/1", 1),
			wantErr: "loopback",
		},
		{
			name:    "ipv4 subnet overlaps unspecified",
			body:    strings.Replace(cpYAML, "192.168.80.0/24", "0.0.0.0/8", 1),
			wantErr: "unspecified",
		},
		{
			name:    "ipv4 gateway is network address",
			body:    strings.Replace(cpYAML, "192.168.80.2", "192.168.80.0", 1),
			wantErr: "network or broadcast",
		},
		{
			name:    "ipv4 gateway is broadcast address",
			body:    strings.Replace(cpYAML, "192.168.80.2", "192.168.80.255", 1),
			wantErr: "network or broadcast",
		},
		{
			name:    "ipv4 gateway loopback",
			body:    strings.Replace(cpYAML, "192.168.80.2", "127.0.0.1", 1),
			wantErr: "loopback",
		},
		{
			name:    "ipv4 dns unspecified",
			body:    strings.Replace(cpYAML, "223.5.5.5", "0.0.0.0", 1),
			wantErr: "unspecified",
		},
		{
			name:    "IPv6 subnet in IPv4 field",
			body:    strings.Replace(cpYAML, "192.168.80.0/24", "fd00:80::/64", 1),
			wantErr: "spec.networking.ipv4.subnet",
		},
		{
			name:    "IPv6 gateway in IPv4 field",
			body:    strings.Replace(cpYAML, "192.168.80.2", "fd00:80::2", 1),
			wantErr: "spec.networking.ipv4.gateway",
		},
		{
			name:    "IPv6 dns in IPv4 field",
			body:    strings.Replace(cpYAML, "223.5.5.5", "fd00:80::1", 1),
			wantErr: "spec.networking.ipv4.dns",
		},
		{
			name:    "IPv6 dhcpRange in IPv4 field",
			body:    strings.Replace(cpYAML, "192.168.80.50,192.168.80.100", "fd00:80::100,fd00:80::200", 1),
			wantErr: "spec.networking.ipv4.dhcpRange",
		},
		{
			name:    "IPv4 dhcpRange outside IPv4 subnet",
			body:    strings.Replace(cpYAML, "192.168.80.50,192.168.80.100", "10.0.0.10,10.0.0.20", 1),
			wantErr: "spec.networking.ipv4.dhcpRange",
		},
		{
			name:    "IPv4 dhcpRange reversed",
			body:    strings.Replace(cpYAML, "192.168.80.50,192.168.80.100", "192.168.80.100,192.168.80.50", 1),
			wantErr: "spec.networking.ipv4.dhcpRange",
		},
		{
			name:    "IPv4 subnet in IPv6 block",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::/64", "192.168.80.0/24", 1),
			wantErr: "spec.networking.ipv6.subnet",
		},
		{
			name:    "malformed IPv6 subnet",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::/64", "not-a-cidr", 1),
			wantErr: "spec.networking.ipv6.subnet",
		},
		{
			name:    "IPv4 dns in IPv6 block",
			body:    strings.Replace(cpYAMLIPv6, "dns: fd00:80::1", "dns: 223.5.5.5", 1),
			wantErr: "spec.networking.ipv6.dns",
		},
		{
			name:    "IPv4 dhcpRange in IPv6 block",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::100,fd00:80::200", "192.168.80.50,192.168.80.100", 1),
			wantErr: "spec.networking.ipv6.dhcpRange",
		},
		{
			name:    "IPv6 dhcpRange reversed",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::100,fd00:80::200", "fd00:80::200,fd00:80::100", 1),
			wantErr: "spec.networking.ipv6.dhcpRange",
		},
		{
			name:    "IPv6 dhcpRange outside subnet",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::100,fd00:80::200", "fd00:81::10,fd00:81::20", 1),
			wantErr: "spec.networking.ipv6.dhcpRange",
		},
		{
			name:    "ipv6 block is not a mapping",
			body:    strings.Replace(cpYAML, "      dns: 223.5.5.5\n", "      dns: 223.5.5.5\n    ipv6: not-a-mapping\n", 1),
			wantErr: "spec.networking.ipv6",
		},
		{
			name:    "ipv6 block is null",
			body:    strings.Replace(cpYAML, "      dns: 223.5.5.5\n", "      dns: 223.5.5.5\n    ipv6:\n", 1),
			wantErr: "spec.networking.ipv6",
		},
		{
			name:    "ipv6 unknown gateway field",
			body:    strings.Replace(cpYAMLIPv6, "      bootServerIp: fd00:80::2\n", "      bootServerIp: fd00:80::2\n      gateway: fd00:80::1\n", 1),
			wantErr: "spec.networking.ipv6.gateway: unknown field",
		},
		{
			name:    "IPv6 subnet loopback",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::/64", "::1/128", 1),
			wantErr: "loopback",
		},
		{
			name:    "IPv6 subnet unspecified",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::/64", "::/64", 1),
			wantErr: "unspecified",
		},
		{
			name:    "IPv6 subnet link-local",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::/64", "fe80::/64", 1),
			wantErr: "link-local",
		},
		{
			name:    "IPv6 subnet multicast",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::/64", "ff00::/8", 1),
			wantErr: "multicast",
		},
		{
			name:    "IPv6 dhcpRange mapped",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::100,fd00:80::200", "::ffff:192.168.80.1,::ffff:192.168.80.2", 1),
			wantErr: "IPv4-mapped",
		},
		{
			name:    "IPv6 dhcpRange zone id",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::100,fd00:80::200", "fd00:80::100,fd00:80::200%eth0", 1),
			wantErr: "zone id",
		},
		{
			name:    "IPv6 dhcpRange includes network address",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::100,fd00:80::200", "fd00:80::,fd00:80::100", 1),
			wantErr: "network address",
		},
		{
			name:    "bootServerIp inside DHCP range",
			body:    strings.Replace(cpYAMLIPv6, "bootServerIp: fd00:80::2", "bootServerIp: fd00:80::150", 1),
			wantErr: "inside the DHCP range",
		},
		{
			name:    "IPv4-mapped IPv6 subnet",
			body:    strings.Replace(cpYAMLIPv6, "fd00:80::/64", "::ffff:0:0/96", 1),
			wantErr: "spec.networking.ipv6.subnet",
		},
		{
			name:    "IPv4-mapped IPv6 dns",
			body:    strings.Replace(cpYAMLIPv6, "dns: fd00:80::1", "dns: ::ffff:192.168.80.1", 1),
			wantErr: "spec.networking.ipv6.dns",
		},
		{
			name:    "IPv6 dns with zone id",
			body:    strings.Replace(cpYAMLIPv6, "dns: fd00:80::1", "dns: fd00:80::1%eth0", 1),
			wantErr: "spec.networking.ipv6.dns",
		},
		{
			name:    "IPv6 dns loopback",
			body:    strings.Replace(cpYAMLIPv6, "dns: fd00:80::1", `dns: "::1"`, 1),
			wantErr: "spec.networking.ipv6.dns",
		},
		{
			name:    "IPv6 dns unspecified",
			body:    strings.Replace(cpYAMLIPv6, "dns: fd00:80::1", `dns: "::"`, 1),
			wantErr: "spec.networking.ipv6.dns",
		},
		{
			name:    "IPv6 dns link-local",
			body:    strings.Replace(cpYAMLIPv6, "dns: fd00:80::1", `dns: "fe80::1"`, 1),
			wantErr: "spec.networking.ipv6.dns",
		},
		{
			name:    "IPv6 dns multicast",
			body:    strings.Replace(cpYAMLIPv6, "dns: fd00:80::1", `dns: "ff02::1"`, 1),
			wantErr: "spec.networking.ipv6.dns",
		},
		{
			name:    "ipv6 block missing subnet",
			body:    strings.Replace(cpYAMLIPv6, "      subnet: fd00:80::/64\n", "", 1),
			wantErr: "spec.networking.ipv6.subnet",
		},
		{
			name:    "ipv6 block missing dns",
			body:    strings.Replace(cpYAMLIPv6, "      dns: fd00:80::1\n", "", 1),
			wantErr: "spec.networking.ipv6.dns",
		},
		{
			name:    "ipv6 block missing bootServerIp",
			body:    strings.Replace(cpYAMLIPv6, "      bootServerIp: fd00:80::2\n", "", 1),
			wantErr: "spec.networking.ipv6.bootServerIp",
		},
		{
			name:    "bootServerIp IPv4 literal",
			body:    strings.Replace(cpYAMLIPv6, "bootServerIp: fd00:80::2", `bootServerIp: "192.168.80.2"`, 1),
			wantErr: "spec.networking.ipv6.bootServerIp",
		},
		{
			name:    "bootServerIp CIDR",
			body:    strings.Replace(cpYAMLIPv6, "bootServerIp: fd00:80::2", `bootServerIp: "fd00:80::2/64"`, 1),
			wantErr: "spec.networking.ipv6.bootServerIp",
		},
		{
			name:    "bootServerIp with zone id",
			body:    strings.Replace(cpYAMLIPv6, "bootServerIp: fd00:80::2", `bootServerIp: "fd00:80::2%eth0"`, 1),
			wantErr: "zone id",
		},
		{
			name:    "bootServerIp IPv4-mapped",
			body:    strings.Replace(cpYAMLIPv6, "bootServerIp: fd00:80::2", `bootServerIp: "::ffff:192.168.80.2"`, 1),
			wantErr: "IPv4-mapped",
		},
		{
			name:    "bootServerIp link-local",
			body:    strings.Replace(cpYAMLIPv6, "bootServerIp: fd00:80::2", `bootServerIp: "fe80::2"`, 1),
			wantErr: "link-local",
		},
		{
			name:    "bootServerIp unspecified",
			body:    strings.Replace(cpYAMLIPv6, "bootServerIp: fd00:80::2", `bootServerIp: "::"`, 1),
			wantErr: "unspecified",
		},
		{
			name:    "bootServerIp multicast",
			body:    strings.Replace(cpYAMLIPv6, "bootServerIp: fd00:80::2", `bootServerIp: "ff02::1"`, 1),
			wantErr: "multicast",
		},
		{
			name:    "bootServerIp loopback",
			body:    strings.Replace(cpYAMLIPv6, "bootServerIp: fd00:80::2", `bootServerIp: "::1"`, 1),
			wantErr: "loopback",
		},
		{
			name:    "bootServerIp outside subnet",
			body:    strings.Replace(cpYAMLIPv6, "bootServerIp: fd00:80::2", `bootServerIp: "fd00:81::2"`, 1),
			wantErr: "outside subnet",
		},
		{
			name:    "bootServerIp is subnet network address",
			body:    strings.Replace(cpYAMLIPv6, "bootServerIp: fd00:80::2", `bootServerIp: "fd00:80::"`, 1),
			wantErr: "network address",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := validateControlPlaneConfig([]byte(tc.body), "hexchora.yaml")
			if tc.wantErr == "" {
				if err != nil {
					t.Fatalf("unexpected error: %v", err)
				}
				return
			}
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("err = %v, want error containing %q", err, tc.wantErr)
			}
		})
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
	example, err := os.ReadFile(filepath.Join("..", "..", "..", "control_plane", "hexchora.yaml.example"))
	if err != nil {
		t.Fatalf("read example: %v", err)
	}
	if got != string(example) {
		t.Errorf("print init-defaults output differs from hexchora.yaml.example (edit the example first)")
	}
	for _, want := range []string{
		"kind: ControlPlaneConfiguration", "interface:", "ipv4:", "dhcpRange:", "bootstrapTokenTtlMinutes:",
		"# ipv6:", "bootServerIp:",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("print init-defaults is missing %q", want)
		}
	}
	for _, banned := range []string{"host.docker.internal"} {
		if strings.Contains(got, banned) {
			t.Errorf("print init-defaults still contains %q", banned)
		}
	}
	// 模板默认把 serverCert.san 留空，由声明的地址族推导生效 SAN；不含旧平铺 IPv4 字段。
	if !strings.Contains(got, "\n    san: \"\"\n") {
		t.Error("print init-defaults must leave serverCert.san empty so the SAN is derived from networking")
	}
	if strings.Contains(got, "IP:127.0.0.1") {
		t.Error("print init-defaults hardcodes an explicit SAN; the default SAN is derived from networking")
	}
	if err := validateControlPlaneConfig([]byte(got), "template"); err != nil {
		t.Errorf("print init-defaults output does not pass the structural pre-check: %v", err)
	}
}

func TestPrintNodeDefaults(t *testing.T) {
	got := captureStdout(t, func() { cmdConfig([]string{"print", "node-defaults"}) })
	example, err := os.ReadFile(filepath.Join("..", "..", "..", "storager", "hexchora.yaml.example"))
	if err != nil {
		t.Fatalf("read example: %v", err)
	}
	if got != string(example) {
		t.Errorf("print node-defaults output differs from hexchora.yaml.example (edit the example first)")
	}
	for _, want := range []string{
		"kind: NodeConfiguration", "backend:", "diskDir:", "nqnBase:", "controlPlane:",
		"https://[fd00:80::2]", "https://[fd00:80::10]:4840",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("print node-defaults is missing %q", want)
		}
	}
	for _, banned := range []string{"host.docker.internal", "127.0.0.1", "localhost"} {
		if strings.Contains(got, banned) {
			t.Errorf("print node-defaults still contains %q", banned)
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
	data, _ := os.ReadFile(filepath.Join(cp, "hexchora.yaml"))
	if !strings.Contains(string(data), "192.168.80.50,192.168.80.100") {
		t.Error("validation failed but control_plane/hexchora.yaml was overwritten")
	}
	log := readLog(t, logFile)
	if strings.Contains(log, "up -d") || strings.Contains(log, "compose --project-name hexchora restart") {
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
	data, _ := os.ReadFile(filepath.Join(cp, "hexchora.yaml"))
	if !strings.Contains(string(data), "192.168.80.50,192.168.80.100") {
		t.Error("the previous declaration was not restored after the health check failure")
	}
	log := readLog(t, logFile)
	if n := strings.Count(log, "compose --project-name hexchora restart hexchora-control-plane"); n < 2 {
		t.Errorf("expected restart on apply plus restart on rollback, got %d:\n%s", n, log)
	}
	if !strings.Contains(log, "compose --project-name hexchora restart hexchora-dnsmasq") {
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
	data, _ := os.ReadFile(filepath.Join(cp, "hexchora.yaml"))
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
	if err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "hexchora.yaml"), healthWait: 500 * time.Millisecond}); err != nil {
		t.Fatal(err)
	}
	keyPath := filepath.Join(fsx.UserHomeDir(), ".config", "hexchora", "ca-master.key")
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
	if err := initRun(initOpts{dir: cp, configFile: filepath.Join(cp, "hexchora.yaml"), healthWait: 500 * time.Millisecond}); err != nil {
		t.Fatal(err)
	}
	after, _ := os.ReadFile(keyPath)
	if string(after) != string(data) {
		t.Fatal("re-running init must not overwrite the CA master key")
	}
}
