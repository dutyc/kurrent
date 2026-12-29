// state_prep.go：状态根预检、目录准备与旧仓库内状态迁移。
//
// 部署身份与仓库路径解耦后，运行时状态必须落在仓库之外。首次部署前由 init
// 预检（Docker/Compose、WebUI 构建产物、状态根属主与可写性、旧状态检测），
// 再创建目录并种下容器启动前必须存在的文件（否则 Docker 以 root 建目录）。
// --adopt-state 把旧布局（仓库内 control_plane/state、storager/state 等）
// 停栈、复制并校验到新布局，验证成功后删除旧副本。
package deploy

import (
	"bytes"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"hexchora/cli/internal/fsx"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
)

// effectiveUID / statPath 变量化供测试注入属主与存在性判定。
var (
	effectiveUID  = os.Geteuid
	statPath      = os.Stat
	removeAllPath = os.RemoveAll
)

const chownRemediation = `sudo chown -R "$(id -u):$(id -g)" %s`

// ensureDir 创建目录并收敛到指定权限（公共派生件用 0755）。
func ensureDir(path string, perm os.FileMode) error {
	if err := os.MkdirAll(path, perm); err != nil {
		return fmt.Errorf("create %s: %w", path, err)
	}
	if err := os.Chmod(path, perm); err != nil {
		return fmt.Errorf("chmod %s: %w", path, err)
	}
	return nil
}

// seedFile 仅在文件缺失时写入并收敛权限：已有运行态文件（台账/租约/凭据）不被覆盖。
func seedFile(path string, data []byte, perm os.FileMode) error {
	if _, err := statPath(path); err == nil {
		return nil
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return fmt.Errorf("create %s: %w", filepath.Dir(path), err)
	}
	if err := fsx.WriteFileAtomic(path, data, perm); err != nil {
		return fmt.Errorf("seed %s: %w", path, err)
	}
	return nil
}

// MasterKeyBytes 是 CA 主密钥的固定长度（AES-256）。
const MasterKeyBytes = 32

// EnsureMasterKey 幂等准备 CA 主密钥：已存在时只校验长度与权限，不覆盖；
// 缺失时生成 32 字节随机密钥（系统部署 0400，其他部署 0600）。
func EnsureMasterKey(q DeployQuery) (string, error) {
	path := q.MasterKeyFile()
	if path == "" {
		return "", fmt.Errorf("cannot determine the CA master key path (set HEXCHORA_CA_MASTER_KEY_FILE)")
	}
	if pathWithin(path, q.StateDir) {
		return "", fmt.Errorf("CA master key %s must be outside the state root %s", path, q.StateDir)
	}
	perm := os.FileMode(0o600)
	if filepath.Clean(q.StateDir) == filepath.Clean(DefaultStateRoot) {
		perm = 0o400
	}
	fi, err := statPath(path)
	if err == nil {
		if fi.IsDir() {
			return "", fmt.Errorf("CA master key path is a directory: %s", path)
		}
		if mode := fi.Mode().Perm(); mode != 0o400 && mode != 0o600 {
			return "", fmt.Errorf("CA master key %s has insecure mode %04o; set it to 0400 or 0600", path, mode)
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return "", fmt.Errorf("read CA master key %s: %w", path, err)
		}
		if len(data) != MasterKeyBytes {
			return "", fmt.Errorf("CA master key %s must be exactly %d bytes (got %d)", path, MasterKeyBytes, len(data))
		}
		return path, nil
	}
	if !os.IsNotExist(err) {
		return "", fmt.Errorf("inspect CA master key %s: %w", path, err)
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return "", fmt.Errorf("create %s: %w", filepath.Dir(path), err)
	}
	key := make([]byte, MasterKeyBytes)
	if _, err := rand.Read(key); err != nil {
		return "", fmt.Errorf("generate CA master key: %w", err)
	}
	if err := fsx.WriteFileAtomic(path, key, perm); err != nil {
		return "", fmt.Errorf("write CA master key %s: %w", path, err)
	}
	return path, nil
}

// AssertOwnedAndWritable 校验路径属于当前用户且可写；不存在视为通过（准备阶段会创建）。
// 属主不符时给出可直接执行的 chown 修复命令。
func AssertOwnedAndWritable(path string) error {
	fi, err := statPath(path)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("inspect %s: %w", path, err)
	}
	if st, ok := fi.Sys().(*syscall.Stat_t); ok && effectiveUID() != 0 && int(st.Uid) != effectiveUID() {
		return fmt.Errorf("%s is owned by uid %d, but hexchora runs as uid %d; fix it with:\n  %s",
			path, st.Uid, effectiveUID(), fmt.Sprintf(chownRemediation, path))
	}
	if err := syscall.Access(path, 0x2); err != nil { // W_OK
		return fmt.Errorf("%s is not writable by uid %d; fix its permissions or pass another --state-dir", path, effectiveUID())
	}
	return nil
}

