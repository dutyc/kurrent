// hexchora join 沙盒测试：临时仓库 + fake docker，验证声明校验/补默认写回、
// 身份状态落盘、compose 环境变量注入、引导凭据落盘与收敛调用。
package command

import (
	"fmt"
	"hexchora/cli/internal/deploy"
	"hexchora/cli/internal/hostcheck"
	"hexchora/cli/internal/validate"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"gopkg.in/yaml.v3"
)

const (
	fillAgentID   = "a1b2c3d4e5f6"
	genAgentID    = "0a1b2c3d4e5f"
	stableAgentID = "112233aabbcc"
	extAgentID    = "fedcba987654"
	diskAgentID   = "001122334455"
	nodeAgentID   = "3f2a9c1d8b7e"
	otherAgentID  = "deadbeefcafe"
)

const fakeDocker = `#!/usr/bin/env bash
echo "FAKE-DOCKER $(pwd) $* HEXCHORA_DISK_DIR=${HEXCHORA_DISK_DIR:-} HEXCHORA_AGENT_ID=${HEXCHORA_AGENT_ID:-} HEXCHORA_NODE_STATE_DIR=${HEXCHORA_NODE_STATE_DIR:-} HEXCHORA_CP_CA_FILE=${HEXCHORA_CP_CA_FILE:-}" >> "${FAKE_DOCKER_LOG}"
if [ -n "${FAKE_DOCKER_FAIL:-}" ] && [[ "$*" == *"$FAKE_DOCKER_FAIL"* ]]; then
  echo "fake docker failure: $*" >&2
  exit 1
fi
if [ "$1" = "inspect" ]; then
  case "$*" in
    *State.Running*) echo "${FAKE_DOCKER_RUNNING:-true}" ;;
    *State.Health*) echo "${FAKE_DOCKER_HEALTH:-healthy}" ;;
    *) echo healthy ;;
  esac
  exit 0
fi
if [ "$1" = "run" ]; then
  if [ -n "${FAKE_DOCKER_RUN_EXIT:-}" ]; then
    echo "${FAKE_DOCKER_RUN_ERROR:-spec.agent.unknownField: Extra inputs are not permitted}" >&2
    exit "$FAKE_DOCKER_RUN_EXIT"
  fi
  echo "ok: fake validation"
  exit 0
fi
if [ "$1" = "logs" ]; then
  echo "fake container logs"
fi
`

