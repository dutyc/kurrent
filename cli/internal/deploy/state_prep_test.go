// 状态根准备：目录权限、种子文件、属主/可写性、WebUI 构建预检、旧状态检测与
// 逐文件校验迁移。
package deploy

import (
	"hexchora/cli/internal/fsx"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

func TestPrepareControlPlaneState(t *testing.T) {
	stateRoot := t.TempDir()
	paths := NewControlPlanePaths(stateRoot)
	if err := PrepareControlPlaneState(paths); err != nil {
		t.Fatal(err)
	}
	for _, dir := range []string{paths.Root, paths.State, paths.Bootstrap} {
		fi, err := os.Stat(dir)
		if err != nil {
			t.Fatalf("%s: %v", dir, err)
		}
		if fi.Mode().Perm() != 0o700 {
			t.Errorf("%s mode = %04o, want 0700", dir, fi.Mode().Perm())
		}
	}
	for _, file := range []string{
		filepath.Join(paths.Dnsmasq, "dnsmasq.conf"),
		filepath.Join(paths.Dnsmasq, "dhcp-hosts.conf"),
		filepath.Join(paths.Dnsmasq, "dnsmasq.leases"),
	} {
		if !fsx.FileExists(file) {
			t.Errorf("seed file missing: %s", file)
		}
	}
	if !fsx.IsDir(filepath.Join(paths.State, "certs")) || !fsx.IsDir(filepath.Join(paths.State, "pki", "nginx")) {
		t.Error("nginx/control-plane derived directories should exist before compose up")
	}

}

func TestPrepareStoragerState(t *testing.T) {
	paths := NewStoragerPaths(t.TempDir(), "aabbccddeeff")
	if err := PrepareStoragerState(paths); err != nil {
		t.Fatal(err)
	}
	for _, dir := range []string{paths.State, paths.Bootstrap, paths.AgentPKI, paths.NvmetPKI, paths.Certs} {
		fi, err := os.Stat(dir)
		if err != nil {
			t.Fatalf("%s: %v", dir, err)
		}
		if fi.Mode().Perm() != 0o700 {
			t.Errorf("%s mode = %04o, want 0700", dir, fi.Mode().Perm())
		}
	}
	if paths.AgentPKI != filepath.Join(paths.PKI, "agent-aabbccddeeff") {
		t.Fatalf("agentPKI = %s", paths.AgentPKI)
	}
	lio, err := os.Stat(paths.LioTarget)
	if err != nil {
		t.Fatalf("lio-target: %v", err)
	}
	if lio.Mode().Perm() != 0o755 {
		t.Errorf("lio-target mode = %04o, want 0755", lio.Mode().Perm())
	}
	saveconfig, err := os.Stat(paths.LioSaveconfig)
	if err != nil {
		t.Fatalf("lio saveconfig: %v", err)
	}
	if saveconfig.Mode().Perm() != 0o600 {
		t.Errorf("lio saveconfig mode = %04o, want 0600", saveconfig.Mode().Perm())
	}
	if data, err := os.ReadFile(paths.LioSaveconfig); err != nil || string(data) != "{}\n" {
		t.Errorf("lio saveconfig = %q, err = %v", data, err)
	}
}

func TestAssertRecordedStatePresent(t *testing.T) {
	stateRoot := filepath.Join(t.TempDir(), "gone")
	q := DeployQuery{StateDir: stateRoot}
	if err := AssertRecordedStatePresent(q); err != nil {
		t.Fatalf("no record should pass: %v", err)
	}
	q.Record = &DeploymentRecord{StateDir: stateRoot}
	err := AssertRecordedStatePresent(q)
	if err == nil || !strings.Contains(err.Error(), "no longer exists") {
		t.Fatalf("err = %v, want missing state root rejection", err)
	}
	if err := os.MkdirAll(stateRoot, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := AssertRecordedStatePresent(q); err != nil {
		t.Fatalf("existing state root should pass: %v", err)
	}
}

func TestAssertOwnedAndWritableRejectsForeignOwner(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state")
	if err := os.Mkdir(path, 0o700); err != nil {
		t.Fatal(err)
	}
	oldUID := effectiveUID
	effectiveUID = func() int { return os.Geteuid() + 1 }
	t.Cleanup(func() { effectiveUID = oldUID })

	err := AssertOwnedAndWritable(path)
	if err == nil || !strings.Contains(err.Error(), "sudo chown -R") {
		t.Fatalf("err = %v, want chown remediation", err)
	}
}

func TestControlPlaneBuildReady(t *testing.T) {
	repo := t.TempDir()
	err := ControlPlaneBuildReady(repo)
	if err == nil || !strings.Contains(err.Error(), "npm ci && npm run build") {
		t.Fatalf("err = %v, want build remediation", err)
	}
	dist := filepath.Join(repo, "webui", "app", "dist")
	if err := os.MkdirAll(dist, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dist, "index.html"), []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := ControlPlaneBuildReady(repo); err != nil {
		t.Fatal(err)
	}
	oldUID := effectiveUID
	effectiveUID = func() int { return os.Geteuid() + 1 }
	t.Cleanup(func() { effectiveUID = oldUID })
	if err := ControlPlaneBuildReady(repo); err == nil || !strings.Contains(err.Error(), "sudo rm -rf") {
		t.Fatalf("err = %v, want root-owned dist remediation", err)
	}
}

func TestDetectLegacyState(t *testing.T) {
	repo := t.TempDir()
	// 空目录不算旧状态（失败重跑残留）
	if err := os.MkdirAll(filepath.Join(repo, "control_plane", "state"), 0o755); err != nil {
		t.Fatal(err)
	}
	if DetectLegacyControlPlaneState(repo).Present() {
		t.Fatal("empty state directory should not count as legacy")
	}
	if err := os.WriteFile(filepath.Join(repo, "control_plane", "state", "workers.yml"), []byte("workers: {}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := DetectLegacyControlPlaneState(repo); !got.Present() || len(got.Paths()) == 0 {
		t.Fatal("non-empty state directory should be detected")
	}
	storager := filepath.Join(repo, "storager")
	if err := os.MkdirAll(filepath.Join(storager, "bootstrap"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(storager, "bootstrap", "agent.token"), []byte("t"), 0o600); err != nil {
		t.Fatal(err)
	}
	if !DetectLegacyStorageState(storager).Present() {
		t.Fatal("legacy bootstrap should be detected")
	}
}

func TestCopyTreeVerified(t *testing.T) {
	src := t.TempDir()
	sub := filepath.Join(src, "pki", "users")
	if err := os.MkdirAll(sub, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(sub, "client.key"), []byte("secret"), 0o600); err != nil {
		t.Fatal(err)
	}
	dst := filepath.Join(t.TempDir(), "copy")
	if err := copyTreeVerified(src, dst); err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(filepath.Join(dst, "pki", "users", "client.key"))
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "secret" {
		t.Fatalf("content = %q", got)
	}
	if fi, _ := os.Stat(filepath.Join(dst, "pki", "users", "client.key")); fi.Mode().Perm() != 0o600 {
		t.Errorf("mode = %04o, want 0600", fi.Mode().Perm())
	}

	// 符号链接拒绝（迁移不接受可指向任意位置的链接）
	if err := os.Symlink(filepath.Join(sub, "client.key"), filepath.Join(src, "link.key")); err != nil {
		t.Fatal(err)
	}
	if err := copyTreeVerified(src, filepath.Join(t.TempDir(), "copy2")); err == nil || !strings.Contains(err.Error(), "symlink") {
		t.Fatalf("err = %v, want symlink rejection", err)
	}
}

func TestCopyFileReplacesReadOnlyDestination(t *testing.T) {
	src := filepath.Join(t.TempDir(), "src")
	if err := os.WriteFile(src, []byte("new"), 0o600); err != nil {
		t.Fatal(err)
	}
	dst := filepath.Join(t.TempDir(), "dst")
	if err := os.WriteFile(dst, []byte("old"), 0o600); err != nil {
		t.Fatal(err)
	}
	// 模拟容器以 root 重写的目标：当前用户不可写，但目录可写（可 unlink）
	if err := os.Chmod(dst, 0o400); err != nil {
		t.Fatal(err)
	}
	if err := copyFile(src, dst, 0o600); err != nil {
		t.Fatalf("resume copy should replace an unwritable destination: %v", err)
	}
	got, err := os.ReadFile(dst)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "new" {
		t.Fatalf("content = %q, want new", got)
	}
}

func TestRemoveLegacyStateKeepsExamples(t *testing.T) {
	repo := t.TempDir()
	cp := LegacyControlPlanePaths(repo)
	if err := PrepareControlPlaneState(cp); err != nil {
		t.Fatal(err)
	}
	example := filepath.Join(repo, "dnsmasq", "dnsmasq.conf.example")
	if err := os.MkdirAll(filepath.Dir(example), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(example, []byte("# example\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := RemoveLegacyControlPlaneState(repo); err != nil {
		t.Fatal(err)
	}
	if fsx.IsDir(cp.State) || fsx.FileExists(filepath.Join(repo, "dnsmasq", "dnsmasq.conf")) {
		t.Error("legacy runtime state should be removed")
	}
	if !fsx.FileExists(example) {
		t.Error("tracked example files must be kept")
	}
}

func TestLegacyPreflightPathsIncludeStorageState(t *testing.T) {
	repo := t.TempDir()
	write := func(rel string) {
		t.Helper()
		p := filepath.Join(repo, rel)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte("x\n"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	write(filepath.Join("control_plane", "state", "workers.yml"))
	write(filepath.Join("storager", "bootstrap", "nvmet-host.token"))
	write(filepath.Join("storager", "agent", "logs", "nvmet-credentials.json"))

	got := LegacyPreflightPaths(DeployQuery{RepoRoot: repo}, DetectLegacyControlPlaneState(repo))
	for _, want := range []string{
		filepath.Join(repo, "control_plane", "state"),
		filepath.Join(repo, "storager", "bootstrap"),
		filepath.Join(repo, "storager", "agent", "logs"),
	} {
		found := false
		for _, p := range got {
			if p == want {
				found = true
			}
		}
		if !found {
			t.Errorf("preflight paths %v missing %s (storage state is migrated by init too)", got, want)
		}
	}
}

func TestAssertStorageTargetAdoptable(t *testing.T) {
	repo := t.TempDir()
	storagerDir := filepath.Join(repo, "storager")
	stateRoot := t.TempDir()
	q := DeployQuery{RepoRoot: repo, StateDir: stateRoot}
	if err := os.MkdirAll(filepath.Join(stateRoot, "control-plane", "state"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(stateRoot, "control-plane", "state", "hexchora.db"), []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := AssertStorageTargetAdoptable(storagerDir, q); err != nil {
		t.Fatalf("control-plane state must not block storage adoption: %v", err)
	}

	target := filepath.Join(stateRoot, "storager")
	if err := os.MkdirAll(filepath.Join(target, "state"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(target, "state", "agent.id"), []byte("abc\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := AssertStorageTargetAdoptable(storagerDir, q); err == nil || !strings.Contains(err.Error(), "already contains data") {
		t.Fatalf("unrelated storage data must be rejected: %v", err)
	}

	if err := os.WriteFile(filepath.Join(target, stateMigrationMarker),
		[]byte(`{"stateDir":"/other"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := AssertStorageTargetAdoptable(storagerDir, q); err == nil {
		t.Fatal("marker for another state root must not authorize adoption")
	}
	if err := MarkStorageMigration(q); err != nil {
		t.Fatal(err)
	}
	if err := AssertStorageTargetAdoptable(storagerDir, q); err != nil {
		t.Fatalf("marked interrupted migration must be resumable: %v", err)
	}
	moved := q
	moved.RepoRoot = t.TempDir()
	if err := AssertStorageTargetAdoptable(storagerDir, moved); err != nil {
		t.Fatalf("a relocated checkout must keep the marker valid: %v", err)
	}
	if err := ClearStorageMigration(moved); err != nil {
		t.Fatalf("cleanup after repository relocation failed: %v", err)
	}
	// 迁移成功后清理不能因 marker 内容损坏而失败
	if err := os.WriteFile(filepath.Join(target, stateMigrationMarker), []byte("not-json"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := ClearStorageMigration(q); err != nil {
		t.Fatalf("cleanup of a corrupt marker must not fail: %v", err)
	}
	if err := AssertStorageTargetAdoptable(storagerDir, q); err == nil {
		t.Fatal("cleared marker must restore the non-empty rejection")
	}

	// A copy that matches the legacy source is resumable without a marker,
	// and a pre-provisioned CP trust anchor is not treated as storage data.
	if err := os.MkdirAll(filepath.Join(storagerDir, "state"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(storagerDir, "state", "agent.id"), []byte("same\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(target, "state", "agent.id"), []byte("same\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(target, "certs"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(target, "certs", "cp-ca.crt"), []byte("ca"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := AssertStorageTargetAdoptable(storagerDir, q); err != nil {
		t.Fatalf("identical legacy copies must be adoptable: %v", err)
	}
	if err := os.WriteFile(filepath.Join(target, "state", "agent.id"), []byte("different\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := AssertStorageTargetAdoptable(storagerDir, q); err == nil {
		t.Fatal("divergent storage data must be rejected")
	}
}

func TestAssertControlPlaneTargetAdoptable(t *testing.T) {
	repo := t.TempDir()
	stateRoot := t.TempDir()
	q := DeployQuery{RepoRoot: repo, StateDir: stateRoot}
	legacyState := filepath.Join(repo, "control_plane", "state")
	for _, dir := range []string{legacyState, filepath.Join(repo, "dnsmasq")} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(legacyState, "workers.yml"),
		[]byte("workers: {}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(repo, "dnsmasq", "dnsmasq.conf"),
		[]byte("# legacy\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	// 共享状态根里的存储状态不阻止控制面迁移
	storageState := filepath.Join(stateRoot, "storager", "state")
	if err := os.MkdirAll(storageState, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(storageState, "agent.id"), []byte("abc\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := AssertControlPlaneTargetAdoptable(repo, q); err != nil {
		t.Fatalf("storage state must not block control-plane adoption: %v", err)
	}

	target := filepath.Join(stateRoot, "control-plane")
	targetState := filepath.Join(target, "state")
	if err := os.MkdirAll(targetState, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(targetState, "hexchora.db"), []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := AssertControlPlaneTargetAdoptable(repo, q); err == nil ||
		!strings.Contains(err.Error(), "already contains data") {
		t.Fatalf("unrelated control-plane data must be rejected: %v", err)
	}
	if err := MarkControlPlaneMigration(q); err != nil {
		t.Fatal(err)
	}
	if err := AssertControlPlaneTargetAdoptable(repo, q); err != nil {
		t.Fatalf("marked interrupted migration must be resumable: %v", err)
	}
	moved := q
	moved.RepoRoot = t.TempDir()
	if err := AssertControlPlaneTargetAdoptable(moved.RepoRoot, moved); err != nil {
		t.Fatalf("a relocated checkout must keep the marker valid: %v", err)
	}
	if err := ClearControlPlaneMigration(moved); err != nil {
		t.Fatalf("cleanup after repository relocation failed: %v", err)
	}
	if err := os.WriteFile(controlPlaneMigrationMarkerPath(q), []byte("not-json"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := ClearControlPlaneMigration(q); err != nil {
		t.Fatalf("cleanup of a corrupt marker must not fail: %v", err)
	}
	if err := AssertControlPlaneTargetAdoptable(repo, q); err == nil {
		t.Fatal("cleared marker must restore the non-empty rejection")
	}

	// 与旧控制面源逐文件一致的中断副本可继续，缺少或改写的文件必须拒绝
	if err := os.Remove(filepath.Join(targetState, "hexchora.db")); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(targetState, "workers.yml"),
		[]byte("workers: {}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(target, "dnsmasq"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(target, "dnsmasq", "dnsmasq.conf"),
		[]byte("# legacy\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := AssertControlPlaneTargetAdoptable(repo, q); err != nil {
		t.Fatalf("identical legacy copies must be adoptable: %v", err)
	}
	if err := os.WriteFile(filepath.Join(targetState, "workers.yml"),
		[]byte("workers: {changed: true}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := AssertControlPlaneTargetAdoptable(repo, q); err == nil {
		t.Fatal("divergent control-plane data must be rejected")
	}
}

func TestPreflightAllowsResumingBootstrap(t *testing.T) {
	home := t.TempDir()
	oldHome := fsx.UserHomeDir
	fsx.UserHomeDir = func() string { return home }
	t.Cleanup(func() { fsx.UserHomeDir = oldHome })
	repo := t.TempDir()
	stateRoot := t.TempDir()
	t.Setenv("HEXCHORA_STATE_DIR", stateRoot)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", filepath.Join(home, "deployment.yaml"))
	for _, d := range []string{"control_plane/state", "storager", "webui/app/dist"} {
		if err := os.MkdirAll(filepath.Join(repo, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(repo, "webui", "app", "dist", "index.html"),
		[]byte("<!doctype html>\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	// 状态根已有内容：控制面子树非空时，重新 adopted 必须被拒绝
	if err := os.MkdirAll(filepath.Join(stateRoot, "control-plane", "state"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(stateRoot, "control-plane", "state", "hexchora.db"),
		[]byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(stateRoot, "storager", "certs"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(stateRoot, "storager", "certs", "cp-ca.crt"), []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(repo, "control_plane", "state", "workers.yml"), []byte("workers: {}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	q, err := ResolveDeployment(repo, "")
	if err != nil {
		t.Fatal(err)
	}
	legacy := DetectLegacyControlPlaneState(repo)
	if !legacy.Present() {
		t.Fatal("fixture should contain legacy control-plane state")
	}
	// 上一次 init 已把状态复制进状态根并在凭据交换阶段失败
	q.Record = &DeploymentRecord{
		RepoRoot: repo, StateDir: q.StateDir,
		Roles: DeploymentRoles{ControlPlane: true}, Status: StatusBootstrapping,
	}
	if err := PreflightControlPlane(q, legacy, true); err != nil {
		t.Fatalf("resuming an interrupted bootstrap should not require an empty state root: %v", err)
	}

	// 记录已是 ready 时仍拒绝向非空状态根迁移，避免覆盖另一套部署
	q.Record.Status = StatusReady
	if err := PreflightControlPlane(q, legacy, true); err == nil || !strings.Contains(err.Error(), "already contains data") {
		t.Fatalf("non-resumable adoption should be rejected: %v", err)
	}
}

func TestPreflightAllowsSharedStateRootOnlyWithStorageRole(t *testing.T) {
	home := t.TempDir()
	oldHome := fsx.UserHomeDir
	fsx.UserHomeDir = func() string { return home }
	t.Cleanup(func() { fsx.UserHomeDir = oldHome })
	repo := t.TempDir()
	stateRoot := t.TempDir()
	t.Setenv("HEXCHORA_STATE_DIR", stateRoot)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", filepath.Join(home, "deployment.yaml"))
	for _, d := range []string{"control_plane/state", "storager", "webui/app/dist"} {
		if err := os.MkdirAll(filepath.Join(repo, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(repo, "webui", "app", "dist", "index.html"),
		[]byte("<!doctype html>\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(repo, "control_plane", "state", "workers.yml"),
		[]byte("workers: {}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	storageState := filepath.Join(stateRoot, "storager", "state")
	if err := os.MkdirAll(storageState, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(storageState, "agent.id"), []byte("abc\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	q, err := ResolveDeployment(repo, "")
	if err != nil {
		t.Fatal(err)
	}
	legacy := DetectLegacyControlPlaneState(repo)
	q.Record = &DeploymentRecord{
		RepoRoot: repo, StateDir: q.StateDir,
		Roles: DeploymentRoles{Storage: true}, Status: StatusReady,
	}
	if err := PreflightControlPlane(q, legacy, true); err != nil {
		t.Fatalf("a recorded storage role must allow shared-root control-plane adoption: %v", err)
	}

	q.Record = nil
	if err := PreflightControlPlane(q, legacy, true); err == nil ||
		!strings.Contains(err.Error(), "storage state directory already contains data") {
		t.Fatalf("unrelated storage data without a storage role must be rejected: %v", err)
	}
}

func TestAssertLegacyOwnershipReportsAllRoots(t *testing.T) {
	root := t.TempDir()
	cpState := filepath.Join(root, "control_plane", "state")
	bootstrap := filepath.Join(root, "storager", "bootstrap")
	for _, dir := range []string{cpState, bootstrap} {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "f"), []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	oldUID := effectiveUID
	effectiveUID = func() int { return os.Geteuid() + 1 }
	t.Cleanup(func() { effectiveUID = oldUID })

	err := AssertLegacyOwnership([]string{cpState, bootstrap})
	if err == nil {
		t.Fatal("foreign ownership should be rejected")
	}
	msg := err.Error()
	for _, want := range []string{cpState, bootstrap, "sudo chown -R"} {
		if !strings.Contains(msg, want) {
			t.Errorf("error %q missing %q", msg, want)
		}
	}
	// 所有待修复的根合并为一条命令，避免用户逐次重跑才发现下一个
	if n := strings.Count(msg, "sudo chown -R"); n != 1 {
		t.Errorf("chown appears %d times, want a single combined command:\n%s", n, msg)
	}
}

func TestShellQuotePath(t *testing.T) {
	if got := shellQuotePath("/srv/state"); got != "/srv/state" {
		t.Errorf("plain path = %q", got)
	}
	if got := shellQuotePath("/srv/my state"); got != "'/srv/my state'" {
		t.Errorf("path with space = %q", got)
	}
	if got := shellQuotePath("/srv/it's"); got != `'/srv/it'\''s'` {
		t.Errorf("path with quote = %q", got)
	}
}

// syscall 引用：属主检查依赖 Stat_t（避免平台差异时静默跳过）。
var _ = syscall.Stat_t{}

func TestEnsureMasterKeyGeneratesOnceAndValidates(t *testing.T) {
	stateRoot := t.TempDir()
	keyPath := filepath.Join(t.TempDir(), "config", "ca-master.key")
	t.Setenv("HEXCHORA_CA_MASTER_KEY_FILE", keyPath)
	q := DeployQuery{StateDir: stateRoot}
	got, err := EnsureMasterKey(q)
	if err != nil {
		t.Fatal(err)
	}
	if got != keyPath {
		t.Fatalf("key path = %q, want %q", got, keyPath)
	}
	data, err := os.ReadFile(keyPath)
	if err != nil || len(data) != MasterKeyBytes {
		t.Fatalf("key = %d bytes, %v; want %d", len(data), err, MasterKeyBytes)
	}
	fi, err := os.Stat(keyPath)
	if err != nil || fi.Mode().Perm() != 0o600 {
		t.Fatalf("mode = %v, %v; want 0600", fi.Mode().Perm(), err)
	}
	if _, err := EnsureMasterKey(q); err != nil {
		t.Fatal(err)
	}
	after, _ := os.ReadFile(keyPath)
	if string(after) != string(data) {
		t.Fatal("existing master key must not be overwritten")
	}
	if err := os.Chmod(keyPath, 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := EnsureMasterKey(q); err == nil || !strings.Contains(err.Error(), "insecure mode") {
		t.Fatalf("err = %v, want insecure mode rejection", err)
	}
	if err := os.Chmod(keyPath, 0o700); err != nil {
		t.Fatal(err)
	}
	if _, err := EnsureMasterKey(q); err == nil || !strings.Contains(err.Error(), "insecure mode") {
		t.Fatalf("mode 0700 err = %v, want rejection", err)
	}
	if err := os.Chmod(keyPath, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(keyPath, []byte("short"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := EnsureMasterKey(q); err == nil || !strings.Contains(err.Error(), "exactly 32 bytes") {
		t.Fatalf("err = %v, want length rejection", err)
	}
}

func TestEnsureMasterKeySystemModeAndPlacement(t *testing.T) {
	keyPath := filepath.Join(t.TempDir(), "ca-master.key")
	t.Setenv("HEXCHORA_CA_MASTER_KEY_FILE", keyPath)
	if _, err := EnsureMasterKey(DeployQuery{StateDir: DefaultStateRoot}); err != nil {
		t.Fatal(err)
	}
	fi, err := os.Stat(keyPath)
	if err != nil || fi.Mode().Perm() != 0o400 {
		t.Fatalf("system key mode = %v, %v; want 0400", fi.Mode().Perm(), err)
	}
	stateRoot := t.TempDir()
	inside := filepath.Join(stateRoot, "ca-master.key")
	t.Setenv("HEXCHORA_CA_MASTER_KEY_FILE", inside)
	if _, err := EnsureMasterKey(DeployQuery{StateDir: stateRoot}); err == nil || !strings.Contains(err.Error(), "outside the state root") {
		t.Fatalf("err = %v, want placement rejection", err)
	}
}

func TestFilesEqualRejectsSymlinkSpecialAndOversized(t *testing.T) {
	dir := t.TempDir()
	a := filepath.Join(dir, "a")
	b := filepath.Join(dir, "b")
	if err := os.WriteFile(a, []byte("same-content"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(b, []byte("same-content"), 0o600); err != nil {
		t.Fatal(err)
	}
	if !filesEqual(a, b) {
		t.Fatal("identical regular files must compare equal")
	}
	link := filepath.Join(dir, "link")
	if err := os.Symlink(a, link); err != nil {
		t.Fatal(err)
	}
	if filesEqual(link, b) {
		t.Fatal("symlinks must not be followed for comparison")
	}
	if filesEqual(dir, dir) {
		t.Fatal("directories must not be accepted as regular files")
	}
	bigA := filepath.Join(dir, "big-a")
	bigB := filepath.Join(dir, "big-b")
	for _, path := range []string{bigA, bigB} {
		if err := os.WriteFile(path, nil, 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Truncate(path, maxAdoptionCompareBytes+1); err != nil {
			t.Fatal(err)
		}
	}
	if filesEqual(bigA, bigB) {
		t.Fatal("files above the comparison limit must be rejected without reading")
	}
}

func TestAdoptNodePKIPreservesExistingAndFillsMissing(t *testing.T) {
	legacy := filepath.Join(t.TempDir(), "control_plane", "state")
	srcLive := filepath.Join(legacy, "pki", "components", "agent-live")
	srcPartial := filepath.Join(legacy, "pki", "components", "agent-partial")
	for _, dir := range []string{srcLive, srcPartial} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(srcLive, "client.crt"), []byte("legacy-crt"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcLive, "client.key"), []byte("legacy-key"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcPartial, "client.crt"), []byte("same-crt"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcPartial, "client.key"), []byte("missing-key"), 0o600); err != nil {
		t.Fatal(err)
	}
	stateRoot := t.TempDir()
	dstLive := filepath.Join(stateRoot, "storager", "pki", "agent-live")
	dstPartial := filepath.Join(stateRoot, "storager", "pki", "agent-partial")
	for _, dir := range []string{dstLive, dstPartial} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(dstLive, "client.crt"), []byte("live-crt"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dstPartial, "client.crt"), []byte("same-crt"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := adoptNodePKI(legacy, stateRoot); err != nil {
		t.Fatal(err)
	}
	live, err := os.ReadFile(filepath.Join(dstLive, "client.crt"))
	if err != nil || string(live) != "live-crt" {
		t.Fatalf("live PKI was overwritten: %q, %v", live, err)
	}
	if _, err := os.Stat(filepath.Join(dstLive, "client.key")); !os.IsNotExist(err) {
		t.Fatalf("diverged PKI directory must be left untouched, key stat err = %v", err)
	}
	key, err := os.ReadFile(filepath.Join(dstPartial, "client.key"))
	if err != nil || string(key) != "missing-key" {
		t.Fatalf("missing PKI file was not restored: %q, %v", key, err)
	}
	partial, err := os.ReadFile(filepath.Join(dstPartial, "client.crt"))
	if err != nil || string(partial) != "same-crt" {
		t.Fatalf("matching PKI file changed: %q, %v", partial, err)
	}
}

func TestRemoveLegacyStateResumesAfterPartialFailure(t *testing.T) {
	repo := t.TempDir()
	cpState := filepath.Join(repo, "control_plane", "state")
	dnsmasq := filepath.Join(repo, "dnsmasq")
	for _, dir := range []string{cpState, dnsmasq} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(cpState, "workers.yml"), []byte("workers: {}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dnsmasq, "dnsmasq.conf"), []byte("# conf\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	orig := removeAllPath
	t.Cleanup(func() { removeAllPath = orig })
	calls := 0
	removeAllPath = func(path string) error {
		calls++
		if calls == 2 {
			return os.ErrPermission
		}
		return os.RemoveAll(path)
	}
	if err := RemoveLegacyControlPlaneState(repo); err == nil {
		t.Fatal("partial removal failure must be reported")
	}
	if _, err := os.Stat(cpState); !os.IsNotExist(err) {
		t.Fatalf("first legacy path should already be removed: %v", err)
	}
	if _, err := os.Stat(filepath.Join(dnsmasq, "dnsmasq.conf")); err != nil {
		t.Fatalf("remaining legacy path should still exist: %v", err)
	}
	removeAllPath = os.RemoveAll
	if err := RemoveLegacyControlPlaneState(repo); err != nil {
		t.Fatalf("retry should finish partial cleanup: %v", err)
	}
	if _, err := os.Stat(filepath.Join(dnsmasq, "dnsmasq.conf")); !os.IsNotExist(err) {
		t.Fatalf("remaining legacy path was not removed: %v", err)
	}
}

func TestClearMigrationMarkerReportsIOFailure(t *testing.T) {
	q := DeployQuery{RepoRoot: t.TempDir(), StateDir: t.TempDir()}
	marker := storageMigrationMarkerPath(q)
	if err := os.MkdirAll(marker, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(marker, "keep"), []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := ClearStorageMigration(q); err == nil {
		t.Fatal("a non-empty directory at the marker path must report a cleanup error")
	}
	if err := os.RemoveAll(marker); err != nil {
		t.Fatal(err)
	}
	if err := ClearStorageMigration(q); err != nil {
		t.Fatalf("retry after fixing the marker path failed: %v", err)
	}
}

func TestMigrationMarkerCommittedPhase(t *testing.T) {
	q := DeployQuery{RepoRoot: t.TempDir(), StateDir: t.TempDir()}
	if err := MarkStorageMigration(q); err != nil {
		t.Fatal(err)
	}
	if StorageMigrationCommitted(q) {
		t.Fatal("a newly marked migration must not be committed")
	}
	if err := CommitStorageMigration(q); err != nil {
		t.Fatal(err)
	}
	if !StorageMigrationCommitted(q) {
		t.Fatal("committed storage migration marker was not observed")
	}
	if err := ClearStorageMigration(q); err != nil {
		t.Fatal(err)
	}
	if StorageMigrationCommitted(q) {
		t.Fatal("cleared marker must not report a committed migration")
	}
	if err := MarkControlPlaneMigration(q); err != nil {
		t.Fatal(err)
	}
	if ControlPlaneMigrationCommitted(q) {
		t.Fatal("a newly marked control-plane migration must not be committed")
	}
	if err := CommitControlPlaneMigration(q); err != nil {
		t.Fatal(err)
	}
	if !ControlPlaneMigrationCommitted(q) {
		t.Fatal("committed control-plane migration marker was not observed")
	}
}