// AssertStateRootPlacement 校验状态根落在本地文件系统、且不在用户主目录内：
// SQLite 的 WAL 与文件锁不支持 NFS/CIFS；生产状态根应位于系统路径而不是某个
// 用户的家目录。--allow-home-state 仅用于一次性的实验部署。
func AssertStateRootPlacement(stateDir string, allowHome bool) error {
	if !allowHome {
		if home := fsx.UserHomeDir(); home != "" && pathWithin(stateDir, home) {
			return fmt.Errorf("state root %s is inside the user home directory; choose a system path such as %s "+
				"(pass --allow-home-state only for a disposable lab deployment)", stateDir, DefaultStateRoot)
		}
	}
	return AssertLocalFilesystem(stateDir)
}

// pathWithin 判断 path 是否等于 base 或位于其下（两者均为绝对路径）。
func pathWithin(path, base string) bool {
	rel, err := filepath.Rel(base, path)
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(os.PathSeparator)))
}

// AssertLocalFilesystem 拒绝把状态根放在 NFS/CIFS 等网络文件系统上（最近的已存在祖先判定）。
func AssertLocalFilesystem(path string) error {
	probe := filepath.Clean(path)
	for {
		if _, err := statPath(probe); err == nil {
			break
		} else if !os.IsNotExist(err) {
			return fmt.Errorf("inspect %s: %w", probe, err)
		}
		parent := filepath.Dir(probe)
		if parent == probe {
			return nil
		}
		probe = parent
	}
	var st syscall.Statfs_t
	if err := syscall.Statfs(probe, &st); err != nil {
		return fmt.Errorf("inspect filesystem of %s: %w", path, err)
	}
	switch uint32(st.Type) {
	case 0x6969, 0x517B, 0xFF534D42, 0xFE534D42: // NFS, SMB, CIFS, SMB2
		return fmt.Errorf("state root %s is on a network filesystem (type 0x%x); SQLite requires a local filesystem", path, uint32(st.Type))
	}
	return nil
}

// firstForeignOwner 返回树中第一个不属于当前用户的路径（不存在/全属主正确返回 ""）。
func firstForeignOwner(path string) (string, error) {
	if effectiveUID() == 0 {
		return "", nil
	}
	foreign := ""
	err := filepath.WalkDir(path, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		fi, err := d.Info()
		if err != nil {
			return err
		}
		if st, ok := fi.Sys().(*syscall.Stat_t); ok && int(st.Uid) != effectiveUID() {
			foreign = p
			return fs.SkipAll
		}
		return nil
	})
	return foreign, err
}

// shellQuotePath 在路径含 shell 元字符时加单引号，保证修复命令可直接粘贴执行。
func shellQuotePath(path string) string {
	if !strings.ContainsAny(path, " \t'\"\\$`") {
		return path
	}
	return `'` + strings.ReplaceAll(path, `'`, `'\''`) + `'`
}

// LegacyPreflightPaths 迁移预检覆盖的旧状态根：控制面旧布局 + 同机存储节点旧状态。
func LegacyPreflightPaths(q DeployQuery, legacy legacyLayout) []string {
	paths := append([]string{}, legacy.paths...)
	if storage := DetectLegacyStorageState(filepath.Join(q.RepoRoot, "storager")); storage.Present() {
		paths = append(paths, storage.paths...)
	}
	return paths
}

// AssertLegacyOwnership 校验旧状态树属主；任一文件不属于当前用户时，
// 用一条 chown 命令列出全部需修复的根——逐条报会让用户反复重跑才发现下一个。
func AssertLegacyOwnership(paths []string) error {
	var roots, offenders []string
	for _, p := range paths {
		foreign, err := firstForeignOwner(p)
		if err != nil {
			return fmt.Errorf("inspect legacy state %s: %w", p, err)
		}
		if foreign != "" {
			roots = append(roots, p)
			offenders = append(offenders, foreign)
		}
	}
	if len(roots) == 0 {
		return nil
	}
	quoted := make([]string, len(roots))
	for i, p := range roots {
		quoted[i] = shellQuotePath(p)
	}
	return fmt.Errorf("legacy state contains files owned by another user:\n  %s\nfix it with:\n  %s",
		strings.Join(offenders, "\n  "), fmt.Sprintf(chownRemediation, strings.Join(quoted, " ")))
}

// dockerComposeReady 预检 docker CLI 与 compose v2 可用。
func dockerComposeReady() error {
	if _, err := exec.LookPath("docker"); err != nil {
		return fmt.Errorf("docker is not installed or not on PATH (hexchora drives the deployment with docker compose)")
	}
	cmd := exec.Command("docker", "compose", "version")
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("docker compose v2 is not available (`docker compose version` failed): %w", err)
	}
	return nil
}

