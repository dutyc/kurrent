// deployment reset：层序、安全门禁与「默认不删数据」回归。
package command

import (
	"fmt"
	"io"
	"hexchora/cli/internal/cli"
	"hexchora/cli/internal/deploy"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

// resetAPI 按路径返回台账，并记录全部请求（区别于固定响应的 apiStub）。
type resetAPI struct {
	mu    sync.Mutex
	calls []apiCall
	workers,
	devices,
	components,
	users string
	deleteStatus int
	srv          *httptest.Server
}

func newResetAPI(t *testing.T, workers string) *resetAPI {
	t.Helper()
	s := &resetAPI{workers: workers, devices: "[]", components: "[]", users: "[]", deleteStatus: http.StatusOK}
	s.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		s.mu.Lock()
		s.calls = append(s.calls, apiCall{Method: r.Method, Path: r.URL.RequestURI(), Body: body})
		s.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		path := r.URL.Path
		switch {
		case r.Method == http.MethodGet && path == "/workers":
			io.WriteString(w, s.workers)
		case r.Method == http.MethodGet && path == "/devices":
			io.WriteString(w, s.devices)
		case r.Method == http.MethodGet && path == "/pki/components":
			io.WriteString(w, s.components)
		case r.Method == http.MethodGet && path == "/pki/users":
			io.WriteString(w, s.users)
		case strings.HasPrefix(path, "/workers/"), strings.HasPrefix(path, "/agents/"):
			w.WriteHeader(s.deleteStatus)
			if s.deleteStatus >= 400 {
				io.WriteString(w, `{"detail":"agent unreachable"}`)
			} else {
				io.WriteString(w, "{}")
			}
		default:
			w.WriteHeader(http.StatusNotFound)
			io.WriteString(w, `{"detail":"not found"}`)
		}
	}))
	t.Cleanup(s.srv.Close)
	old := cli.Server
	cli.Server = s.srv.URL
	t.Cleanup(func() { cli.Server = old })
	return s
}

func (s *resetAPI) Calls() []apiCall {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]apiCall(nil), s.calls...)
}

func (s *resetAPI) methods() []string {
	out := []string{}
	for _, c := range s.Calls() {
		out = append(out, c.Method+" "+c.Path)
	}
	return out
}

// resetExec 记录 compose/备份/凭据删除调用，避免触碰真实 docker 与用户目录。
type resetExec struct {
	compose    []string
	backups    []string
	creds      int
	legacy     int
	composeErr error
	backupErr  error
}

func stubResetExec(t *testing.T) *resetExec {
	t.Helper()
	e := &resetExec{}
	oldCompose, oldBackup, oldCreds, oldLegacy := resetComposeDown, resetBackupState, resetRemoveUserCredentials, resetRemoveLegacyRecord
	resetComposeDown = func(repo, file, project string, env []string) error {
		e.compose = append(e.compose, project+"|"+file)
		return e.composeErr
	}
	resetBackupState = func(stateDir, backup string) error {
		e.backups = append(e.backups, stateDir+"->"+backup)
		return e.backupErr
	}
	resetRemoveUserCredentials = func() error {
		e.creds++
		return nil
	}
	resetRemoveLegacyRecord = func(stateDir string) (bool, error) {
		e.legacy++
		return true, nil
	}
	t.Cleanup(func() {
		resetComposeDown, resetBackupState, resetRemoveUserCredentials, resetRemoveLegacyRecord = oldCompose, oldBackup, oldCreds, oldLegacy
	})
	return e
}