// stubHostReady 注入「宿主前置已就绪」的假环境（假 /proc/mounts + /sys/module + tlshd 版本）：
// join 的 nvmet 预检在无内核 nvmet 的沙盒里照常通过。真实路径见 hostcheck.HostEnvPaths 缺省值。
func stubHostReady(t *testing.T) {
	t.Helper()
	root := t.TempDir()
	mounts := filepath.Join(root, "mounts")
	content := "sysfs /sys sysfs rw,nosuid,nodev,noexec,relatime 0 0\n" +
		"configfs /sys/kernel/config configfs rw,nosuid,nodev,noexec,relatime 0 0\n"
	if err := os.WriteFile(mounts, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	modRoot := filepath.Join(root, "module")
	for _, m := range []string{"nvmet", "nvmet_tcp"} {
		if err := os.MkdirAll(filepath.Join(modRoot, m), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	old := hostcheck.HostEnvPaths
	hostcheck.HostEnvPaths = hostcheck.HostEnv{
		ProcMounts:    mounts,
		SysModuleRoot: modRoot,
		TlshdVersion:  func() (string, error) { return "1.5.0", nil },
	}
	t.Cleanup(func() { hostcheck.HostEnvPaths = old })
}

// breakHost 覆盖为「宿主前置未就绪」的假环境（空 /proc/mounts、空 /sys/module、无 tlshd）。
func breakHost(t *testing.T) {
	t.Helper()
	root := t.TempDir()
	mounts := filepath.Join(root, "mounts")
	if err := os.WriteFile(mounts, []byte("sysfs /sys sysfs rw 0 0\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	old := hostcheck.HostEnvPaths
	hostcheck.HostEnvPaths = hostcheck.HostEnv{
		ProcMounts:    mounts,
		SysModuleRoot: filepath.Join(root, "module"),
		TlshdVersion: func() (string, error) {
			return "", fmt.Errorf("not installed (ktls-utils >= %s required)", hostcheck.TlshdMinVersion)
		},
	}
	t.Cleanup(func() { hostcheck.HostEnvPaths = old })
}

// newFakeRepo 建临时仓库骨架（control_plane/{app,config,state} +
// storager/{nvmeof,iscsi} + fake docker，PATH 注入；宿主前置假就绪）。
func newFakeRepo(t *testing.T) (repo, controlPlane, storager, logFile string) {
	t.Helper()
	stubHostReady(t)
	stubBootstrapExchange(t)
	home := stubUserHome(t)
	stateRoot := t.TempDir()
	t.Setenv("HEXCHORA_STATE_DIR", stateRoot)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", filepath.Join(home, "deployment.yaml"))
	// 同机控制面信任锚的节点副本：join 默认直接复用，缺省分机场景由 --cp-ca 用例覆盖。
	if err := os.MkdirAll(filepath.Join(stateRoot, "storager", "certs"), 0o700); err != nil {
		t.Fatal(err)
	}
	writeSelfSignedPEM(t, filepath.Join(stateRoot, "storager", "certs", "cp-ca.crt"), "test-cp")
	// 沙盒里没有真实 agent enroll：默认不等待派生 token；恢复路径由专门用例覆盖。
	oldWaiter := nvmetTokenWaiter
	nvmetTokenWaiter = func(string, time.Duration, time.Duration) error { return nil }
	t.Cleanup(func() { nvmetTokenWaiter = oldWaiter })
	oldHold, oldAgentHold, oldRollback := dnsmasqStartupWatch, agentStartupWatch, rollbackHealthWait
	dnsmasqStartupWatch, agentStartupWatch = 20*time.Millisecond, 20*time.Millisecond
	rollbackHealthWait = 50 * time.Millisecond
	t.Cleanup(func() {
		dnsmasqStartupWatch, agentStartupWatch, rollbackHealthWait = oldHold, oldAgentHold, oldRollback
	})
	repo = t.TempDir()
	controlPlane = filepath.Join(repo, "control_plane")
	storager = filepath.Join(repo, "storager")
	for _, d := range []string{
		"control_plane/app", "control_plane/config", "control_plane/state",
		"storager/nvmeof", "storager/iscsi", "webui/app/dist",
	} {
		if err := os.MkdirAll(filepath.Join(repo, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(repo, "webui", "app", "dist", "index.html"), []byte("<!doctype html>\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	bin := filepath.Join(repo, "bin")
	if err := os.MkdirAll(bin, 0o755); err != nil {
		t.Fatal(err)
	}
	logFile = filepath.Join(repo, "docker.log")
	if err := os.WriteFile(filepath.Join(bin, "docker"), []byte(fakeDocker), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", bin+string(os.PathListSeparator)+os.Getenv("PATH"))
	t.Setenv("FAKE_DOCKER_LOG", logFile)
	return repo, controlPlane, storager, logFile
}

// nodeStateRoot 当前测试部署的状态根（newFakeRepo 已注入 HEXCHORA_STATE_DIR）。
func nodeStateRoot(t *testing.T, storager string) string {
	t.Helper()
	q, err := deploy.ResolveDeployment(storager, "")
	if err != nil {
		t.Fatal(err)
	}
	return q.StateDir
}

// nodeBootstrapDir 节点引导凭据目录（状态根下）。
func nodeBootstrapDir(t *testing.T, storager string) string {
	t.Helper()
	return filepath.Join(nodeStateRoot(t, storager), "storager", "bootstrap")
}

// writeNodeToken 预置节点引导凭据文件。
func writeNodeToken(t *testing.T, storager, name, body string) string {
	t.Helper()
	dir := nodeBootstrapDir(t, storager)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, name)
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// writeStateID 预置节点身份状态文件（模拟 join 首跑之后的重跑）。
func writeStateID(t *testing.T, storager, id string) string {
	t.Helper()
	dir := filepath.Join(nodeStateRoot(t, storager), "storager", "state")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "agent.id")
	if err := os.WriteFile(path, []byte(id+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func readStateID(t *testing.T, storager string) string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(nodeStateRoot(t, storager), "storager", "state", "agent.id"))
	if err != nil {
		t.Fatal(err)
	}
	return strings.TrimSpace(string(data))
}

// assertNoEnvFile：部署目录不再保留派生的 .env。
func assertNoEnvFile(t *testing.T, storager string) {
	t.Helper()
	if _, err := os.Stat(filepath.Join(storager, ".env")); !os.IsNotExist(err) {
		t.Errorf("storager/.env must not be generated anymore, stat err = %v", err)
	}
}

// yamlValue 读取 hexchora.yaml 指定路径的标量值（缺失返回空串）。
func yamlValue(t *testing.T, configFile string, path ...string) string {
	t.Helper()
	data, err := os.ReadFile(configFile)
	if err != nil {
		t.Fatal(err)
	}
	var root yaml.Node
	if err := yaml.Unmarshal(data, &root); err != nil {
		t.Fatal(err)
	}
	cur := rootMapping(&root)
	for i, key := range path {
		if cur.Kind != yaml.MappingNode {
			t.Fatalf("path %v is not a mapping", path[:i+1])
		}
		v := mapValue(cur, key)
		if v == nil {
			return ""
		}
		if i == len(path)-1 {
			return v.Value
		}
		cur = v
	}
	return ""
}

// nodeYAML 完整节点声明（模板编辑后的形态）。
const nodeYAML = `apiVersion: hexchora.io/v1
kind: NodeConfiguration
spec:
  agent:
    backend: nvmet
    storagerIp: 192.168.1.10
    advertiseUrl: https://192.168.1.10:4840
    diskDir: /mnt/disks
    nqnBase: nqn.2026-12.com.hexchora
  controlPlane:
    url: https://192.168.1.10
`

func TestJoinAdoptStateAllowsColocatedControlPlaneState(t *testing.T) {
	repo, _, storager, _ := newFakeRepo(t)
	stateRoot := nodeStateRoot(t, storager)
	controlState := filepath.Join(stateRoot, "control-plane", "state")
	if err := os.MkdirAll(controlState, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(controlState, "hexchora.db"), []byte("existing"), 0o600); err != nil {
		t.Fatal(err)
	}
	legacyState := filepath.Join(storager, "state")
	legacyBootstrap := filepath.Join(storager, "bootstrap")
	for _, dir := range []string{legacyState, legacyBootstrap} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(legacyState, "agent.id"),
		[]byte(nodeAgentID+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(legacyBootstrap, "agent.token"),
		[]byte("legacy.token\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := joinRun(joinOpts{
		dir:        storager,
		configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL:      "https://192.168.1.10",
		token:      "abc123.def456",
		storagerIP: "192.168.1.10",
		adoptState: true,
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(controlState, "hexchora.db")); err != nil {
		t.Fatalf("co-located control-plane state was disturbed: %v", err)
	}
	if _, err := os.Stat(filepath.Join(stateRoot, "storager", "state", "agent.id")); err != nil {
		t.Fatalf("legacy storage state was not adopted: %v", err)
	}
	if _, err := os.Stat(legacyState); !os.IsNotExist(err) {
		t.Fatalf("legacy state should be removed after adoption: %v", err)
	}
	marker := filepath.Join(stateRoot, "storager", ".adopt-state.json")
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		t.Fatalf("migration marker should be cleared after completion: %v", err)
	}
	_ = repo
}

func TestJoinSkipsCompletedCopyDuringCleanupRetry(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	writeStateID(t, storager, nodeAgentID)
	opts := joinOpts{
		dir:        storager,
		configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL:      "https://192.168.1.10",
		token:      "abc123.def456",
	}
	if err := joinRun(opts); err != nil {
		t.Fatal(err)
	}
	stateRoot := nodeStateRoot(t, storager)
	legacyState := filepath.Join(storager, "state")
	if err := os.MkdirAll(legacyState, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(legacyState, "legacy-only.txt"), []byte("stale\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	q, err := deploy.ResolveDeployment(storager, "")
	if err != nil {
		t.Fatal(err)
	}
	if err := deploy.MarkStorageMigration(q); err != nil {
		t.Fatal(err)
	}
	if err := deploy.CommitStorageMigration(q); err != nil {
		t.Fatal(err)
	}
	opts.adoptState = true
	if err := joinRun(opts); err != nil {
		t.Fatalf("cleanup retry failed: %v", err)
	}
	if _, err := os.Stat(filepath.Join(stateRoot, "storager", "state", "legacy-only.txt")); !os.IsNotExist(err) {
		t.Fatalf("completed migration was re-copied during cleanup retry: %v", err)
	}
	if _, err := os.Stat(legacyState); !os.IsNotExist(err) {
		t.Fatalf("legacy storage state should be removed on cleanup retry: %v", err)
	}
	if deploy.StorageMigrationCommitted(q) {
		t.Fatal("storage migration marker should be cleared on cleanup retry")
	}
}

func TestJoinClearsStaleStorageMigrationMarker(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	writeStateID(t, storager, nodeAgentID)
	q, err := deploy.ResolveDeployment(storager, "")
	if err != nil {
		t.Fatal(err)
	}
	if err := deploy.MarkStorageMigration(q); err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(nodeStateRoot(t, storager), "storager", ".adopt-state.json")
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("marker fixture missing: %v", err)
	}
	if err := joinRun(joinOpts{
		dir:        storager,
		configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL:      "https://192.168.1.10",
		token:      "abc123.def456",
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		t.Fatalf("successful rerun should clear a stale migration marker: %v", err)
	}
}

func TestJoinBasic(t *testing.T) {
	_, _, storager, logFile := newFakeRepo(t)
	// 预写旧版派生凭据（模拟历史部署：join 曾代写 nvmet-host.token）→ nvmet 后端重跑应清除
	bootstrapDir := nodeBootstrapDir(t, storager)
	if err := os.MkdirAll(bootstrapDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bootstrapDir, "nvmet-host.token"),
		[]byte("legacy.token\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	configFile := filepath.Join(storager, "hexchora.yaml")
	// 预置身份状态：重跑只校验，不重新生成
	writeStateID(t, storager, nodeAgentID)
	if err := joinRun(joinOpts{
		dir:        storager,
		configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL:      "https://192.168.1.10",
		token:      "abc123.def456",
	}); err != nil {
		t.Fatal(err)
	}
	// 声明值原样保留（非 forbid 式合并：手工编辑权威）
	for path, want := range map[string]string{
		"spec/agent/backend":      "nvmet",
		"spec/agent/advertiseUrl": "https://192.168.1.10:4840",
		"spec/agent/diskDir":      "/mnt/disks",
		"spec/agent/nqnBase":      "nqn.2026-12.com.hexchora",
		"spec/agent/storagerIp":   "192.168.1.10",
		"spec/controlPlane/url":   "https://192.168.1.10",
	} {
		parts := strings.Split(path, "/")
		if got := yamlValue(t, configFile, parts...); got != want {
			t.Errorf("hexchora.yaml %s = %q, want %q", path, got, want)
		}
	}
	// 容器内路径/监听/内部通讯/一次性 token 不在 yml 声明（分层职责）
	for _, p := range [][]string{
		{"spec", "agent", "logFile"}, {"spec", "agent", "nvmetCacheFile"},
		{"spec", "agent", "iscsiContainer"}, {"spec", "agent", "nvmetHostUrl"},
		{"spec", "nvmetHost"}, {"spec", "controlPlane", "caFile"},
		{"spec", "pki"}, {"spec", "bootstrap"},
	} {
		if got := yamlValue(t, configFile, p...); got != "" {
			t.Errorf("hexchora.yaml %v = %q, want empty (deployment details are not declared in the yml)", p, got)
		}
	}
	// 引导凭据在独立文件：join 只写绑节点身份的 token 到 agent.token；
	// nvmet-host.token 是派生凭据（agent enroll 按能力签发），join 不写也不产生
	tokenFile := filepath.Join(nodeBootstrapDir(t, storager), "agent.token")
	data, err := os.ReadFile(tokenFile)
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.TrimSpace(string(data)); got != "abc123.def456" {
		t.Errorf("bootstrap/agent.token = %q, want abc123.def456", got)
	}
	if _, err := os.Stat(filepath.Join(nodeBootstrapDir(t, storager), "nvmet-host.token")); !os.IsNotExist(err) {
		t.Errorf("bootstrap/nvmet-host.token must not be generated by join (derived by enroll), stat err = %v", err)
	}
	// 身份写在状态文件，声明里没有 metadata
	if got := readStateID(t, storager); got != nodeAgentID {
		t.Errorf("state/agent.id = %q, want %s", got, nodeAgentID)
	}
	if got := yamlValue(t, configFile, "metadata"); got != "" {
		t.Errorf("the declaration must not contain metadata, got %q", got)
	}
	assertNoEnvFile(t, storager)
	// nvmet 后端 → storager/nvmeof 下执行 compose（up + restart storager-agent 收敛），
	// 三个宿主挂载路径经进程环境注入（不再写 .env）
	logData, err := os.ReadFile(logFile)
	if err != nil {
		t.Fatal(err)
	}
	log := string(logData)
	// 校验镜像的 build 也读 ${VAR:?} 插值：必须同样拿到挂载变量，否则 compose 直接拒绝渲染
	if !strings.Contains(log, "compose --project-name hexchora-storage build storager-agent HEXCHORA_DISK_DIR=/mnt/disks") {
		t.Errorf("docker build is missing interpolated env: %s", log)
	}
	if !strings.Contains(log, "FAKE-DOCKER "+storager+"/nvmeof compose --project-name hexchora-storage up -d") {
		t.Errorf("docker call is missing up -d: %s", log)
	}
	if !strings.Contains(log, "FAKE-DOCKER "+storager+"/nvmeof compose --project-name hexchora-storage restart storager-agent") {
		t.Errorf("docker call is missing restart storager-agent: %s", log)
	}
	stateRoot := nodeStateRoot(t, storager)
	for _, want := range []string{
		"HEXCHORA_DISK_DIR=/mnt/disks",
		"HEXCHORA_AGENT_ID=" + nodeAgentID,
		"HEXCHORA_NODE_STATE_DIR=" + filepath.Join(stateRoot, "storager"),
		"HEXCHORA_CP_CA_FILE=" + filepath.Join(stateRoot, "storager", "certs", "cp-ca.crt"),
	} {
		if !strings.Contains(log, want) {
			t.Errorf("docker env is missing %s: %s", want, log)
		}
	}
}

// minimalNodeYAML 最小声明：仅控制面端点；其余由 join 补默认注入。
const minimalNodeYAML = `apiVersion: hexchora.io/v1
kind: NodeConfiguration
spec:
  controlPlane:
    url: https://192.168.1.10
`

func TestJoinFillsDefaults(t *testing.T) {
	repo, _, storager, _ := newFakeRepo(t)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(minimalNodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", token: "t", agentID: fillAgentID, storagerIP: "192.168.1.10"}); err != nil {
		t.Fatal(err)
	}
	configFile := filepath.Join(storager, "hexchora.yaml")
	// 首跑从 --agent-id 写入身份状态文件
	if got := readStateID(t, storager); got != fillAgentID {
		t.Errorf("state/agent.id = %q, want %s", got, fillAgentID)
	}
	for path, want := range map[string]string{
		"spec/agent/backend":      "nvmet",
		"spec/agent/advertiseUrl": "https://192.168.1.10:4840", // 缺省推导 https://<cp-host>:4840
		"spec/agent/diskDir":      filepath.Join(repo, "storager_img"),
		"spec/agent/nqnBase":      "nqn.2026-12.com.hexchora",
		"spec/controlPlane/url":   "https://192.168.1.10",
	} {
		parts := strings.Split(path, "/")
		if got := yamlValue(t, configFile, parts...); got != want {
			t.Errorf("hexchora.yaml %s = %q, want %q", path, got, want)
		}
	}
	assertNoEnvFile(t, storager)
}

func TestJoinGeneratesConfig(t *testing.T) {
	// 声明缺失 → 按模板自动生成（无预置文件时用缺省模板；地址来自命令）
	repo, _, storager, _ := newFakeRepo(t)
	if err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", token: "t", agentID: genAgentID, storagerIP: "192.168.1.10"}); err != nil {
		t.Fatal(err)
	}
	configFile := filepath.Join(storager, "hexchora.yaml")
	if got := readStateID(t, storager); got != genAgentID {
		t.Errorf("state/agent.id = %q, want %s", got, genAgentID)
	}
	for path, want := range map[string]string{
		"spec/controlPlane/url":   "https://192.168.1.10", // 命令地址写入声明
		"spec/agent/backend":      "nvmet",
		"spec/agent/advertiseUrl": "https://192.168.1.10:4840",
		"spec/agent/diskDir":      filepath.Join(repo, "storager_img"),
		"spec/agent/nqnBase":      "nqn.2026-12.com.hexchora",
		"spec/agent/storagerIp":   "192.168.1.10",
	} {
		parts := strings.Split(path, "/")
		if got := yamlValue(t, configFile, parts...); got != want {
			t.Errorf("hexchora.yaml %s = %q, want %q", path, got, want)
		}
	}
}

func TestJoinGeneratesStableID(t *testing.T) {
	// bootstrap token 绑定身份：--agent-id 写入声明，重跑身份保留（幂等稳定）
	_, _, storager, _ := newFakeRepo(t)
	opts := joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL: "https://192.168.1.10", token: "t", agentID: stableAgentID, storagerIP: "192.168.1.10"}
	if err := joinRun(opts); err != nil {
		t.Fatal(err)
	}
	if err := joinRun(opts); err != nil {
		t.Fatal(err)
	}
	if got := readStateID(t, storager); got != stableAgentID {
		t.Errorf("state/agent.id = %q, want %s", got, stableAgentID)
	}
	if got := yamlValue(t, opts.configFile, "metadata"); got != "" {
		t.Errorf("the declaration must not contain metadata, got %q", got)
	}
}

func TestJoinRequiresAgentIDWithoutState(t *testing.T) {
	// 无状态文件、无 --agent-id：即使 token 已就位也不生成身份（身份在签发 token 时生成）
	_, _, storager, _ := newFakeRepo(t)
	bootstrapDir := nodeBootstrapDir(t, storager)
	if err := os.MkdirAll(bootstrapDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bootstrapDir, "agent.token"), []byte("tok.111\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", storagerIP: "192.168.1.10"})
	if err == nil || !strings.Contains(err.Error(), "missing node identity") {
		t.Fatalf("err = %v, want missing node identity", err)
	}
	if _, statErr := os.Stat(filepath.Join(storager, "state", "agent.id")); !os.IsNotExist(statErr) {
		t.Error("join must not generate the identity state file")
	}
	if _, statErr := os.Stat(filepath.Join(storager, "hexchora.yaml")); !os.IsNotExist(statErr) {
		t.Error("the declaration must not be written without an identity")
	}
}

func TestJoinTokenRequiresAgentID(t *testing.T) {
	// 给了 --token 却无节点身份 → 提前拒绝
	_, _, storager, _ := newFakeRepo(t)
	err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL: "https://192.168.1.10", token: "t", storagerIP: "192.168.1.10"})
	if err == nil || !strings.Contains(err.Error(), "--agent-id") {
		t.Fatalf("err = %v, want --agent-id guidance", err)
	}
}

func TestJoinAgentIDConflictsWithState(t *testing.T) {
	// 状态文件身份已存在且与 --agent-id 不一致 → 拒绝（身份须稳定，勿中途改）
	_, _, storager, _ := newFakeRepo(t)
	writeStateID(t, storager, nodeAgentID)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL: "https://192.168.1.10", token: "t", agentID: otherAgentID})
	if err == nil || !strings.Contains(err.Error(), "does not match") {
		t.Fatalf("err = %v, want an identity mismatch error", err)
	}
}

func TestJoinURLFromCommand(t *testing.T) {
	// 既有声明无 url（预编辑仅业务键）→ 命令地址补入（引导输入权威）
	_, _, storager, _ := newFakeRepo(t)
	noURL := strings.Replace(nodeYAML, "    url: https://192.168.1.10", "", 1)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(noURL), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", token: "t", agentID: nodeAgentID}); err != nil {
		t.Fatal(err)
	}
	configFile := filepath.Join(storager, "hexchora.yaml")
	if got := yamlValue(t, configFile, "spec", "controlPlane", "url"); got != "https://192.168.1.10" {
		t.Errorf("url = %q, want the command URL written to the declaration", got)
	}
}

func TestJoinMissingToken(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	writeStateID(t, storager, nodeAgentID)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	// 无 --token 且 bootstrap/agent.token 未就位 → 报错（凭据文件分层：token 不进 yml）
	err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10"})
	if err == nil || !strings.Contains(err.Error(), "missing bootstrap token") {
		t.Fatalf("err = %v, want a missing bootstrap token", err)
	}
}

func TestJoinTokenFileReuse(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	writeStateID(t, storager, nodeAgentID)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	bootstrapDir := nodeBootstrapDir(t, storager)
	if err := os.MkdirAll(bootstrapDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bootstrapDir, "agent.token"), []byte("tok.111\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	// 凭据文件已就位 → 无需 --token（TTL 内复用）
	if err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10"}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(bootstrapDir, "agent.token"))
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.TrimSpace(string(data)); got != "tok.111" {
		t.Errorf("agent.token = %q, want tok.111 (existing credential preserved)", got)
	}
}

func TestJoinIdempotentRerun(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	writeStateID(t, storager, nodeAgentID)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	// 重跑（如换 token / 容器漂移恢复）：补默认幂等、不堆积
	if err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", token: "aaa.111"}); err != nil {
		t.Fatal(err)
	}
	if err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", token: "bbb.222"}); err != nil {
		t.Fatal(err)
	}
	configFile := filepath.Join(storager, "hexchora.yaml")
	if got := readStateID(t, storager); got != nodeAgentID {
		t.Errorf("state/agent.id = %q, want %s", got, nodeAgentID)
	}
	if got := yamlValue(t, configFile, "spec", "agent", "diskDir"); got != "/mnt/disks" {
		t.Errorf("diskDir = %q, want /mnt/disks (manual key preserved)", got)
	}
	// token 覆盖写（yml 不含 token——token 在独立凭据文件）
	data, err := os.ReadFile(filepath.Join(nodeBootstrapDir(t, storager), "agent.token"))
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.TrimSpace(string(data)); got != "bbb.222" {
		t.Errorf("agent.token = %q, want bbb.222 (overwritten on rerun)", got)
	}
	assertNoEnvFile(t, storager)
}

func TestJoinAppliesExternalConfig(t *testing.T) {
	repo, _, storager, _ := newFakeRepo(t)
	external := filepath.Join(repo, "node.yaml")
	if err := os.WriteFile(external, []byte(minimalNodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	// --config 指向其他路径：应用为 storager/hexchora.yaml（容器挂载权威位）；
	// 命令地址覆盖声明 url（引导输入以命令为准）
	if err := joinRun(joinOpts{dir: storager, configFile: external, cpURL: "https://cp2", token: "t", agentID: extAgentID, storagerIP: "192.168.1.10"}); err != nil {
		t.Fatal(err)
	}
	configFile := filepath.Join(storager, "hexchora.yaml")
	if got := yamlValue(t, configFile, "spec", "controlPlane", "url"); got != "https://cp2" {
		t.Errorf("url = %q, want https://cp2 (external declaration applied and overridden by the command URL)", got)
	}
	if got := yamlValue(t, configFile, "spec", "agent", "backend"); got != "nvmet" {
		t.Errorf("backend = %q, want nvmet (default filled in)", got)
	}
}

func TestJoinPreservesUnknownFields(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	configFile := filepath.Join(storager, "hexchora.yaml")
	writeStateID(t, storager, "aabbccddeeff")
	// 预置带未知字段的既有配置（模拟手工编辑）
	if err := os.WriteFile(configFile, []byte(`apiVersion: hexchora.io/v1
kind: NodeConfiguration
spec:
  agent:
    diskDir: /mnt/disks
    customField: keep-me
  controlPlane:
    url: https://cp
`), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := joinRun(joinOpts{dir: storager, configFile: configFile, cpURL: "https://cp", token: "t", storagerIP: "192.168.1.10"}); err != nil {
		t.Fatal(err)
	}
	// 未知字段与手工业务键保留（非 forbid 式合并）
	if got := yamlValue(t, configFile, "spec", "agent", "customField"); got != "keep-me" {
		t.Errorf("customField = %q, want keep-me (unknown field preserved)", got)
	}
	if got := yamlValue(t, configFile, "spec", "agent", "diskDir"); got != "/mnt/disks" {
		t.Errorf("diskDir = %q, want /mnt/disks (manual key preserved)", got)
	}
	// 缺省字段补注入
	if got := yamlValue(t, configFile, "spec", "agent", "nqnBase"); got != "nqn.2026-12.com.hexchora" {
		t.Errorf("nqnBase = %q, want the default injected", got)
	}
	if got := yamlValue(t, configFile, "spec", "agent", "advertiseUrl"); got != "https://cp:4840" {
		t.Errorf("advertiseUrl = %q, want https://cp:4840 (derived default)", got)
	}
	if got := yamlValue(t, configFile, "spec", "agent", "storagerIp"); got != "192.168.1.10" {
		t.Errorf("storagerIp = %q, want 192.168.1.10 (from --storager-ip)", got)
	}
}

func TestJoinInvalidBackend(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	writeStateID(t, storager, nodeAgentID)
	bad := strings.Replace(nodeYAML, "backend: nvmet", "backend: hacker", 1)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(bad), 0o644); err != nil {
		t.Fatal(err)
	}
	err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", token: "t"})
	if err == nil || !strings.Contains(err.Error(), "invalid spec.agent.backend") {
		t.Fatalf("err = %v, want invalid backend", err)
	}
}

func TestJoinRejectsInvalidStateID(t *testing.T) {
	// 身份状态文件只接受 12 位小写 hex：旧式可读名、大写、长度不符与非法字符都拒绝。
	for name, badID := range map[string]string{
		"legacy readable": "storage-01",
		"uppercase hex":   "3F2A9C1D8B7E",
		"short hex":       "3f2a9c1d8b",
		"spaces":          "Bad Node!",
	} {
		t.Run(name, func(t *testing.T) {
			_, _, storager, _ := newFakeRepo(t)
			writeStateID(t, storager, badID)
			err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", token: "t", storagerIP: "192.168.1.10"})
			if err == nil || !strings.Contains(err.Error(), "invalid node identity") {
				t.Fatalf("err = %v, want invalid node identity", err)
			}
		})
	}
}

func TestJoinRejectsNonHexAgentIDFlag(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL: "https://192.168.1.10", token: "t", agentID: "storage-01"})
	if err == nil || !strings.Contains(err.Error(), "12 lowercase hex characters") {
		t.Fatalf("err = %v, want a 12 lowercase hex digits error", err)
	}
}

func TestJoinNvmetHostPreflightRejects(t *testing.T) {
	// 宿主前置未就绪（模块未加载 + configfs 未挂载）→ nvmet 后端 fail fast：
	// 报错列出缺失项并指路 host-prepare.sh；compose 不启动（无 docker 调用）
	_, _, storager, logFile := newFakeRepo(t)
	breakHost(t)
	writeStateID(t, storager, nodeAgentID)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", token: "t"})
	if err == nil {
		t.Fatal("unready host prerequisites must fail")
	}
	for _, want := range []string{"nvmet", "nvmet-tcp", "configfs", "host-prepare.sh"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("error is missing %q:\n%v", want, err)
		}
	}
	if _, statErr := os.Stat(logFile); statErr == nil {
		t.Error("unready host prerequisites must not start compose (docker was called)")
	}
}

func TestJoinNvmetHostPreflightTlshd(t *testing.T) {
	// tlshd 版本是数据面 TLS 的硬前置：缺失/低于 1.5.0 一律 fail fast（compose 不启动）
	cases := []struct {
		name    string
		version func() (string, error)
		want    []string
	}{
		{"missing", func() (string, error) {
			return "", fmt.Errorf("not installed (ktls-utils >= %s required)", hostcheck.TlshdMinVersion)
		}, []string{"tlshd unavailable", "1.5.0", "nvmet-host/README.md"}},
		{"old", func() (string, error) { return "1.4.9", nil },
			[]string{"tlshd version too old: 1.4.9", ">= 1.5.0"}},
		{"ok", func() (string, error) { return "1.5.0", nil }, nil},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, _, storager, logFile := newFakeRepo(t)
			old := hostcheck.HostEnvPaths.TlshdVersion
			hostcheck.HostEnvPaths.TlshdVersion = tc.version
			t.Cleanup(func() { hostcheck.HostEnvPaths.TlshdVersion = old })
			writeStateID(t, storager, nodeAgentID)
			if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
				t.Fatal(err)
			}
			err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", token: "t"})
			if tc.want == nil {
				if err != nil {
					t.Fatalf("join must succeed when tlshd is ready: %v", err)
				}
				return
			}
			if err == nil {
				t.Fatal("an unready tlshd must fail")
			}
			for _, want := range tc.want {
				if !strings.Contains(err.Error(), want) {
					t.Errorf("error is missing %q:\n%v", want, err)
				}
			}
			if _, statErr := os.Stat(logFile); statErr == nil {
				t.Error("an unready tlshd must not start compose (docker was called)")
			}
		})
	}
}