// ControlPlaneBuildReady 校验 WebUI 构建产物存在且属于当前用户。
// 让 compose 去创建 dist 会得到 root 所有的目录，后续构建再也写不进去。
func ControlPlaneBuildReady(repoRoot string) error {
	index := filepath.Join(repoRoot, "webui", "app", "dist", "index.html")
	fi, err := statPath(index)
	if err != nil {
		if os.IsNotExist(err) {
			return fmt.Errorf("the WebUI build is missing: %s\nbuild it first: (cd %s/webui/app && npm ci && npm run build)",
				index, repoRoot)
		}
		return fmt.Errorf("inspect %s: %w", index, err)
	}
	if fi.IsDir() {
		return fmt.Errorf("the WebUI build path is a directory, not a build output: %s", index)
	}
	if st, ok := fi.Sys().(*syscall.Stat_t); ok && effectiveUID() != 0 && int(st.Uid) != effectiveUID() {
		p := filepath.Join(repoRoot, "webui", "app", "dist")
		return fmt.Errorf("%s is owned by uid %d; Docker created it as root. Remove it and rebuild:\n  sudo rm -rf %s\n  (cd %s/webui/app && npm ci && npm run build)",
			p, st.Uid, p, repoRoot)
	}
	return nil
}

// PreflightControlPlane 首次部署/重跑的只读预检；不修改任何文件。
func PreflightControlPlane(q DeployQuery, legacy legacyLayout, adopt bool) error {
	if err := dockerComposeReady(); err != nil {
		return err
	}
	for _, dir := range []string{
		filepath.Join(q.RepoRoot, "control_plane"),
		filepath.Join(q.RepoRoot, "storager"),
	} {
		if !fsx.IsDir(dir) {
			return fmt.Errorf("repository layout is incomplete: %s is missing (pass --dir with the checkout root)", dir)
		}
	}
	if err := ControlPlaneBuildReady(q.RepoRoot); err != nil {
		return err
	}
	if err := AssertRecordedStatePresent(q); err != nil {
		return err
	}
	if err := AssertOwnedAndWritable(q.StateDir); err != nil {
		return err
	}
	if dir := fsx.UserCredentialsDir(); dir != "" {
		if err := AssertOwnedAndWritable(dir); err != nil {
			return err
		}
	}
	if legacy.Present() {
		if !adopt {
			return fmt.Errorf("an existing deployment predates the state-root layout:\n  %s\n"+
				"rerun with --adopt-state to migrate it into %s (the old stacks are stopped and the copies removed after verification)",
				strings.Join(legacy.paths, "\n  "), q.StateDir)
		}
		// init 在同一次迁移里也接管存储节点旧状态（agent 状态/PKI/日志），
		// 属主检查必须一并前置：否则停栈并复制控制面状态后才失败，留下半迁移现场。
		if err := AssertLegacyOwnership(LegacyPreflightPaths(q, legacy)); err != nil {
			return err
		}
		// 迁移失败（凭据交换/自检）后状态根已有本机副本，记录仍为 bootstrapping：
		// 这是同一次事务的续跑，不能按“目标非空”拒绝；其余情况按角色检查子树。
		if !resumableBootstrap(q) {
			if err := AssertControlPlaneTargetAdoptable(q.RepoRoot, q); err != nil {
				return err
			}
			storagerDir := filepath.Join(q.RepoRoot, "storager")
			if DetectLegacyStorageState(storagerDir).Present() ||
				q.Record == nil || !q.Record.Roles.Storage {
				if err := AssertStorageTargetAdoptable(storagerDir, q); err != nil {
					return err
				}
			}
		}
	}
	if effectiveUID() == 0 {
		fmt.Fprintln(os.Stderr, "hexchora: running as root; management credentials are installed into /root/.hexchora")
	}
	return nil
}

// AssertRecordedStatePresent 部署记录存在但状态根消失：不能悄悄新建一个空部署
// （台账、PKI 与节点身份都在里面）。
func AssertRecordedStatePresent(q DeployQuery) error {
	if q.Record == nil {
		return nil
	}
	if _, err := statPath(q.StateDir); os.IsNotExist(err) {
		return fmt.Errorf("the deployment record %s points at the state root %s, which no longer exists;\n"+
			"restore it from a backup, or remove the record to start a fresh deployment",
			DeploymentRecordPath(q.StateDir), q.StateDir)
	}
	return nil
}

// resumableBootstrap 判断状态根是否属于一次中断的本机部署（记录匹配且仍在 bootstrapping）。
func resumableBootstrap(q DeployQuery) bool {
	rec := q.Record
	return rec != nil &&
		rec.StateDir == q.StateDir &&
		rec.Roles.ControlPlane &&
		rec.Status == StatusBootstrapping
}

const stateMigrationMarker = ".adopt-state.json"

type stateMigrationMark struct {
	StateDir  string `json:"stateDir"`
	Committed bool   `json:"committed"`
}