// resetRepo 建一个可解析的最小仓库与状态根。
func resetRepo(t *testing.T) (repo, state string) {
	t.Helper()
	repo = t.TempDir()
	for _, dir := range []string{"control_plane", filepath.Join("storager", "nvmeof")} {
		if err := os.MkdirAll(filepath.Join(repo, dir), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	for _, file := range []string{"docker-compose.yml", filepath.Join("storager", "nvmeof", "docker-compose.yml")} {
		if err := os.WriteFile(filepath.Join(repo, file), []byte("services: {}\n"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	state = t.TempDir()
	return repo, state
}

func writeAgentID(t *testing.T, state, id string) {
	t.Helper()
	path := filepath.Join(state, "storager", "state", "agent.id")
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(id+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
}

func resetArgs(repo, state string, extra ...string) []string {
	return append([]string{"--dir", repo, "--state-dir", state}, extra...)
}

func TestResetUsageErrorsHaveNoSideEffects(t *testing.T) {
	cases := []struct {
		name string
		args []string
		want string
	}{
		{"bad role", []string{"--role", "gpu", "--state-dir", "/tmp/x"}, "--role accepts only control, storage, or all"},
		{"backup without purge", []string{"--backup", "/tmp/dump.tar.gz", "--state-dir", "/tmp/x"}, "--backup requires --purge"},
		{"unexpected target", []string{"control", "--state-dir", "/tmp/x"}, "unexpected positional argument"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			isolateCLI(t)
			t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
			exec := stubResetExec(t)
			api := newResetAPI(t, "[]")
			code, _, stderr := captureCLI(t, func() { resetDeployment(c.args) })
			if code != 2 || !strings.Contains(stderr, c.want) {
				t.Fatalf("code=%d stderr=%s", code, stderr)
			}
			if len(api.Calls()) != 0 || len(exec.compose) != 0 || exec.creds != 0 {
				t.Fatalf("usage error had side effects: api=%v compose=%v creds=%d",
					api.methods(), exec.compose, exec.creds)
			}
		})
	}
}

func TestResetHelpNoSideEffects(t *testing.T) {
	isolateCLI(t)
	exec := stubResetExec(t)
	api := newResetAPI(t, "[]")
	code, stdout, stderr := captureCLI(t, func() { resetDeployment([]string{"--help"}) })
	if code != 0 || !strings.Contains(stdout, "Usage: hexchora reset") {
		t.Fatalf("code=%d stderr=%s stdout=%s", code, stderr, stdout)
	}
	if len(api.Calls()) != 0 || len(exec.compose) != 0 || exec.creds != 0 {
		t.Fatal("help had side effects")
	}
}

func TestResetDryRunIsReadOnly(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	writeAgentID(t, state, "aaaaaaaaaaaa")
	exec := stubResetExec(t)
	api := newResetAPI(t, `[{"worker_id":"w1","disks":[{"agent":"aaaaaaaaaaaa","backing":"/disks/a.img"}]}]`)

	code, stdout, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--dry-run"))
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	for _, m := range api.methods() {
		if strings.HasPrefix(m, http.MethodDelete) {
			t.Fatalf("dry-run issued a write: %v", api.methods())
		}
	}
	if len(exec.compose) != 0 || len(exec.backups) != 0 || exec.creds != 0 {
		t.Fatalf("dry-run had side effects: %+v", exec)
	}
	for _, want := range []string{"reset (dry-run)", "retain disk /disks/a.img", "keep state root"} {
		if !strings.Contains(stdout, want) {
			t.Fatalf("stdout is missing %q:\n%s", want, stdout)
		}
	}
}

func TestResetDryRunPlanIsRoleScoped(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	stubResetExec(t)
	newResetAPI(t, "[]")

	code, stdout, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--dry-run", "--role", "control"))
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(stdout, deploy.DefaultComposeProject) {
		t.Fatalf("plan does not mention the control compose project:\n%s", stdout)
	}
	if strings.Contains(stdout, deploy.DefaultStorageProject) {
		t.Fatalf("control-only plan mentions the storage project:\n%s", stdout)
	}
}

func TestResetRefusesUnreachableWithRecordOnly(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	if err := deploy.WriteDeploymentRecord(&deploy.DeploymentRecord{RepoRoot: repo, StateDir: state}); err != nil {
		t.Fatal(err)
	}
	stubResetExec(t)
	api := newResetAPI(t, "[]")
	api.srv.Close()

	code, _, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--role", "control"))
	})
	if code != 1 || !strings.Contains(stderr, "cannot verify the ledger") {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
}

func TestResetRefusesNonEmptyLedger(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	exec := stubResetExec(t)
	api := newResetAPI(t, `[{"worker_id":"w1","disks":[]}]`)
	api.devices = `[{"mac":"52:54:00:00:00:01"}]`

	code, _, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state))
	})
	if code != 1 || !strings.Contains(stderr, "ledger is not empty") {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	if len(api.Calls()) == 0 {
		t.Fatal("ledger was not read")
	}
	for _, m := range api.methods() {
		if strings.HasPrefix(m, http.MethodDelete) {
			t.Fatalf("refused reset still wrote: %v", api.methods())
		}
	}
	if len(exec.compose) != 0 || exec.creds != 0 {
		t.Fatal("refused reset had local side effects")
	}
}

func TestResetControlRoleKeepsWorkers(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	writeAgentID(t, state, "aaaaaaaaaaaa")
	exec := stubResetExec(t)
	api := newResetAPI(t, `[{"worker_id":"w1","disks":[{"agent":"aaaaaaaaaaaa","backing":"/disks/a.img"}]}]`)

	code, stdout, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--force", "--role", "control"))
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	methods := strings.Join(api.methods(), "\n")
	if strings.Contains(methods, "DELETE /workers/") || strings.Contains(methods, "DELETE /agents/") {
		t.Fatalf("control-only reset removed Worker/agent entries: %v", api.methods())
	}
	if !strings.Contains(stdout, "keep Worker and agent entries") && !strings.Contains(stdout, "workers: not removed") {
		t.Fatalf("stdout does not explain the retained entries:\n%s", stdout)
	}
	if len(exec.compose) != 1 || !strings.Contains(exec.compose[0], deploy.DefaultComposeProject) {
		t.Fatalf("control-only compose calls = %v", exec.compose)
	}
	if _, err := os.Stat(filepath.Join(state, "storager", "state", "agent.id")); err != nil {
		t.Fatalf("control-only reset touched storage state: %v", err)
	}
}

func TestResetKeepsDisksAndStateByDefault(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	writeAgentID(t, state, "aaaaaaaaaaaa")
	controlFile := filepath.Join(state, "control-plane", "state", "hexchora.db")
	if err := os.MkdirAll(filepath.Dir(controlFile), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(controlFile, []byte("db"), 0o600); err != nil {
		t.Fatal(err)
	}
	exec := stubResetExec(t)
	api := newResetAPI(t, `[{"worker_id":"w1","disks":[{"agent":"aaaaaaaaaaaa","backing":"/disks/a.img"}]}]`)

	code, stdout, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--force"))
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	var workerDelete string
	for _, c := range api.Calls() {
		if c.Method == http.MethodDelete && strings.HasPrefix(c.Path, "/workers/") {
			workerDelete = c.Path
		}
	}
	if workerDelete != "/workers/w1?ignore_missing_target=false" {
		t.Fatalf("worker delete = %q", workerDelete)
	}
	if !strings.Contains(strings.Join(api.methods(), "\n"), "DELETE /agents/aaaaaaaaaaaa") {
		t.Fatalf("agent was not unregistered: %v", api.methods())
	}
	if !strings.Contains(stdout, "retained disk /disks/a.img") {
		t.Fatalf("stdout does not report the retained disk:\n%s", stdout)
	}
	if len(exec.compose) != 2 {
		t.Fatalf("compose calls = %v", exec.compose)
	}
	if exec.creds != 0 || exec.legacy != 0 || len(exec.backups) != 0 {
		t.Fatalf("default reset removed state/credentials: %+v", exec)
	}
	if _, err := os.Stat(controlFile); err != nil {
		t.Fatalf("state root was removed without --purge: %v", err)
	}
}

func TestResetPurgeDeletesDisksAndState(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	exec := stubResetExec(t)
	api := newResetAPI(t, `[{"worker_id":"w1","disks":[{"agent":"aaaaaaaaaaaa","backing":"/disks/a.img"}]}]`)

	code, stdout, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--force", "--purge"))
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(strings.Join(api.methods(), "\n"), "DELETE /workers/w1?delete_disk=true&ignore_missing_target=false") {
		t.Fatalf("purge did not reach the worker call: %v", api.methods())
	}
	if strings.Contains(stdout, "retained disk") {
		t.Fatalf("stdout claims the disk was retained:\n%s", stdout)
	}
	if exec.creds != 1 {
		t.Fatalf("purge did not remove the user credential snapshot")
	}
	if exec.legacy != 1 {
		t.Fatalf("purge did not remove the matching legacy deployment record")
	}
	if len(exec.compose) != 2 {
		t.Fatalf("compose calls = %v", exec.compose)
	}
}

func TestResetPurgeBacksUpFirst(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	rec := &deploy.DeploymentRecord{RepoRoot: repo, StateDir: state}
	if err := deploy.WriteDeploymentRecord(rec); err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(state, "control-plane", "state", "hexchora.db")
	if err := os.MkdirAll(filepath.Dir(marker), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(marker, []byte("db"), 0o600); err != nil {
		t.Fatal(err)
	}
	exec := stubResetExec(t)
	resetBackupState = func(stateDir, backup string) error {
		if _, err := os.Stat(marker); err != nil {
			return fmt.Errorf("state was already removed before the backup: %w", err)
		}
		exec.backups = append(exec.backups, stateDir+"->"+backup)
		return nil
	}
	newResetAPI(t, "[]")
	backup := filepath.Join(t.TempDir(), "dump.tar.gz")

	code, _, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--force", "--purge", "--backup", backup))
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	if len(exec.backups) != 1 || exec.backups[0] != state+"->"+backup {
		t.Fatalf("backups = %v", exec.backups)
	}
	if exec.creds != 1 {
		t.Fatalf("user credential snapshot removal count = %d", exec.creds)
	}
	for _, path := range []string{
		filepath.Join(state, "control-plane"),
		deploy.DeploymentRecordPath(state),
		filepath.Join(state, "storager"),
	} {
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Fatalf("%s survived --purge (err=%v)", path, err)
		}
	}
}

func TestResetBackupFailureKeepsState(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	marker := filepath.Join(state, "control-plane", "state", "hexchora.db")
	if err := os.MkdirAll(filepath.Dir(marker), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(marker, []byte("db"), 0o600); err != nil {
		t.Fatal(err)
	}
	exec := stubResetExec(t)
	exec.backupErr = fmt.Errorf("disk full")
	newResetAPI(t, "[]")

	code, stdout, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--force", "--purge",
			"--backup", filepath.Join(t.TempDir(), "dump.tar.gz")))
	})
	if code != 1 || !strings.Contains(stdout, "backup failed") {
		t.Fatalf("code=%d stderr=%s stdout=%s", code, stderr, stdout)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("state was removed after a failed backup: %v", err)
	}
}

