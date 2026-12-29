// reset：撤销部署，默认保住数据。
//
// 分层顺序：台账检查 → 吊销/删除 Worker（逐项汇总）→ compose down → 可选状态清除。
// 默认不删除系统盘与状态根；--purge 删除本次台账中的 Worker 盘（母盘不动）、
// 控制面/节点状态根与用户级凭据快照（可先 --backup）。
package command

import (
	"encoding/json"
	"fmt"
	"hexchora/cli/internal/cli"
	"hexchora/cli/internal/cpapi"
	"hexchora/cli/internal/deploy"
	"hexchora/cli/internal/fsx"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

var resetSpec = cmdSpec{
	usage: resetUsage,
	flags: []flagSpec{
		{name: "dry-run", kind: flagBool},
		{name: "backup", kind: flagString},
		{name: "purge", kind: flagBool},
		{name: "force", kind: flagBool},
		{name: "role", kind: flagString},
		{name: "dir", kind: flagString},
		{name: "state-dir", kind: flagString},
	},
	maxPos: 0,
}

// 可替换的执行器：单测注入替身，避免真的操作 docker/宿主目录。
var (
	resetComposeDown           = composeDown
	resetBackupState           = backupStateRoot
	resetRemoveLegacyRecord    = deploy.RemoveLegacyDeploymentRecord
	resetRemoveUserCredentials = func() error {
		if !fsx.FileExists(fsx.UserCredentialsPath()) {
			return nil
		}
		return removeCredentials()
	}
)

type resetWorker struct {
	ID    string           `json:"worker_id"`
	Disks []map[string]any `json:"disks"`
}

type resetLedger struct {
	reachable  bool
	err        error
	workers    []resetWorker
	devices    int
	components int
	users      int
}

type resetRun struct {
	q       deploy.DeployQuery
	role    string
	dryRun  bool
	failed  int
	agentID string
	backend string
	diskDir string
}

func resetDeployment(args []string) {
	p, help := mustParse(args, resetSpec)
	if help {
		return
	}
	role := p.opt("role", "all")
	if role != "all" && role != "control" && role != "storage" {
		cli.UsageError(resetUsage, fmt.Errorf("--role accepts only control, storage, or all (got %q)", role))
	}
	purge := p.bool("purge")
	backup := strings.TrimSpace(p.opt("backup", ""))
	if backup != "" && !purge {
		cli.UsageError(resetUsage, fmt.Errorf("--backup requires --purge"))
	}
	q, err := deploy.ResolveDeployment(p.opt("dir", ""), p.opt("state-dir", ""))
	if err != nil {
		cli.Fatal("%v", err)
	}
	run := &resetRun{
		q:       q,
		role:    role,
		dryRun:  p.bool("dry-run"),
		agentID: resetAgentID(q),
		backend: resetBackend(q),
		diskDir: resetDiskDir(q),
	}
	prefix := "reset"
	if run.dryRun {
		prefix = "reset (dry-run)"
	}
	fmt.Printf("%s: role=%s state=%s repo=%s\n", prefix, role, q.StateDir, q.RepoRoot)

	ledger := run.ledger()
	run.checkLedger(ledger, p.bool("force"))
	if run.dryRun {
		run.plan(ledger, purge, backup, purge)
		return
	}

	if run.role == "control" {
		fmt.Println("workers: not removed (role=control); Worker and agent entries stay")
	} else {
		run.removeWorkers(ledger, purge)
	}
	if run.role == "all" || run.role == "storage" {
		run.unregisterAgent(ledger)
	}
	run.compose()
	if purge {
		run.purge(backup)
	}
	if run.failed > 0 {
		cli.Fatal("reset completed with %d failed step(s)", run.failed)
	}
	fmt.Println("reset: done")
}

func resetAgentID(q deploy.DeployQuery) string {
	id, ok, err := readNodeID(filepath.Join(q.Storager("").State, "agent.id"))
	if err != nil || !ok {
		return ""
	}
	return id
}

func resetBackend(q deploy.DeployQuery) string {
	path := filepath.Join(q.RepoRoot, "storager", "hexchora.yaml")
	data, err := os.ReadFile(path)
	if err != nil {
		return "nvmet"
	}
	backend := strings.TrimSpace(nodeValueFromYAML(data, "spec", "agent", "backend"))
	if backend == "" {
		return "nvmet"
	}
	return backend
}

func resetDiskDir(q deploy.DeployQuery) string {
	data, err := os.ReadFile(filepath.Join(q.RepoRoot, "storager", "hexchora.yaml"))
	if err != nil {
		return ""
	}
	return strings.TrimSpace(nodeValueFromYAML(data, "spec", "agent", "diskDir"))
}

func (r *resetRun) ledger() resetLedger {
	l := resetLedger{}
	status, data, err := cpapi.Try("GET", "/workers", nil)
	if err != nil || status >= 400 {
		l.err = err
		if l.err == nil {
			l.err = fmt.Errorf("GET /workers -> HTTP %d", status)
		}
		return l
	}
	if err := json.Unmarshal(data, &l.workers); err != nil {
		l.err = fmt.Errorf("parse workers: %w", err)
		return l
	}
	l.reachable = true
	if r.role == "storage" {
		return l
	}
	for _, item := range []struct {
		path string
		dst  *int
	}{{"/devices", &l.devices}, {"/pki/components", &l.components}, {"/pki/users", &l.users}} {
		status, data, err := cpapi.Try("GET", item.path, nil)
		if err != nil || status >= 400 {
			l.err = err
			if l.err == nil {
				l.err = fmt.Errorf("GET %s -> HTTP %d", item.path, status)
			}
			return l
		}
		var rows []map[string]any
		if err := json.Unmarshal(data, &rows); err != nil {
			l.err = fmt.Errorf("parse %s: %w", item.path, err)
			return l
		}
		*item.dst = len(rows)
	}
	return l
}

func (r *resetRun) checkLedger(l resetLedger, force bool) {
	if l.reachable {
		workers := len(r.selectedWorkers(l))
		total := workers + l.devices + l.components + l.users
		if r.role == "storage" {
			total = workers
		}
		if r.role == "storage" {
			fmt.Printf("ledger: %d local worker(s) of %d total\n", workers, len(l.workers))
		} else {
			fmt.Printf("ledger: %d worker(s), %d device(s), %d component cert(s), %d user cert(s)\n",
				len(l.workers), l.devices, l.components, l.users)
		}
		if total > 0 && !force {
			if r.dryRun {
				fmt.Printf("ledger: non-empty; a real run requires --force\n")
				return
			}
			cli.Fatal("ledger is not empty (%d item(s)); pass --force to reset anyway", total)
		}
		return
	}
	fmt.Printf("ledger: control plane unreachable (%v)\n", l.err)
	if r.dryRun {
		fmt.Println("ledger: cannot be verified; a real run with existing state requires --force")
		return
	}
	if !force && r.stateExists() {
		cli.Fatal("control plane is unreachable and deployment state exists; cannot verify the ledger. " +
			"Pass --force to continue (worker targets cannot be removed in this run)")
	}
}

func (r *resetRun) stateExists() bool {
	record := deploy.DeploymentRecordPath(r.q.StateDir)
	if record != "" && fsx.FileExists(record) {
		return true
	}
	if r.role == "storage" {
		return dirExists(r.q.Storager("").Root)
	}
	return dirExists(r.q.ControlPlane().Root)
}

func (r *resetRun) selectedWorkers(l resetLedger) []resetWorker {
	if r.role != "storage" {
		return l.workers
	}
	selected := make([]resetWorker, 0, len(l.workers))
	for _, w := range l.workers {
		if len(w.Disks) == 0 || r.agentID == "" {
			continue
		}
		local := true
		for _, d := range w.Disks {
			if fmt.Sprint(d["agent"]) != r.agentID {
				local = false
				break
			}
		}
		if local {
			selected = append(selected, w)
		}
	}
	return selected
}

func (r *resetRun) plan(l resetLedger, purge bool, backup string, deleteDisks bool) {
	if r.role == "control" {
		fmt.Println("plan: keep Worker and agent entries (role control)")
	} else {
		workers := r.selectedWorkers(l)
		fmt.Printf("plan: remove %d worker(s) via the control plane\n", len(workers))
		for _, w := range workers {
			for _, d := range w.Disks {
				action := "retain disk"
				if deleteDisks {
					action = "delete disk"
				}
				fmt.Printf("plan: %s %s (%s)\n", action, fmt.Sprint(d["backing"]), w.ID)
			}
		}
	}
	if l.reachable && r.agentID != "" && r.role != "control" {
		fmt.Printf("plan: unregister agent %s\n", r.agentID)
	}
	if r.role == "all" || r.role == "control" {
		if f := r.controlComposeFile(); f != "" {
			fmt.Printf("plan: docker compose -p %s down -v (%s)\n", r.q.Project(), f)
		}
	}
	if r.role == "all" || r.role == "storage" {
		if f := r.storageComposeFile(); f != "" {
			fmt.Printf("plan: docker compose -p %s down -v (%s)\n", r.q.StorageProject(), f)
		}
	}
	if purge {
		if backup != "" {
			fmt.Printf("plan: back up %s to %s\n", r.q.StateDir, backup)
		}
		for _, p := range r.purgePaths() {
			fmt.Printf("plan: remove %s\n", p)
		}
		if r.role != "storage" {
			fmt.Println("plan: remove the user-level credential snapshot (~/.hexchora)")
		}
	} else {
		fmt.Printf("plan: keep state root %s (pass --purge to remove)\n", r.q.StateDir)
	}
}

func (r *resetRun) removeWorkers(l resetLedger, deleteDisks bool) {
	if !l.reachable {
		if r.stateExists() {
			fmt.Println("workers: skipped: control plane unreachable, worker targets were not removed")
			r.failed++
		} else {
			fmt.Println("workers: skipped: control plane unreachable and no state remains")
		}
		return
	}
	workers := r.selectedWorkers(l)
	if len(workers) == 0 {
		fmt.Println("workers: none to remove")
		return
	}
	query := "?ignore_missing_target=false"
	if deleteDisks {
		query = "?delete_disk=true&ignore_missing_target=false"
	}
	for _, w := range workers {
		status, data, err := cpapi.Try("DELETE", "/workers/"+url.PathEscape(w.ID)+query, nil)
		if err != nil || status >= 400 {
			reason := fmt.Sprint(err)
			if err == nil {
				reason = fmt.Sprintf("HTTP %d: %s", status, strings.TrimSpace(string(data)))
			}
			fmt.Printf("workers: failed %s: %s\n", w.ID, reason)
			r.failed++
			continue
		}
		fmt.Printf("workers: removed %s\n", w.ID)
		if !deleteDisks {
			for _, d := range w.Disks {
				fmt.Printf("workers: retained disk %s\n", fmt.Sprint(d["backing"]))
			}
		}
	}
}

func (r *resetRun) unregisterAgent(l resetLedger) {
	if !l.reachable || r.agentID == "" {
		return
	}
	status, data, err := cpapi.Try("DELETE", "/agents/"+url.PathEscape(r.agentID), nil)
	if err != nil {
		fmt.Printf("agents: failed %s: %v\n", r.agentID, err)
		r.failed++
		return
	}
	if status >= 400 && status != 404 {
		fmt.Printf("agents: failed %s: HTTP %d: %s\n", r.agentID, status,
			strings.TrimSpace(string(data)))
		r.failed++
		return
	}
	fmt.Printf("agents: unregistered %s\n", r.agentID)
}

func (r *resetRun) compose() {
	if r.role == "all" || r.role == "control" {
		if f := r.controlComposeFile(); f != "" {
			if err := resetComposeDown(r.q.RepoRoot, f, r.q.Project(), r.q.ComposeEnv()); err != nil {
				fmt.Printf("compose: control failed: %v\n", err)
				r.failed++
			} else {
				fmt.Println("compose: control down")
			}
		} else {
			fmt.Println("compose: control skipped (docker-compose.yml not found)")
		}
	}
	if r.role == "all" || r.role == "storage" {
		if f := r.storageComposeFile(); f != "" {
			agentID := r.agentID
			if agentID == "" {
				agentID = "000000000000"
			}
			diskDir := r.diskDir
			if diskDir == "" {
				diskDir = "/nonexistent/hexchora-disks"
			}
			env := r.q.NodeComposeEnv(agentID, diskDir, r.q.Storager(agentID).CPCA)
			if err := resetComposeDown(r.q.RepoRoot, f, r.q.StorageProject(), env); err != nil {
				fmt.Printf("compose: storage failed: %v\n", err)
				r.failed++
			} else {
				fmt.Println("compose: storage down")
			}
		} else {
			fmt.Println("compose: storage skipped (compose file not found)")
		}
	}
}

func (r *resetRun) controlComposeFile() string {
	path := filepath.Join(r.q.RepoRoot, "docker-compose.yml")
	if !fsx.FileExists(path) {
		return ""
	}
	return path
}

func (r *resetRun) storageComposeFile() string {
	dir := "nvmeof"
	if r.backend == "stgt" || r.backend == "lio" {
		dir = "iscsi"
	}
	path := filepath.Join(r.q.RepoRoot, "storager", dir, "docker-compose.yml")
	if !fsx.FileExists(path) {
		return ""
	}
	return path
}

func (r *resetRun) purgePaths() []string {
	paths := []string{}
	if r.role == "all" || r.role == "control" {
		paths = append(paths, r.q.ControlPlane().Root,
			deploy.DeploymentRecordPath(r.q.StateDir))
	}
	if r.role == "all" || r.role == "storage" {
		paths = append(paths, r.q.Storager("").Root)
	}
	return paths
}

func (r *resetRun) purge(backup string) {
	if filepath.Clean(r.q.StateDir) == string(filepath.Separator) {
		fmt.Println("state: refused to purge the filesystem root")
		r.failed++
		return
	}
	for _, path := range r.purgePaths() {
		if path != "" && !resetPathWithin(path, r.q.StateDir) {
			fmt.Printf("state: refused path outside the state root: %s\n", path)
			r.failed++
			return
		}
	}
	if backup != "" {
		abs, err := filepath.Abs(backup)
		if err != nil {
			fmt.Printf("state: resolve backup path: %v\n", err)
			r.failed++
			return
		}
		if resetPathWithin(abs, r.q.StateDir) {
			fmt.Printf("state: backup path %s is inside the state root and would be deleted with it\n", abs)
			r.failed++
			return
		}
		if err := resetBackupState(r.q.StateDir, backup); err != nil {
			fmt.Printf("state: backup failed: %v (state was not removed)\n", err)
			r.failed++
			return
		}
		fmt.Printf("state: backed up to %s\n", backup)
	}
	for _, path := range r.purgePaths() {
		if path == "" {
			continue
		}
		if !dirExists(path) && !fsx.FileExists(path) {
			fmt.Printf("state: skipped %s (absent)\n", path)
			continue
		}
		if err := os.RemoveAll(path); err != nil {
			fmt.Printf("state: failed %s: %v\n", path, err)
			r.failed++
			continue
		}
		fmt.Printf("state: removed %s\n", path)
	}
	if r.role != "storage" {
		if removed, err := resetRemoveLegacyRecord(r.q.StateDir); err != nil {
			fmt.Printf("state: legacy deployment record failed: %v\n", err)
			r.failed++
		} else if removed {
			fmt.Println("state: removed legacy deployment record (~/.hexchora/deployment.yaml)")
		}
		if err := resetRemoveUserCredentials(); err != nil {
			fmt.Printf("state: user credentials failed: %v\n", err)
			r.failed++
		} else {
			fmt.Println("state: user-level credentials removed")
		}
	}
	if r.role == "all" {
		if entries, err := os.ReadDir(r.q.StateDir); err == nil && len(entries) == 0 {
			if err := os.Remove(r.q.StateDir); err == nil {
				fmt.Printf("state: removed empty state root %s\n", r.q.StateDir)
			}
		}
	}
}

// resetPathWithin 校验删除目标位于状态根内（防 --state-dir 误配指向他处）。
func resetPathWithin(path, base string) bool {
	rel, err := filepath.Rel(filepath.Clean(base), filepath.Clean(path))
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}

func dirExists(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.IsDir()
}

// composeDown 执行 compose 下栈；输出并入错误信息，失败不中断后续层。
func composeDown(repo, file, project string, env []string) error {
	args := []string{"compose", "-f", file, "-p", project, "down", "-v", "--remove-orphans"}
	cmd := exec.Command("docker", args...)
	cmd.Dir = repo
	cmd.Env = append(os.Environ(), env...)
	out, err := cmd.CombinedOutput()
	if err != nil {
		return fmt.Errorf("%v: %s", err, strings.TrimSpace(string(out)))
	}
	return nil
}

// backupStateRoot 先把状态根打成 tar.gz，成功后才允许删除。
func backupStateRoot(stateDir, backup string) error {
	if _, err := os.Stat(stateDir); err != nil {
		return fmt.Errorf("state root %s is not readable: %w", stateDir, err)
	}
	backup = strings.TrimSpace(backup)
	if backup == "" {
		return fmt.Errorf("backup path is empty")
	}
	if info, err := os.Stat(backup); err == nil && info.IsDir() {
		backup = filepath.Join(backup, fmt.Sprintf("hexchora-state-%s.tar.gz",
			time.Now().Format("20060102-150405")))
	}
	abs, err := filepath.Abs(backup)
	if err != nil {
		return fmt.Errorf("resolve backup path: %w", err)
	}
	cmd := exec.Command("tar", "-C", filepath.Dir(stateDir), "-czf", abs, filepath.Base(stateDir))
	out, err := cmd.CombinedOutput()
	if err != nil {
		return fmt.Errorf("%v: %s", err, strings.TrimSpace(string(out)))
	}
	return nil
}