func readMigrationMarker(path string, q DeployQuery) (stateMigrationMark, bool) {
	data, err := os.ReadFile(path)
	if err != nil {
		return stateMigrationMark{}, false
	}
	var mark stateMigrationMark
	if json.Unmarshal(data, &mark) != nil || mark.StateDir == "" ||
		filepath.Clean(mark.StateDir) != filepath.Clean(q.StateDir) {
		return stateMigrationMark{}, false
	}
	return mark, true
}

func migrationMarkerMatches(path string, q DeployQuery) bool {
	_, ok := readMigrationMarker(path, q)
	return ok
}

// MarkControlPlaneMigration records an in-progress control-plane adoption so a
// retry after a later failure is allowed without treating unrelated state as resumable.
func MarkControlPlaneMigration(q DeployQuery) error {
	return writeMigrationMarker(controlPlaneMigrationMarkerPath(q), q, false)
}

func CommitControlPlaneMigration(q DeployQuery) error {
	return writeMigrationMarker(controlPlaneMigrationMarkerPath(q), q, true)
}

func ControlPlaneMigrationCommitted(q DeployQuery) bool {
	mark, ok := readMigrationMarker(controlPlaneMigrationMarkerPath(q), q)
	return ok && mark.Committed
}

func ClearControlPlaneMigration(q DeployQuery) error {
	return clearMigrationMarker(controlPlaneMigrationMarkerPath(q), "control-plane")
}

func controlPlaneMigrationMarkerPath(q DeployQuery) string {
	return filepath.Join(q.ControlPlane().Root, stateMigrationMarker)
}

// MarkStorageMigration records an in-progress storage adoption so a retry after
// a later failure is allowed without treating unrelated storage state as resumable.
func MarkStorageMigration(q DeployQuery) error {
	return writeMigrationMarker(storageMigrationMarkerPath(q), q, false)
}

func CommitStorageMigration(q DeployQuery) error {
	return writeMigrationMarker(storageMigrationMarkerPath(q), q, true)
}

func StorageMigrationCommitted(q DeployQuery) bool {
	mark, ok := readMigrationMarker(storageMigrationMarkerPath(q), q)
	return ok && mark.Committed
}

func ClearStorageMigration(q DeployQuery) error {
	return clearMigrationMarker(storageMigrationMarkerPath(q), "storage")
}

func storageMigrationMarkerPath(q DeployQuery) string {
	return filepath.Join(q.Storager("").Root, stateMigrationMarker)
}

func writeMigrationMarker(path string, q DeployQuery, committed bool) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return fmt.Errorf("create %s: %w", filepath.Dir(path), err)
	}
	data, err := json.Marshal(stateMigrationMark{
		StateDir:  q.StateDir,
		Committed: committed,
	})
	if err != nil {
		return fmt.Errorf("encode migration marker: %w", err)
	}
	if err := fsx.WriteFileAtomic(path, append(data, '\n'), 0o600); err != nil {
		return fmt.Errorf("write %s: %w", path, err)
	}
	return nil
}

func clearMigrationMarker(path, label string) error {
	if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
		return fmt.Errorf("remove %s migration marker: %w", label, err)
	}
	return nil
}

// AssertControlPlaneTargetAdoptable checks only the control-plane subtree so a
// shared state root with storage state is allowed. A non-empty subtree is accepted
// when it carries this deployment's migration marker or only contains files
// already copied from the legacy control-plane state.
func AssertControlPlaneTargetAdoptable(repoRoot string, q DeployQuery) error {
	target := q.ControlPlane().Root
	entries, err := os.ReadDir(target)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("inspect control-plane state directory %s: %w", target, err)
	}
	if len(entries) == 0 {
		return nil
	}
	if migrationMarkerMatches(controlPlaneMigrationMarkerPath(q), q) {
		return nil
	}
	if controlPlaneTargetMatchesLegacy(repoRoot, q, target) {
		return nil
	}
	return fmt.Errorf("control-plane state directory already contains data: %s (choose an empty --state-dir or remove %s before adopting legacy state)",
		target, target)
}

func controlPlaneTargetMatchesLegacy(repoRoot string, q DeployQuery, target string) bool {
	legacy := LegacyControlPlanePaths(repoRoot)
	legacyDnsmasq := map[string]bool{
		"dnsmasq.conf": true, "dhcp-hosts.conf": true, "dnsmasq.leases": true,
	}
	ok := true
	_ = filepath.WalkDir(target, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			ok = false
			return err
		}
		if d.IsDir() {
			return nil
		}
		rel, err := filepath.Rel(target, path)
		if err != nil {
			ok = false
			return err
		}
		parts := strings.Split(rel, string(os.PathSeparator))
		var src string
		switch {
		case parts[0] == "state":
			src = filepath.Join(legacy.State, filepath.Join(parts[1:]...))
		case len(parts) == 2 && parts[0] == "dnsmasq" && legacyDnsmasq[parts[1]]:
			src = filepath.Join(repoRoot, "dnsmasq", parts[1])
		}
		if src == "" || !filesEqual(path, src) {
			ok = false
			return fs.SkipAll
		}
		return nil
	})
	return ok
}