func TestResetRefusesBackupInsideStateRoot(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	marker := filepath.Join(state, "control-plane", "state", "hexchora.db")
	if err := os.MkdirAll(filepath.Dir(marker), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(marker, []byte("db"), 0o600); err != nil {
		t.Fatal(err)
	}
	exec := stubResetExec(t)
	newResetAPI(t, "[]")

	code, stdout, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--force", "--purge",
			"--backup", filepath.Join(state, "dump.tar.gz")))
	})
	if code != 1 || !strings.Contains(stdout, "inside the state root") {
		t.Fatalf("code=%d stderr=%s stdout=%s", code, stderr, stdout)
	}
	if len(exec.backups) != 0 {
		t.Fatalf("backup ran despite the unsafe path: %v", exec.backups)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("state was removed: %v", err)
	}
}

func TestResetStorageRoleSelectsLocalWorkers(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	writeAgentID(t, state, "aaaaaaaaaaaa")
	exec := stubResetExec(t)
	api := newResetAPI(t, `[
		{"worker_id":"w1","disks":[{"agent":"aaaaaaaaaaaa","backing":"/disks/a.img"}]},
		{"worker_id":"w2","disks":[{"agent":"bbbbbbbbbbbb","backing":"/disks/b.img"}]}
	]`)

	code, stdout, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--force", "--role", "storage"))
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	methods := strings.Join(api.methods(), "\n")
	if !strings.Contains(methods, "DELETE /workers/w1?") {
		t.Fatalf("local worker was not removed: %v", api.methods())
	}
	if strings.Contains(methods, "/workers/w2") {
		t.Fatalf("remote worker was removed: %v", api.methods())
	}
	if strings.Contains(methods, "GET /devices") {
		t.Fatalf("storage-only reset should not read the device ledger: %v", api.methods())
	}
	if len(exec.compose) != 1 || !strings.Contains(exec.compose[0], deploy.DefaultStorageProject) {
		t.Fatalf("storage-only compose calls = %v", exec.compose)
	}
	if !strings.Contains(stdout, "retained disk /disks/a.img") {
		t.Fatalf("stdout:\n%s", stdout)
	}
}