func TestJoinHostPreflightSkippedForStgt(t *testing.T) {
	// stgt/lio 后端无 nvmet 宿主前置要求：前置未就绪也照常收敛启动（iscsi compose）
	_, _, storager, logFile := newFakeRepo(t)
	breakHost(t)
	writeStateID(t, storager, nodeAgentID)
	cfg := strings.Replace(nodeYAML, "backend: nvmet", "backend: stgt", 1)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(cfg), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", token: "t"}); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(logFile)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), "iscsi compose") {
		t.Errorf("the stgt backend must use the iscsi compose: %s", data)
	}
}

func TestJoinCreatesDiskDir(t *testing.T) {
	// 盘目录回退创建（compose bind 挂载源）：声明默认 diskDir（仓库 storager_img）时 join 建出目录
	repo, _, storager, _ := newFakeRepo(t)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(minimalNodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := joinRun(joinOpts{dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"), cpURL: "https://192.168.1.10", token: "t", agentID: diskAgentID, storagerIP: "192.168.1.10"}); err != nil {
		t.Fatal(err)
	}
	if fi, err := os.Stat(filepath.Join(repo, "storager_img")); err != nil || !fi.IsDir() {
		t.Fatalf("storager_img must be created automatically: %v", err)
	}
}

func TestValidAgentID(t *testing.T) {
	for _, id := range []string{"3f2a9c1d8b7e", "000000000000", "abcdef012345"} {
		if !validate.ValidAgentID(id) {
			t.Errorf("validate.ValidAgentID(%q) = false, want true", id)
		}
	}
	for _, id := range []string{
		"storage-01", "node-01", "3F2A9C1D8B7E", "3f2a9c1d8b", "3f2a9c1d8b7e0",
		"", " 3f2a9c1d8b7e", "3f2a9c1d8b7e ", "Bad Node!", "übung host",
	} {
		if validate.ValidAgentID(id) {
			t.Errorf("validate.ValidAgentID(%q) = true, want false", id)
		}
	}
}

func TestResolveStoragerDir(t *testing.T) {
	repo, _, storager, _ := newFakeRepo(t)
	// --dir 显式
	if got, err := resolveStoragerDir(storager, ""); err != nil || got != storager {
		t.Fatalf("resolveStoragerDir(%s) = %q, %v", storager, got, err)
	}
	// 仓库根（cwd 下存在 storager/）
	t.Chdir(repo)
	if got, err := resolveStoragerDir("", ""); err != nil || got != storager {
		t.Fatalf("repo root resolution = %q, %v, want %q", got, err, storager)
	}
	// 已位于 storager 内（cwd 下存在 nvmeof/）
	t.Chdir(storager)
	if got, err := resolveStoragerDir("", ""); err != nil || got != storager {
		t.Fatalf("resolution inside storager = %q, %v, want %q", got, err, storager)
	}
	// 找不到
	t.Chdir(t.TempDir())
	if _, err := resolveStoragerDir("", ""); err == nil {
		t.Fatal("expected an error for the missing storager directory")
	}
}

func TestJoinWaitsForNvmetTokenAndRestartsHost(t *testing.T) {
	_, _, storager, logFile := newFakeRepo(t)
	writeStateID(t, storager, nodeAgentID)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	waited := false
	nvmetTokenWaiter = func(path string, timeout, interval time.Duration) error {
		waited = true
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Errorf("the old derived token must be removed, stat err = %v", err)
		}
		return os.WriteFile(path, []byte("derived.token\n"), 0o600)
	}
	if err := joinRun(joinOpts{
		dir:        storager,
		configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL:      "https://192.168.1.10",
		token:      "abc123.def456",
	}); err != nil {
		t.Fatal(err)
	}
	if !waited {
		t.Fatal("join did not wait for the nvmet-host derived token")
	}
	logData, err := os.ReadFile(logFile)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(logData), "compose --project-name hexchora-storage restart nvmet-host") {
		t.Errorf("docker call is missing restart nvmet-host: %s", logData)
	}
}