// AssertStorageTargetAdoptable checks only the storager subtree so a shared
// state root with control-plane state is allowed. A non-empty storager subtree
// is accepted when it carries the marker for an interrupted adoption or only
// contains files already copied from this legacy state (including the CP trust anchor).
func AssertStorageTargetAdoptable(storagerDir string, q DeployQuery) error {
	target := q.Storager("").Root
	entries, err := os.ReadDir(target)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("inspect storage state directory %s: %w", target, err)
	}
	if len(entries) == 0 {
		return nil
	}
	if migrationMarkerMatches(storageMigrationMarkerPath(q), q) {
		return nil
	}
	if storageTargetMatchesLegacy(storagerDir, q, target) {
		return nil
	}
	return fmt.Errorf("storage state directory already contains data: %s (choose an empty --state-dir or remove %s before adopting legacy state)",
		target, target)
}

func storageTargetMatchesLegacy(storagerDir string, q DeployQuery, target string) bool {
	repoRoot := filepath.Dir(storagerDir)
	legacySources := []struct{ targetRel, source string }{
		{"state", filepath.Join(storagerDir, "state")},
		{"bootstrap", filepath.Join(storagerDir, "bootstrap")},
		{"logs", filepath.Join(storagerDir, "agent", "logs")},
	}
	ok := true
	_ = filepath.WalkDir(target, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			ok = false
			return err
		}
		if d.IsDir() {
			return nil
		}
		rel, err := filepath.Rel(target, path)
		if err != nil {
			ok = false
			return err
		}
		parts := strings.Split(rel, string(os.PathSeparator))
		if len(parts) == 2 && parts[0] == "certs" && parts[1] == "cp-ca.crt" {
			return nil
		}
		var src string
		for _, item := range legacySources {
			if parts[0] == item.targetRel {
				src = filepath.Join(item.source, filepath.Join(parts[1:]...))
				break
			}
		}
		if src == "" && len(parts) >= 2 && parts[0] == "pki" &&
			(strings.HasPrefix(parts[1], "agent-") || strings.HasPrefix(parts[1], "nvmet-")) {
			src = filepath.Join(repoRoot, "control_plane", "state", "pki", "components",
				filepath.Join(parts[1:]...))
		}
		if src == "" || !filesEqual(path, src) {
			ok = false
			return fs.SkipAll
		}
		return nil
	})
	return ok
}

const maxAdoptionCompareBytes = 256 << 20

func filesEqual(a, b string) bool {
	fa, err := os.Lstat(a)
	if err != nil || !fa.Mode().IsRegular() {
		return false
	}
	fb, err := os.Lstat(b)
	if err != nil || !fb.Mode().IsRegular() {
		return false
	}
	if fa.Size() != fb.Size() || fa.Size() > maxAdoptionCompareBytes {
		return false
	}
	f1, err := os.Open(a)
	if err != nil {
		return false
	}
	defer f1.Close()
	f2, err := os.Open(b)
	if err != nil {
		return false
	}
	defer f2.Close()
	buf1 := make([]byte, 64*1024)
	buf2 := make([]byte, 64*1024)
	for {
		n1, err1 := io.ReadFull(f1, buf1)
		n2, err2 := io.ReadFull(f2, buf2)
		if n1 != n2 || !bytes.Equal(buf1[:n1], buf2[:n2]) {
			return false
		}
		done1 := err1 == io.EOF || err1 == io.ErrUnexpectedEOF
		done2 := err2 == io.EOF || err2 == io.ErrUnexpectedEOF
		if done1 || done2 {
			return done1 && done2
		}
		if err1 != nil || err2 != nil {
			return false
		}
	}
}

// PrepareControlPlaneState 创建控制面状态布局并种下 compose 文件挂载点。
// 容器启动前这些文件必须存在，否则 Docker 会以 root 创建同名目录。
func PrepareControlPlaneState(paths ControlPlanePaths) error {
	for _, dir := range []string{paths.Root, paths.State, paths.Dnsmasq} {
		if err := fsx.EnsurePrivateDir(dir); err != nil {
			return err
		}
	}
	if err := fsx.EnsurePrivateDir(paths.Bootstrap); err != nil {
		return err
	}
	for _, dir := range []string{
		filepath.Join(paths.State, "certs"),
		filepath.Join(paths.State, "pki", "nginx"),
	} {
		if err := ensureDir(dir, 0o755); err != nil {
			return err
		}
	}
	files := []struct {
		path string
		data string
		perm os.FileMode
	}{
		{filepath.Join(paths.Dnsmasq, "dnsmasq.conf"), "# rendered by the control plane from spec.networking at startup\n", 0o644},
		{filepath.Join(paths.Dnsmasq, "dhcp-hosts.conf"), "", 0o644},
		{filepath.Join(paths.Dnsmasq, "dnsmasq.leases"), "", 0o644},
	}
	for _, f := range files {
		if err := seedFile(f.path, []byte(f.data), f.perm); err != nil {
			return err
		}
	}
	return nil
}