func TestResetIscsiBackendsSelectIscsiCompose(t *testing.T) {
	for _, backend := range []string{"stgt", "lio"} {
		t.Run(backend, func(t *testing.T) {
			isolateCLI(t)
			t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
			repo, state := resetRepo(t)
			if err := os.MkdirAll(filepath.Join(repo, "storager", "iscsi"), 0o755); err != nil {
				t.Fatal(err)
			}
			compose := filepath.Join(repo, "storager", "iscsi", "docker-compose.yml")
			if err := os.WriteFile(compose, []byte("services: {}\n"), 0o644); err != nil {
				t.Fatal(err)
			}
			decl := "apiVersion: hexchora.io/v1\nkind: NodeConfiguration\nspec:\n  agent:\n    backend: " + backend + "\n"
			if err := os.WriteFile(filepath.Join(repo, "storager", "hexchora.yaml"), []byte(decl), 0o644); err != nil {
				t.Fatal(err)
			}
			exec := stubResetExec(t)
			newResetAPI(t, "[]")
			code, _, stderr := captureCLI(t, func() {
				resetDeployment(resetArgs(repo, state, "--force", "--role", "storage"))
			})
			if code != 0 {
				t.Fatalf("code=%d stderr=%s", code, stderr)
			}
			if len(exec.compose) != 1 || !strings.Contains(exec.compose[0], compose) {
				t.Fatalf("compose calls = %v, want %s", exec.compose, compose)
			}
		})
	}
}