func TestJoinFailsWhenNvmetTokenNeverAppears(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	writeStateID(t, storager, nodeAgentID)
	if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	nvmetTokenWaiter = func(string, time.Duration, time.Duration) error {
		return fmt.Errorf("timed out while waiting")
	}
	err := joinRun(joinOpts{
		dir:        storager,
		configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL:      "https://192.168.1.10",
		token:      "abc123.def456",
	})
	if err == nil || !strings.Contains(err.Error(), "did not complete enroll") {
		t.Fatalf("err = %v, want agent did not complete enroll", err)
	}
}

func TestWaitForTokenFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "nvmet-host.token")
	done := make(chan error, 1)
	go func() {
		time.Sleep(30 * time.Millisecond)
		done <- os.WriteFile(path, []byte("token\n"), 0o600)
	}()
	if err := waitForTokenFile(path, time.Second, 5*time.Millisecond); err != nil {
		t.Fatalf("waitForTokenFile = %v", err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if err := waitForTokenFile(filepath.Join(t.TempDir(), "missing"), 30*time.Millisecond, 5*time.Millisecond); err == nil {
		t.Fatal("a missing file must time out")
	}
}

func TestJoinRejectsInvalidDeclarationBeforeWrite(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	t.Setenv("FAKE_DOCKER_RUN_EXIT", "3")
	err := joinRun(joinOpts{
		dir:        storager,
		configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL:      "https://192.168.1.10",
		token:      "tok",
		agentID:    fillAgentID,
		storagerIP: "192.168.1.10",
	})
	if err == nil || !strings.Contains(err.Error(), "declaration validation failed (not written)") {
		t.Fatalf("err = %v, want a pre-write validation failure", err)
	}
	if _, statErr := os.Stat(filepath.Join(storager, "hexchora.yaml")); !os.IsNotExist(statErr) {
		t.Error("hexchora.yaml was written despite the validation failure")
	}
	if _, statErr := os.Stat(filepath.Join(nodeBootstrapDir(t, storager), "agent.token")); !os.IsNotExist(statErr) {
		t.Error("the bootstrap token was written despite the validation failure")
	}
	if _, statErr := os.Stat(filepath.Join(storager, "state", "agent.id")); !os.IsNotExist(statErr) {
		t.Error("the identity state was written despite the validation failure")
	}
}

// TestJoinIPv6CPURLAndAdvertise：IPv6 控制面入口按 url.Hostname 推导，advertiseUrl
// 用 JoinHostPort 补方括号；误带的 /api/cp 在写声明前去掉。
func TestJoinIPv6CPURLAndAdvertise(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	if err := joinRun(joinOpts{
		dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL: "https://[2001:db8::1]:8443/api/cp", token: "tok.123", agentID: "112233aabbcc",
		storagerIP: "fd00:80::10",
	}); err != nil {
		t.Fatal(err)
	}
	configFile := filepath.Join(storager, "hexchora.yaml")
	if got := yamlValue(t, configFile, "spec", "controlPlane", "url"); got != "https://[2001:db8::1]:8443" {
		t.Errorf("controlPlane.url = %q", got)
	}
	if got := yamlValue(t, configFile, "spec", "agent", "advertiseUrl"); got != "https://[2001:db8::1]:4840" {
		t.Errorf("advertiseUrl = %q", got)
	}
	if got := yamlValue(t, configFile, "spec", "agent", "storagerIp"); got != "fd00:80::10" {
		t.Errorf("storagerIp = %q", got)
	}
}

// TestNewNodeDeclarationQuotesPaths：生成模板经 yaml.Marshal，路径里的 #/: 不破坏结构。
func TestNewNodeDeclarationQuotesPaths(t *testing.T) {
	diskDir := "/tmp/a # b: c"
	data, err := newNodeDeclaration("https://cp.example.com/proxy", diskDir, "192.168.1.10")
	if err != nil {
		t.Fatal(err)
	}
	var root yaml.Node
	if err := yaml.Unmarshal(data, &root); err != nil {
		t.Fatalf("generated YAML does not parse: %v\n%s", err, data)
	}
	if got := nodeValue(&root, "spec", "agent", "diskDir"); got != diskDir {
		t.Fatalf("diskDir = %q, want %q", got, diskDir)
	}
	if got := nodeValue(&root, "spec", "agent", "storagerIp"); got != "192.168.1.10" {
		t.Fatalf("storagerIp = %q, want 192.168.1.10", got)
	}
	if got := nodeValue(&root, "metadata"); got != "" {
		t.Fatalf("generated declaration must not carry metadata, got %q", got)
	}
}

func TestJoinRequiresStoragerIPForNvmet(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	configFile := filepath.Join(storager, "hexchora.yaml")
	err := joinRun(joinOpts{
		dir: storager, configFile: configFile,
		cpURL: "https://192.168.1.10", token: "tok", agentID: nodeAgentID,
	})
	if err == nil || !strings.Contains(err.Error(), "--storager-ip") {
		t.Fatalf("err = %v, want --storager-ip guidance for a new nvmet declaration", err)
	}
	withoutIP := strings.Replace(nodeYAML, "    storagerIp: 192.168.1.10\n", "", 1)
	if err := os.WriteFile(configFile, []byte(withoutIP), 0o644); err != nil {
		t.Fatal(err)
	}
	writeStateID(t, storager, nodeAgentID)
	err = joinRun(joinOpts{
		dir: storager, configFile: configFile,
		cpURL: "https://192.168.1.10", token: "tok",
	})
	if err == nil || !strings.Contains(err.Error(), "missing spec.agent.storagerIp") {
		t.Fatalf("err = %v, want missing spec.agent.storagerIp", err)
	}
}

func TestJoinIscsiBackendAllowsMissingStoragerIP(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	configFile := filepath.Join(storager, "hexchora.yaml")
	cfg := strings.Replace(nodeYAML, "backend: nvmet", "backend: stgt", 1)
	cfg = strings.Replace(cfg, "    storagerIp: 192.168.1.10\n", "", 1)
	if err := os.WriteFile(configFile, []byte(cfg), 0o644); err != nil {
		t.Fatal(err)
	}
	writeStateID(t, storager, nodeAgentID)
	if err := joinRun(joinOpts{
		dir: storager, configFile: configFile,
		cpURL: "https://192.168.1.10", token: "tok",
	}); err != nil {
		t.Fatal(err)
	}
	if got := yamlValue(t, configFile, "spec", "agent", "storagerIp"); got != "" {
		t.Errorf("storagerIp = %q, want empty for stgt", got)
	}
}

func TestJoinRejectsInvalidStoragerIP(t *testing.T) {
	for _, bad := range []string{"fe80::1%eth0", "::ffff:192.168.1.10", "host", "::", "::1", "fe80::1", "ff02::1"} {
		_, _, storager, _ := newFakeRepo(t)
		writeStateID(t, storager, nodeAgentID)
		if err := os.WriteFile(filepath.Join(storager, "hexchora.yaml"), []byte(nodeYAML), 0o644); err != nil {
			t.Fatal(err)
		}
		err := joinRun(joinOpts{
			dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"),
			cpURL: "https://192.168.1.10", token: "tok", storagerIP: bad,
		})
		if err == nil {
			t.Fatalf("storagerIP %q must be rejected", bad)
		}
	}
}

func TestJoinStoragerIPFlagOverridesDeclaration(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	configFile := filepath.Join(storager, "hexchora.yaml")
	if err := os.WriteFile(configFile, []byte(nodeYAML), 0o644); err != nil {
		t.Fatal(err)
	}
	writeStateID(t, storager, nodeAgentID)
	if err := joinRun(joinOpts{
		dir: storager, configFile: configFile, cpURL: "https://192.168.1.10",
		token: "tok", storagerIP: "fd00:80::10",
	}); err != nil {
		t.Fatal(err)
	}
	if got := yamlValue(t, configFile, "spec", "agent", "storagerIp"); got != "fd00:80::10" {
		t.Errorf("storagerIp = %q, want fd00:80::10", got)
	}
}

func TestJoinIPv6ControlPlanePreservesBrackets(t *testing.T) {
	for _, tc := range []struct {
		name       string
		cpURL      string
		wantURL    string
		wantAdvert string
	}{
		{
			name:       "default port derived from IPv6 host",
			cpURL:      "https://[fd00:80::2]",
			wantURL:    "https://[fd00:80::2]",
			wantAdvert: "https://[fd00:80::2]:4840",
		},
		{
			name:       "custom management port kept on controlPlane.url",
			cpURL:      "https://[fd00:80::2]:8443",
			wantURL:    "https://[fd00:80::2]:8443",
			wantAdvert: "https://[fd00:80::2]:4840",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, _, storager, _ := newFakeRepo(t)
			if err := joinRun(joinOpts{
				dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"),
				cpURL: tc.cpURL, token: "tok", agentID: nodeAgentID, storagerIP: "fd00:80::10",
			}); err != nil {
				t.Fatal(err)
			}
			configFile := filepath.Join(storager, "hexchora.yaml")
			for path, want := range map[string]string{
				"spec/controlPlane/url":   tc.wantURL,
				"spec/agent/advertiseUrl": tc.wantAdvert,
				"spec/agent/storagerIp":   "fd00:80::10",
			} {
				if got := yamlValue(t, configFile, strings.Split(path, "/")...); got != want {
					t.Errorf("%s = %q, want %q", path, got, want)
				}
			}
		})
	}
}

func TestJoinRejectsUnbracketedIPv6ControlPlaneURL(t *testing.T) {
	_, _, storager, _ := newFakeRepo(t)
	err := joinRun(joinOpts{
		dir: storager, configFile: filepath.Join(storager, "hexchora.yaml"),
		cpURL: "https://fd00:80::2", token: "tok", agentID: nodeAgentID, storagerIP: "fd00:80::10",
	})
	if err == nil || !strings.Contains(err.Error(), "bracket") {
		t.Fatalf("err = %v, want bracket guidance for unbracketed IPv6 cp-url", err)
	}
}