// PrepareStoragerState 创建节点状态布局（身份、引导凭据、组件 PKI、日志、CP 信任锚目录）。
func PrepareStoragerState(paths StoragerPaths) error {
	for _, dir := range []string{
		paths.Root, paths.State, paths.Bootstrap, paths.PKI, paths.Logs, paths.Certs,
	} {
		if err := fsx.EnsurePrivateDir(dir); err != nil {
			return err
		}
	}
	if err := ensureDir(paths.Root, 0o755); err != nil {
		return err
	}
	if paths.LioTarget != "" {
		if err := ensureDir(paths.LioTarget, 0o755); err != nil {
			return err
		}
	}
	if paths.LioSaveconfig != "" {
		if err := seedFile(paths.LioSaveconfig, []byte("{}\n"), 0o600); err != nil {
			return err
		}
	}
	if err := fsx.EnsurePrivateDir(paths.PKI); err != nil {
		return err
	}
	if err := fsx.EnsurePrivateDir(paths.Certs); err != nil {
		return err
	}
	if paths.AgentPKI != "" {
		if err := fsx.EnsurePrivateDir(paths.AgentPKI); err != nil {
			return err
		}
	}
	if paths.NvmetPKI != "" {
		if err := fsx.EnsurePrivateDir(paths.NvmetPKI); err != nil {
			return err
		}
	}
	return nil
}

// legacyLayout 检测到的旧布局路径（仓库内状态）。
type legacyLayout struct {
	paths []string
}

func (l legacyLayout) Present() bool { return len(l.paths) > 0 }

// Paths 旧布局中实际存在的状态路径。
func (l legacyLayout) Paths() []string { return l.paths }

// LegacyControlPlanePaths 仓库内旧控制面布局（control_plane/，与新状态根的
// control-plane/ 区分）。
func LegacyControlPlanePaths(repoRoot string) ControlPlanePaths {
	root := filepath.Join(repoRoot, "control_plane")
	state := filepath.Join(root, "state")
	return ControlPlanePaths{
		Root:       root,
		State:      state,
		Config:     filepath.Join(root, "config"),
		Dnsmasq:    filepath.Join(repoRoot, "dnsmasq"),
		Bootstrap:  filepath.Join(root, "bootstrap"),
		AdminConf:  filepath.Join(state, "admin.conf"),
		ServerCert: filepath.Join(state, "certs", "server.crt"),
	}
}

// DetectLegacyControlPlaneState 返回仓库内旧控制面状态路径；空目录不算（失败重跑残留）。
func DetectLegacyControlPlaneState(repoRoot string) legacyLayout {
	cp := LegacyControlPlanePaths(repoRoot)
	var paths []string
	for _, p := range []string{
		cp.State,
		filepath.Join(repoRoot, "dnsmasq", "dnsmasq.conf"),
		filepath.Join(repoRoot, "dnsmasq", "dhcp-hosts.conf"),
		filepath.Join(repoRoot, "dnsmasq", "dnsmasq.leases"),
	} {
		if nonEmptyPath(p) {
			paths = append(paths, p)
		}
	}
	return legacyLayout{paths: paths}
}

// DetectLegacyStorageState 返回仓库内旧节点状态路径。
func DetectLegacyStorageState(storagerDir string) legacyLayout {
	var paths []string
	for _, p := range []string{
		filepath.Join(storagerDir, "state"),
		filepath.Join(storagerDir, "bootstrap"),
		filepath.Join(storagerDir, "agent", "logs"),
	} {
		if nonEmptyPath(p) {
			paths = append(paths, p)
		}
	}
	return legacyLayout{paths: paths}
}

// nonEmptyPath 路径存在且（目录非空或文件非空）。
func nonEmptyPath(path string) bool {
	fi, err := statPath(path)
	if err != nil {
		return false
	}
	if fi.IsDir() {
		entries, err := os.ReadDir(path)
		return err == nil && len(entries) > 0
	}
	return fi.Size() > 0
}