func TestResetUnreachableControlPlaneRequiresForce(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	writeAgentID(t, state, "aaaaaaaaaaaa")
	exec := stubResetExec(t)
	api := newResetAPI(t, "[]")
	api.srv.Close()

	code, _, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--role", "storage"))
	})
	if code != 1 || !strings.Contains(stderr, "cannot verify the ledger") {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	if len(exec.compose) != 0 {
		t.Fatal("reset proceeded without --force")
	}
}

func TestResetUnreachableWithForceStillTearsDownLocal(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	writeAgentID(t, state, "aaaaaaaaaaaa")
	marker := filepath.Join(state, "storager", "logs", "agent.log")
	if err := os.MkdirAll(filepath.Dir(marker), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(marker, []byte("log"), 0o600); err != nil {
		t.Fatal(err)
	}
	exec := stubResetExec(t)
	api := newResetAPI(t, "[]")
	api.srv.Close()

	code, stdout, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--force", "--role", "storage", "--purge"))
	})
	if code != 1 || !strings.Contains(stderr, "failed step") {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(stdout, "workers: skipped") {
		t.Fatalf("stdout does not report the unremoved worker targets:\n%s", stdout)
	}
	if len(exec.compose) != 1 {
		t.Fatalf("compose calls = %v", exec.compose)
	}
	if len(exec.backups) != 0 || exec.creds != 0 {
		t.Fatalf("storage purge touched control-plane credentials: %+v", exec)
	}
	if _, err := os.Stat(filepath.Join(state, "storager")); !os.IsNotExist(err) {
		t.Fatalf("storage state was not purged: %v", err)
	}
}

func TestBackupStateRootCreatesArchive(t *testing.T) {
	state := filepath.Join(t.TempDir(), "hexchora-state")
	if err := os.MkdirAll(filepath.Join(state, "control-plane", "state"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(state, "control-plane", "state", "hexchora.db"), []byte("db"), 0o600); err != nil {
		t.Fatal(err)
	}
	backup := filepath.Join(t.TempDir(), "dump.tar.gz")
	if err := backupStateRoot(state, backup); err != nil {
		t.Fatalf("backupStateRoot: %v", err)
	}
	out, err := exec.Command("tar", "-tzf", backup).CombinedOutput()
	if err != nil {
		t.Fatalf("tar -tzf: %v (%s)", err, out)
	}
	if !strings.Contains(string(out), "hexchora-state/control-plane/state/hexchora.db") {
		t.Fatalf("archive does not contain the state file:\n%s", out)
	}
}

func TestBackupStateRootDirGetsTimestampedName(t *testing.T) {
	state := filepath.Join(t.TempDir(), "hexchora-state")
	if err := os.MkdirAll(state, 0o755); err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	if err := backupStateRoot(state, dir); err != nil {
		t.Fatalf("backupStateRoot: %v", err)
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 || !strings.HasPrefix(entries[0].Name(), "hexchora-state-") ||
		!strings.HasSuffix(entries[0].Name(), ".tar.gz") {
		t.Fatalf("unexpected backup directory contents: %v", entries)
	}
}

func TestResetWorkerFailureContinuesAndFails(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	exec := stubResetExec(t)
	api := newResetAPI(t, `[{"worker_id":"w1","disks":[{"agent":"aaaaaaaaaaaa","backing":"/disks/a.img"}]}]`)
	api.deleteStatus = http.StatusBadGateway

	code, stdout, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--force"))
	})
	if code != 1 || !strings.Contains(stderr, "failed step") {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(stdout, "workers: failed w1") || !strings.Contains(stdout, "agent unreachable") {
		t.Fatalf("stdout does not report the failed target:\n%s", stdout)
	}
	if len(exec.compose) != 2 {
		t.Fatalf("a failed worker stopped the compose layer: %v", exec.compose)
	}
}

func TestResetComposeFailureIsAggregated(t *testing.T) {
	isolateCLI(t)
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	repo, state := resetRepo(t)
	exec := stubResetExec(t)
	exec.composeErr = fmt.Errorf("docker unavailable")
	newResetAPI(t, "[]")

	code, stdout, stderr := captureCLI(t, func() {
		resetDeployment(resetArgs(repo, state, "--role", "control"))
	})
	if code != 1 || !strings.Contains(stderr, "failed step") {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(stdout, "compose: control failed") {
		t.Fatalf("stdout:\n%s", stdout)
	}
}
