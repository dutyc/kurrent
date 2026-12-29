// 部署记录与状态根解析：记录往返/校验、优先级、仓库迁移与旧项目名归一化。
package deploy

import (
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"hexchora/cli/internal/fsx"
)

// fakeDeployRepo 构造最小仓库布局与隔离的部署记录/状态根环境。
func fakeDeployRepo(t *testing.T) string {
	t.Helper()
	home := t.TempDir()
	oldHome := fsx.UserHomeDir
	fsx.UserHomeDir = func() string { return home }
	t.Cleanup(func() { fsx.UserHomeDir = oldHome })
	t.Setenv("HEXCHORA_STATE_DIR", t.TempDir())
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", filepath.Join(home, "deployment.yaml"))
	repo := t.TempDir()
	for _, d := range []string{"control_plane/state", "storager"} {
		if err := os.MkdirAll(filepath.Join(repo, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	return repo
}

func TestDeploymentRecordRoundTrip(t *testing.T) {
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", filepath.Join(t.TempDir(), "deployment.yaml"))

	rec := &DeploymentRecord{
		RepoRoot: "/srv/hexchora", StateDir: "/home/u/.local/state/hexchora",
		Roles: DeploymentRoles{ControlPlane: true, Storage: true}, Status: StatusReady,
	}
	if err := WriteDeploymentRecord(rec); err != nil {
		t.Fatal(err)
	}
	got, err := ReadDeploymentRecord(rec.StateDir)
	if err != nil {
		t.Fatal(err)
	}
	if got == nil || got.Project != DefaultComposeProject || got.StorageProject != DefaultStorageProject {
		t.Fatalf("record = %+v, want pinned default projects", got)
	}
	if got.Roles != rec.Roles || got.Status != StatusReady || got.RepoRoot != rec.RepoRoot {
		t.Fatalf("record round-trip mismatch: %+v", got)
	}
	if got.UpdatedAt == "" {
		t.Error("updatedAt should be set")
	}
}

func TestDeploymentRecordRejectsRelativePaths(t *testing.T) {
	path := filepath.Join(t.TempDir(), "deployment.yaml")
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", path)
	body := "apiVersion: hexchora.io/v1\nkind: DeploymentRecord\nrepoRoot: relative/repo\nstateDir: /abs/state\n"
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := ReadDeploymentRecord("/abs/state"); err == nil || !strings.Contains(err.Error(), "absolute") {
		t.Fatalf("err = %v, want absolute path rejection", err)
	}
}

func TestResolveDeploymentPrecedence(t *testing.T) {
	repo := fakeDeployRepo(t)
	recordFile := os.Getenv("HEXCHORA_DEPLOYMENT_FILE")
	stateFromEnv := os.Getenv("HEXCHORA_STATE_DIR")

	// --state-dir 显式优先于环境变量与记录
	explicit := t.TempDir()
	q, err := ResolveDeployment(repo, explicit)
	if err != nil {
		t.Fatal(err)
	}
	if q.StateDir != explicit {
		t.Fatalf("state = %q, want explicit %q", q.StateDir, explicit)
	}

	// 环境变量给出的状态根下读取记录
	recorded := t.TempDir()
	t.Setenv("HEXCHORA_STATE_DIR", recorded)
	rec := &DeploymentRecord{
		RepoRoot: repo, StateDir: recorded,
		Roles: DeploymentRoles{ControlPlane: true}, Status: StatusReady,
	}
	if err := WriteDeploymentRecord(rec); err != nil {
		t.Fatal(err)
	}
	q, err = ResolveDeployment(repo, "")
	if err != nil {
		t.Fatal(err)
	}
	if q.StateDir != recorded || q.Record == nil {
		t.Fatalf("state = %q record=%v, want recorded %q", q.StateDir, q.Record, recorded)
	}

	// 无记录无环境变量：root 使用系统缺省 /var/lib/hexchora
	if err := os.Remove(recordFile); err != nil {
		t.Fatal(err)
	}
	oldUID := effectiveUID
	effectiveUID = func() int { return 0 }
	t.Cleanup(func() { effectiveUID = oldUID })
	t.Setenv("HEXCHORA_STATE_DIR", "")
	q, err = ResolveDeployment(repo, "")
	if err != nil {
		t.Fatal(err)
	}
	if q.StateDir != DefaultStateRoot {
		t.Fatalf("state = %q, want system default %q", q.StateDir, DefaultStateRoot)
	}
	t.Setenv("HEXCHORA_STATE_DIR", stateFromEnv)
}

func TestConfigFileFollowsStateRoot(t *testing.T) {
	repo := t.TempDir()
	system := DeployQuery{RepoRoot: repo, StateDir: DefaultStateRoot}
	if got, want := system.ConfigFile(), filepath.Join(SystemConfigDir, "hexchora.yaml"); got != want {
		t.Fatalf("system config = %q, want %q", got, want)
	}
	lab := DeployQuery{RepoRoot: repo, StateDir: t.TempDir()}
	if got, want := lab.ConfigFile(), filepath.Join(repo, "control_plane", "hexchora.yaml"); got != want {
		t.Fatalf("lab config = %q, want %q", got, want)
	}
	override := filepath.Join(t.TempDir(), "custom.yaml")
	t.Setenv("HEXCHORA_CONFIG_FILE", override)
	if got := lab.ConfigFile(); got != override {
		t.Fatalf("config override = %q, want %q", got, override)
	}
}

func TestAdoptLegacyDeploymentRecord(t *testing.T) {
	home := t.TempDir()
	oldHome := fsx.UserHomeDir
	fsx.UserHomeDir = func() string { return home }
	t.Cleanup(func() { fsx.UserHomeDir = oldHome })
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	state := t.TempDir()
	legacyDir := filepath.Join(home, ".hexchora")
	if err := os.MkdirAll(legacyDir, 0o700); err != nil {
		t.Fatal(err)
	}
	body := "apiVersion: hexchora.io/v1\nkind: DeploymentRecord\nrepoRoot: /srv/hexchora\nstateDir: " + state + "\n"
	if err := os.WriteFile(filepath.Join(legacyDir, "deployment.yaml"), []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	adopted, err := AdoptLegacyDeploymentRecord(state)
	if err != nil {
		t.Fatal(err)
	}
	if !adopted {
		t.Fatal("expected the legacy record to be adopted")
	}
	if _, err := os.Stat(filepath.Join(state, "deployment.yaml")); err != nil {
		t.Fatalf("target record missing: %v", err)
	}
	if _, err := os.Stat(filepath.Join(legacyDir, "deployment.yaml")); !os.IsNotExist(err) {
		t.Fatalf("legacy record still present: %v", err)
	}
}

func TestAdoptLegacyDeploymentRecordLeavesOtherDeployment(t *testing.T) {
	home := t.TempDir()
	oldHome := fsx.UserHomeDir
	fsx.UserHomeDir = func() string { return home }
	t.Cleanup(func() { fsx.UserHomeDir = oldHome })
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	state := t.TempDir()
	legacyDir := filepath.Join(home, ".hexchora")
	if err := os.MkdirAll(legacyDir, 0o700); err != nil {
		t.Fatal(err)
	}
	legacy := filepath.Join(legacyDir, "deployment.yaml")
	body := "apiVersion: hexchora.io/v1\nkind: DeploymentRecord\nrepoRoot: /srv/hexchora\nstateDir: /srv/other-state\n"
	if err := os.WriteFile(legacy, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}

	oldStderr := os.Stderr
	read, write, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	os.Stderr = write
	adopted, err := AdoptLegacyDeploymentRecord(state)
	write.Close()
	os.Stderr = oldStderr
	out, _ := io.ReadAll(read)
	if err != nil {
		t.Fatal(err)
	}
	if adopted {
		t.Fatal("adopted a record that belongs to another state root")
	}
	if !strings.Contains(string(out), "leaving it in place") {
		t.Fatalf("no explicit warning for the other deployment: %q", out)
	}
	if _, err := os.Stat(legacy); err != nil {
		t.Fatalf("legacy record was removed: %v", err)
	}
}

func TestRemoveLegacyDeploymentRecord(t *testing.T) {
	home := t.TempDir()
	oldHome := fsx.UserHomeDir
	fsx.UserHomeDir = func() string { return home }
	t.Cleanup(func() { fsx.UserHomeDir = oldHome })
	legacyDir := filepath.Join(home, ".hexchora")
	if err := os.MkdirAll(legacyDir, 0o700); err != nil {
		t.Fatal(err)
	}
	legacy := filepath.Join(legacyDir, "deployment.yaml")
	state := t.TempDir()
	write := func(stateDir string) {
		body := "apiVersion: hexchora.io/v1\nkind: DeploymentRecord\nrepoRoot: /srv/hexchora\nstateDir: " + stateDir + "\n"
		if err := os.WriteFile(legacy, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
	}

	write("/srv/other-state")
	removed, err := RemoveLegacyDeploymentRecord(state)
	if err != nil {
		t.Fatal(err)
	}
	if removed {
		t.Fatal("removed a record that belongs to another state root")
	}
	if _, err := os.Stat(legacy); err != nil {
		t.Fatalf("legacy record was removed: %v", err)
	}

	write(state)
	removed, err = RemoveLegacyDeploymentRecord(state)
	if err != nil {
		t.Fatal(err)
	}
	if !removed {
		t.Fatal("matching legacy record was not removed")
	}
	if _, err := os.Stat(legacy); !os.IsNotExist(err) {
		t.Fatalf("legacy record still present: %v", err)
	}

	removed, err = RemoveLegacyDeploymentRecord(state)
	if err != nil || removed {
		t.Fatalf("absent record: removed=%v err=%v", removed, err)
	}
}

func TestAssertStateRootPlacementRejectsHome(t *testing.T) {
	home := t.TempDir()
	oldHome := fsx.UserHomeDir
	fsx.UserHomeDir = func() string { return home }
	t.Cleanup(func() { fsx.UserHomeDir = oldHome })
	state := filepath.Join(home, ".local", "state", "hexchora")
	if err := AssertStateRootPlacement(state, false); err == nil || !strings.Contains(err.Error(), "home directory") {
		t.Fatalf("err = %v, want a home-directory rejection", err)
	}
	if err := AssertStateRootPlacement(state, true); err != nil {
		t.Fatalf("allowHome = %v", err)
	}
}

func TestResolveStateRootRequiresExplicitPathForNonRoot(t *testing.T) {
	oldUID := effectiveUID
	effectiveUID = func() int { return 1000 }
	t.Cleanup(func() { effectiveUID = oldUID })
	t.Setenv("HEXCHORA_STATE_DIR", "")
	if _, err := ResolveStateRoot(""); err == nil || !strings.Contains(err.Error(), DefaultStateRoot) {
		t.Fatalf("err = %v, want a default-root explanation", err)
	}
}

func TestReadDeploymentRecordRejectsStateMismatch(t *testing.T) {
	path := filepath.Join(t.TempDir(), "deployment.yaml")
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", path)
	body := "apiVersion: hexchora.io/v1\nkind: DeploymentRecord\nrepoRoot: /srv/hexchora\nstateDir: /var/lib/hexchora\n"
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := ReadDeploymentRecord("/srv/other"); err == nil || !strings.Contains(err.Error(), "stateDir") {
		t.Fatalf("err = %v, want a stateDir mismatch error", err)
	}
}

func TestResolveRepoRootUsesRecordBeforeCwd(t *testing.T) {
	repo := fakeDeployRepo(t)
	rec := &DeploymentRecord{
		RepoRoot: repo, StateDir: os.Getenv("HEXCHORA_STATE_DIR"),
		Roles: DeploymentRoles{}, Status: StatusReady,
	}
	if err := WriteDeploymentRecord(rec); err != nil {
		t.Fatal(err)
	}
	t.Chdir(t.TempDir())
	got, err := ResolveRepoRoot("")
	if err != nil {
		t.Fatal(err)
	}
	if got != repo {
		t.Fatalf("ResolveRepoRoot = %q, want record repo %q", got, repo)
	}
}

func TestResolveDeploymentRelocation(t *testing.T) {
	oldRepo := fakeDeployRepo(t)
	state := os.Getenv("HEXCHORA_STATE_DIR")
	if err := WriteDeploymentRecord(&DeploymentRecord{
		RepoRoot: oldRepo, StateDir: state, Roles: DeploymentRoles{ControlPlane: true},
		Status: StatusReady,
	}); err != nil {
		t.Fatal(err)
	}
	// 新 checkout：显式传入新仓库根，状态根沿用记录（--dir <new-checkout>）
	newRepo := t.TempDir()
	for _, d := range []string{"control_plane", "storager"} {
		if err := os.MkdirAll(filepath.Join(newRepo, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	q, err := ResolveDeployment(newRepo, "")
	if err != nil {
		t.Fatal(err)
	}
	if q.RepoRoot != newRepo || q.StateDir != state {
		t.Fatalf("q = %+v, want repo=%s state=%s", q, newRepo, state)
	}
	if q.Record == nil || q.Record.RepoRoot != oldRepo {
		t.Fatal("the old record should be visible so init can detect relocation")
	}
}

func TestNormalizeComposeProject(t *testing.T) {
	cases := map[string]string{
		"Hexchora":           "hexchora",
		"My Repo!":          "myrepo",
		"hexchora-2":         "hexchora-2",
		"---weird.name":     "weirdname",
		"__hidden":          "hidden",
		"repo/with/slashes": "repowithslashes",
		"UPPER_case-123":    "upper_case-123",
	}
	for in, want := range cases {
		if got := NormalizeComposeProject(in); got != want {
			t.Errorf("NormalizeComposeProject(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestComposeEnvDefaults(t *testing.T) {
	repo := fakeDeployRepo(t)
	t.Setenv("HEXCHORA_STATE_DIR", "/srv/state")
	t.Setenv("HEXCHORA_HTTPS_PORT", "")
	q, err := ResolveDeployment(repo, "")
	if err != nil {
		t.Fatal(err)
	}
	env := q.ComposeEnv()
	if !containsKV(env, "HEXCHORA_STATE_DIR=/srv/state") || !containsKV(env, "HEXCHORA_HTTPS_PORT=443") ||
		!containsKV(env, "HEXCHORA_CONFIG_FILE="+filepath.Join(repo, "control_plane", "hexchora.yaml")) ||
		!containsKV(env, "HEXCHORA_CA_MASTER_KEY_FILE="+q.MasterKeyFile()) {
		t.Fatalf("env = %v", env)
	}
}

func TestMasterKeyFileFollowsStateRoot(t *testing.T) {
	home := t.TempDir()
	oldHome := fsx.UserHomeDir
	fsx.UserHomeDir = func() string { return home }
	t.Cleanup(func() { fsx.UserHomeDir = oldHome })
	t.Setenv("HEXCHORA_CA_MASTER_KEY_FILE", "")

	system := DeployQuery{RepoRoot: "/repo", StateDir: DefaultStateRoot}
	if got, want := system.MasterKeyFile(), filepath.Join(SystemConfigDir, "ca-master.key"); got != want {
		t.Fatalf("system key = %q, want %q", got, want)
	}
	lab := DeployQuery{RepoRoot: "/repo", StateDir: filepath.Join(home, "state")}
	if got, want := lab.MasterKeyFile(), filepath.Join(home, ".config", "hexchora", "ca-master.key"); got != want {
		t.Fatalf("lab key = %q, want %q", got, want)
	}
	override := filepath.Join(t.TempDir(), "custom.key")
	t.Setenv("HEXCHORA_CA_MASTER_KEY_FILE", override)
	if got := lab.MasterKeyFile(); got != override {
		t.Fatalf("override key = %q, want %q", got, override)
	}
	if got := system.MasterKeyFile(); got != override {
		t.Fatalf("system override key = %q, want %q", got, override)
	}
}

func containsKV(env []string, want string) bool {
	for _, kv := range env {
		if kv == want {
			return true
		}
	}
	return false
}