// AdoptControlPlaneState 把旧控制面状态复制到新状态根（含节点组件 PKI 迁移）。
// 调用前栈已停止，且新状态根为空；复制逐文件做 SHA-256 校验。
func AdoptControlPlaneState(repoRoot string, q DeployQuery) error {
	legacy := LegacyControlPlanePaths(repoRoot)
	target := q.ControlPlane()
	if fsx.IsDir(legacy.State) {
		if err := copyTreeVerified(legacy.State, target.State); err != nil {
			return fmt.Errorf("migrate control-plane state: %w", err)
		}
	}
	for _, name := range []string{"dnsmasq.conf", "dhcp-hosts.conf", "dnsmasq.leases"} {
		src := filepath.Join(repoRoot, "dnsmasq", name)
		if !fsx.FileExists(src) {
			continue
		}
		data, err := os.ReadFile(src)
		if err != nil {
			return fmt.Errorf("read %s: %w", src, err)
		}
		if err := seedFile(filepath.Join(target.Dnsmasq, name), data, 0o644); err != nil {
			return err
		}
	}
	return adoptNodePKI(legacy.State, q.StateDir)
}

// adoptNodePKI 把旧控制面 state 内的节点组件 PKI 复制到 <state>/storager/pki/。
// issued.yml 仍是证书台账权威；这里只恢复节点运行所需的 cert/key 文件。
func adoptNodePKI(legacyState, stateRoot string) error {
	srcRoot := filepath.Join(legacyState, "pki", "components")
	if !fsx.IsDir(srcRoot) {
		return nil
	}
	entries, err := os.ReadDir(srcRoot)
	if err != nil {
		return fmt.Errorf("read %s: %w", srcRoot, err)
	}
	for _, e := range entries {
		name := e.Name()
		if !strings.HasPrefix(name, "agent-") && !strings.HasPrefix(name, "nvmet-") {
			continue
		}
		src := filepath.Join(srcRoot, name)
		dst := filepath.Join(stateRoot, "storager", "pki", name)
		if err := adoptNodePKIDir(src, dst); err != nil {
			return fmt.Errorf("migrate node PKI %s: %w", name, err)
		}
	}
	return nil
}

// adoptNodePKIDir 在新状态根已有 PKI 时保留既有文件：全部一致或缺失时才补齐，
// 任一文件分叉则整目录跳过，避免旧控制面副本覆盖运行中节点已轮换的证书。
func adoptNodePKIDir(src, dst string) error {
	dstInfo, err := os.Lstat(dst)
	if os.IsNotExist(err) {
		return copyTreeVerified(src, dst)
	}
	if err != nil {
		return err
	}
	if !dstInfo.IsDir() || dstInfo.Mode()&fs.ModeSymlink != 0 {
		return fmt.Errorf("node PKI target %s is not a directory", dst)
	}
	missing, diverged, err := comparePKITree(src, dst)
	if err != nil {
		return err
	}
	if diverged {
		fmt.Fprintf(os.Stderr, "hexchora: keeping existing node PKI %s (differs from legacy control-plane state)\n", dst)
		return nil
	}
	for _, rel := range missing {
		srcPath := filepath.Join(src, rel)
		dstPath := filepath.Join(dst, rel)
		info, err := os.Lstat(srcPath)
		if err != nil {
			return err
		}
		if !info.Mode().IsRegular() {
			return fmt.Errorf("refusing to migrate special file %s", srcPath)
		}
		if err := os.MkdirAll(filepath.Dir(dstPath), 0o700); err != nil {
			return err
		}
		if err := copyFile(srcPath, dstPath, info.Mode().Perm()); err != nil {
			return err
		}
	}
	if len(missing) == 0 {
		return nil
	}
	return verifyTree(src, dst)
}

func comparePKITree(src, dst string) ([]string, bool, error) {
	srcFiles := make(map[string]struct{})
	err := filepath.WalkDir(src, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			return nil
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		if d.Type()&fs.ModeSymlink != 0 {
			return fmt.Errorf("refusing to migrate symlink %s", path)
		}
		info, err := d.Info()
		if err != nil {
			return err
		}
		if !info.Mode().IsRegular() {
			return fmt.Errorf("refusing to migrate special file %s", path)
		}
		srcFiles[rel] = struct{}{}
		return nil
	})
	if err != nil {
		return nil, false, err
	}
	var missing []string
	diverged := false
	for rel := range srcFiles {
		srcPath := filepath.Join(src, rel)
		dstPath := filepath.Join(dst, rel)
		info, err := os.Lstat(dstPath)
		if os.IsNotExist(err) {
			missing = append(missing, rel)
			continue
		}
		if err != nil {
			return nil, false, err
		}
		if !info.Mode().IsRegular() || !filesEqual(dstPath, srcPath) {
			diverged = true
			break
		}
	}
	if !diverged {
		err = filepath.WalkDir(dst, func(path string, d fs.DirEntry, err error) error {
			if err != nil {
				return err
			}
			if d.IsDir() {
				return nil
			}
			rel, err := filepath.Rel(dst, path)
			if err != nil {
				return err
			}
			if _, ok := srcFiles[rel]; !ok {
				diverged = true
				return fs.SkipAll
			}
			return nil
		})
		if err != nil {
			return nil, false, err
		}
	}
	return missing, diverged, nil
}

// AdoptStorageState 把旧节点状态复制到新状态根。
func AdoptStorageState(storagerDir string, q DeployQuery) error {
	target := q.Storager("")
	for _, item := range []struct{ src, dst string }{
		{filepath.Join(storagerDir, "state"), target.State},
		{filepath.Join(storagerDir, "bootstrap"), target.Bootstrap},
		{filepath.Join(storagerDir, "agent", "logs"), target.Logs},
	} {
		if !fsx.IsDir(item.src) {
			continue
		}
		if err := copyTreeVerified(item.src, item.dst); err != nil {
			return fmt.Errorf("migrate %s: %w", item.src, err)
		}
	}
	if err := adoptNodePKI(filepath.Join(filepath.Dir(storagerDir), "control_plane", "state"), q.StateDir); err != nil {
		return err
	}
	// CP 信任锚：旧布局下 nginx 证书在控制面 state/certs；复制为节点副本（--cp-ca 仍可覆盖）。
	legacyCA := filepath.Join(filepath.Dir(storagerDir), "control_plane", "state", "certs", "server.crt")
	if fsx.FileExists(legacyCA) {
		data, err := os.ReadFile(legacyCA)
		if err != nil {
			return fmt.Errorf("read %s: %w", legacyCA, err)
		}
		if err := os.MkdirAll(target.Certs, 0o700); err != nil {
			return err
		}
		if err := fsx.WriteFileAtomic(target.CPCA, data, 0o644); err != nil {
			return fmt.Errorf("write %s: %w", target.CPCA, err)
		}
	}
	return nil
}

// RemoveLegacyControlPlaneState 验证成功后删除旧控制面状态副本（保留代码与 .example）。
func RemoveLegacyControlPlaneState(repoRoot string) error {
	cp := LegacyControlPlanePaths(repoRoot)
	for _, p := range []string{
		cp.State,
		filepath.Join(repoRoot, "dnsmasq", "dnsmasq.conf"),
		filepath.Join(repoRoot, "dnsmasq", "dhcp-hosts.conf"),
		filepath.Join(repoRoot, "dnsmasq", "dnsmasq.leases"),
	} {
		if err := removeAllPath(p); err != nil {
			return fmt.Errorf("remove legacy %s: %w", p, err)
		}
	}
	return nil
}

// RemoveLegacyStorageState 删除旧节点状态副本。
func RemoveLegacyStorageState(storagerDir string) error {
	for _, p := range []string{
		filepath.Join(storagerDir, "state"),
		filepath.Join(storagerDir, "bootstrap"),
		filepath.Join(storagerDir, "agent", "logs"),
	} {
		if err := removeAllPath(p); err != nil {
			return fmt.Errorf("remove legacy %s: %w", p, err)
		}
	}
	return nil
}

// copyTreeVerified 复制目录树（保留权限）并逐文件校验 SHA-256；拒绝符号链接。
func copyTreeVerified(src, dst string) error {
	if err := os.MkdirAll(dst, 0o700); err != nil {
		return err
	}
	err := filepath.WalkDir(src, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		info, err := d.Info()
		if err != nil {
			return err
		}
		if d.Type()&fs.ModeSymlink != 0 {
			return fmt.Errorf("refusing to migrate symlink %s", path)
		}
		if d.IsDir() {
			return os.MkdirAll(target, info.Mode().Perm())
		}
		if !info.Mode().IsRegular() {
			return fmt.Errorf("refusing to migrate special file %s", path)
		}
		if err := os.MkdirAll(filepath.Dir(target), 0o700); err != nil {
			return err
		}
		if err := copyFile(path, target, info.Mode().Perm()); err != nil {
			return err
		}
		return nil
	})
	if err != nil {
		return err
	}
	return verifyTree(src, dst)
}

func copyFile(src, dst string, perm os.FileMode) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	// 续跑时目标可能是容器以 root 重写的文件：unlink 只需目录写权限，
	// 直接 O_TRUNC 会因文件属主/权限被拒（EACCES）。先删再以当前用户重建。
	if err := os.Remove(dst); err != nil && !os.IsNotExist(err) {
		return err
	}
	out, err := os.OpenFile(dst, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, perm)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, in); err != nil {
		out.Close()
		return err
	}
	if err := out.Chmod(perm); err != nil {
		out.Close()
		return err
	}
	return out.Close()
}

// verifyTree 逐文件比对 SHA-256，任一不一致即报错。
func verifyTree(src, dst string) error {
	return filepath.WalkDir(src, func(path string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		want, err := fsx.HashFile(path)
		if err != nil {
			return err
		}
		got, err := fsx.HashFile(filepath.Join(dst, rel))
		if err != nil {
			return err
		}
		if want != got {
			return fmt.Errorf("copy verification failed for %s (sha256 %s != %s)", rel, got, want)
		}
		return nil
	})
}
