// deployment.go：部署记录、稳定状态根与 compose 项目身份。
//
// 职责分层：仓库只承载声明、代码与可构建资产；运行时状态放在仓库之外的状态根
// （系统缺省 /var/lib/hexchora），因此移动/改名仓库不会改变部署身份。部署记录
// （<state>/deployment.yaml）保存本机的 compose 项目名、仓库根、状态根与角色，
// 是 CLI 解析部署上下文的唯一入口。
package deploy

import (
	"fmt"
	"hexchora/cli/internal/fsx"
	"os"
	"path/filepath"
	"strings"
	"time"

	"gopkg.in/yaml.v3"
)

const (
	DeploymentAPIVersion = "hexchora.io/v1"
	DeploymentKind       = "DeploymentRecord"

	DefaultComposeProject = "hexchora"
	DefaultStorageProject = "hexchora-storage"

	// DefaultStateRoot 系统部署的状态根（root 0700）；配置文件在 SystemConfigDir。
	DefaultStateRoot = "/var/lib/hexchora"
	SystemConfigDir  = "/etc/hexchora"

	StatusBootstrapping = "bootstrapping"
	StatusReady         = "ready"
	StatusDegraded      = "degraded"
)

type DeploymentRoles struct {
	ControlPlane bool `yaml:"controlPlane"`
	Storage      bool `yaml:"storage"`
}

type DeploymentRecord struct {
	APIVersion     string          `yaml:"apiVersion"`
	Kind           string          `yaml:"kind"`
	Project        string          `yaml:"project"`
	StorageProject string          `yaml:"storageProject"`
	RepoRoot       string          `yaml:"repoRoot"`
	StateDir       string          `yaml:"stateDir"`
	Roles          DeploymentRoles `yaml:"roles"`
	Status         string          `yaml:"status"`
	UpdatedAt      string          `yaml:"updatedAt"`
}

// DeploymentRecordPath 部署记录路径：HEXCHORA_DEPLOYMENT_FILE 覆盖（测试/多部署预留），
// 否则 <state>/deployment.yaml；状态根未知时返回 ""。
func DeploymentRecordPath(stateDir string) string {
	if p := strings.TrimSpace(os.Getenv("HEXCHORA_DEPLOYMENT_FILE")); p != "" {
		if abs, err := filepath.Abs(p); err == nil {
			return abs
		}
		return p
	}
	if strings.TrimSpace(stateDir) == "" {
		return ""
	}
	return filepath.Join(stateDir, "deployment.yaml")
}

// ReadDeploymentRecord 读取状态根下的部署记录；文件不存在返回 (nil, nil)。
// 记录是部署身份的权威：内容非法、或记录的 stateDir 与解析出的状态根不一致时
// 直接报错，不静默回退到仓库路径。
func ReadDeploymentRecord(stateDir string) (*DeploymentRecord, error) {
	path := DeploymentRecordPath(stateDir)
	if path == "" {
		return nil, nil
	}
	data, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("read deployment record %s: %w", path, err)
	}
	var rec DeploymentRecord
	if err := yaml.Unmarshal(data, &rec); err != nil {
		return nil, fmt.Errorf("parse deployment record %s: %w (remove it to start over)", path, err)
	}
	if rec.APIVersion != DeploymentAPIVersion || rec.Kind != DeploymentKind {
		return nil, fmt.Errorf("deployment record %s: apiVersion/kind must be %s/%s (remove it to start over)",
			path, DeploymentAPIVersion, DeploymentKind)
	}
	if !filepath.IsAbs(rec.RepoRoot) || !filepath.IsAbs(rec.StateDir) {
		return nil, fmt.Errorf("deployment record %s: repoRoot and stateDir must be absolute paths", path)
	}
	if stateDir != "" && filepath.Clean(rec.StateDir) != filepath.Clean(stateDir) {
		return nil, fmt.Errorf("deployment record %s records stateDir %s, but the resolved state root is %s; "+
			"the record belongs to another deployment (remove it or pass the matching --state-dir)",
			path, rec.StateDir, stateDir)
	}
	if rec.Project == "" {
		rec.Project = DefaultComposeProject
	}
	if rec.StorageProject == "" {
		rec.StorageProject = DefaultStorageProject
	}
	return &rec, nil
}

// WriteDeploymentRecord 原子写入状态根下的部署记录（0600；状态根 0700）。
func WriteDeploymentRecord(rec *DeploymentRecord) error {
	if !filepath.IsAbs(rec.StateDir) {
		return fmt.Errorf("deployment record stateDir must be an absolute path: %q", rec.StateDir)
	}
	path := DeploymentRecordPath(rec.StateDir)
	if path == "" {
		return fmt.Errorf("cannot determine the deployment record path")
	}
	rec.APIVersion = DeploymentAPIVersion
	rec.Kind = DeploymentKind
	if rec.Project == "" {
		rec.Project = DefaultComposeProject
	}
	if rec.StorageProject == "" {
		rec.StorageProject = DefaultStorageProject
	}
	rec.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
	body, err := yaml.Marshal(rec)
	if err != nil {
		return fmt.Errorf("serialize deployment record: %w", err)
	}
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return fmt.Errorf("create %s: %w", dir, err)
	}
	_ = os.Chmod(dir, 0o700)
	header := "# hexchora deployment record (written by hexchora init/join; identifies the deployment independently of the checkout path)\n"
	if err := fsx.WriteFileAtomic(path, append([]byte(header), body...), 0o600); err != nil {
		return fmt.Errorf("write deployment record %s: %w", path, err)
	}
	return nil
}

// AdoptLegacyDeploymentRecord 把旧位置 ~/.hexchora/deployment.yaml 的记录迁移到
// <state>/deployment.yaml：仅当目标记录缺失、旧记录指向同一状态根时执行，
// 写入目标成功后删除旧文件。返回是否发生迁移。
func AdoptLegacyDeploymentRecord(stateDir string) (bool, error) {
	target := DeploymentRecordPath(stateDir)
	if target == "" || fsx.FileExists(target) {
		return false, nil
	}
	legacyDir := fsx.UserCredentialsDir()
	if legacyDir == "" {
		return false, nil
	}
	legacy := filepath.Join(legacyDir, "deployment.yaml")
	data, err := os.ReadFile(legacy)
	if os.IsNotExist(err) {
		return false, nil
	}
	if err != nil {
		return false, fmt.Errorf("read legacy deployment record %s: %w", legacy, err)
	}
	var rec DeploymentRecord
	if err := yaml.Unmarshal(data, &rec); err != nil {
		return false, fmt.Errorf("parse legacy deployment record %s: %w (remove it to start over)", legacy, err)
	}
	if rec.APIVersion != DeploymentAPIVersion || rec.Kind != DeploymentKind {
		return false, fmt.Errorf("legacy deployment record %s: apiVersion/kind must be %s/%s (remove it to start over)",
			legacy, DeploymentAPIVersion, DeploymentKind)
	}
	if !filepath.IsAbs(rec.StateDir) {
		return false, nil
	}
	if filepath.Clean(rec.StateDir) != filepath.Clean(stateDir) {
		fmt.Fprintf(os.Stderr, "hexchora: legacy deployment record %s points to state root %s; leaving it in place for %s (remove it if that deployment is gone)\n",
			legacy, rec.StateDir, stateDir)
		return false, nil
	}
	if err := WriteDeploymentRecord(&rec); err != nil {
		return false, err
	}
	if err := os.Remove(legacy); err != nil {
		return false, fmt.Errorf("remove legacy deployment record %s: %w", legacy, err)
	}
	return true, nil
}

// RemoveLegacyDeploymentRecord 移除指向给定状态根的旧位置部署记录
// （~/.hexchora/deployment.yaml）。记录不存在或属于其他状态根时保留。
func RemoveLegacyDeploymentRecord(stateDir string) (bool, error) {
	legacyDir := fsx.UserCredentialsDir()
	if legacyDir == "" {
		return false, nil
	}
	legacy := filepath.Join(legacyDir, "deployment.yaml")
	data, err := os.ReadFile(legacy)
	if os.IsNotExist(err) {
		return false, nil
	}
	if err != nil {
		return false, fmt.Errorf("read legacy deployment record %s: %w", legacy, err)
	}
	var rec DeploymentRecord
	if err := yaml.Unmarshal(data, &rec); err != nil {
		return false, fmt.Errorf("parse legacy deployment record %s: %w (remove it to start over)", legacy, err)
	}
	if !filepath.IsAbs(rec.StateDir) || filepath.Clean(rec.StateDir) != filepath.Clean(stateDir) {
		return false, nil
	}
	if err := os.Remove(legacy); err != nil {
		return false, fmt.Errorf("remove legacy deployment record %s: %w", legacy, err)
	}
	return true, nil
}

// ResolveStateRoot 解析状态根：--state-dir ＞ HEXCHORA_STATE_DIR ＞ /var/lib/hexchora。
// 系统缺省需要 root；非 root 必须显式给出路径，避免运行时状态悄悄落在用户主目录。
func ResolveStateRoot(explicit string) (string, error) {
	state := strings.TrimSpace(explicit)
	if state == "" {
		state = strings.TrimSpace(os.Getenv("HEXCHORA_STATE_DIR"))
	}
	if state == "" {
		if effectiveUID() != 0 {
			return "", fmt.Errorf("state root is not set: pass --state-dir or set HEXCHORA_STATE_DIR "+
				"(the system default %s is root-owned)", DefaultStateRoot)
		}
		state = DefaultStateRoot
	}
	abs, err := filepath.Abs(state)
	if err != nil {
		return "", fmt.Errorf("resolve state directory: %w", err)
	}
	return filepath.Clean(abs), nil
}

// ControlPlanePaths 控制面状态/引导交换/派生配置的宿主路径。
type ControlPlanePaths struct {
	Root       string // <state>/control-plane
	State      string // 容器 /app/state
	Config     string // 容器 /app/config
	Dnsmasq    string // 容器 /app/dnsmasq
	Bootstrap  string // 容器 /app/bootstrap（一次性引导交换）
	AdminConf  string // 控制面侧管理凭据（交换源）
	ServerCert string // nginx TOFU 服务器证书
}

func NewControlPlanePaths(stateRoot string) ControlPlanePaths {
	root := filepath.Join(stateRoot, "control-plane")
	state := filepath.Join(root, "state")
	return ControlPlanePaths{
		Root:       root,
		State:      state,
		Config:     filepath.Join(root, "config"),
		Dnsmasq:    filepath.Join(root, "dnsmasq"),
		Bootstrap:  filepath.Join(root, "bootstrap"),
		AdminConf:  filepath.Join(state, "admin.conf"),
		ServerCert: filepath.Join(state, "certs", "server.crt"),
	}
}

// StoragerPaths 存储节点状态、引导凭据与组件 PKI 的宿主路径。
type StoragerPaths struct {
	Root          string // <state>/storager
	State         string // 节点身份（agent.id）
	Bootstrap     string // 一次性引导凭据（agent.token / nvmet-host.token）
	PKI           string
	AgentPKI      string // pki/agent-<id>
	NvmetPKI      string // pki/nvmet-<id>
	Logs          string
	Certs         string
	CPCA          string // certs/cp-ca.crt
	LioTarget     string // LIO 运行态目录
	LioSaveconfig string // LIO 保存配置（挂载到 /etc/rtslib-fb-target/saveconfig.json）
}

func NewStoragerPaths(stateRoot, agentID string) StoragerPaths {
	root := filepath.Join(stateRoot, "storager")
	pki := filepath.Join(root, "pki")
	certs := filepath.Join(root, "certs")
	paths := StoragerPaths{
		Root:          root,
		State:         filepath.Join(root, "state"),
		Bootstrap:     filepath.Join(root, "bootstrap"),
		PKI:           pki,
		Logs:          filepath.Join(root, "logs"),
		Certs:         certs,
		CPCA:          filepath.Join(certs, "cp-ca.crt"),
		LioTarget:     filepath.Join(root, "lio-target"),
		LioSaveconfig: filepath.Join(root, "lio-target", "saveconfig.json"),
	}
	if agentID != "" {
		paths.AgentPKI = filepath.Join(pki, "agent-"+agentID)
		paths.NvmetPKI = filepath.Join(pki, "nvmet-"+agentID)
	}
	return paths
}

// DeployQuery 一次命令的部署上下文：仓库根（代码/声明）、状态根与记录（可为空）。
type DeployQuery struct {
	RepoRoot string
	StateDir string
	Record   *DeploymentRecord
}

func (q DeployQuery) ControlPlane() ControlPlanePaths {
	return NewControlPlanePaths(q.StateDir)
}

func (q DeployQuery) Storager(agentID string) StoragerPaths {
	return NewStoragerPaths(q.StateDir, agentID)
}

func (q DeployQuery) Project() string {
	if q.Record != nil && q.Record.Project != "" {
		return q.Record.Project
	}
	return DefaultComposeProject
}

func (q DeployQuery) StorageProject() string {
	if q.Record != nil && q.Record.StorageProject != "" {
		return q.Record.StorageProject
	}
	return DefaultStorageProject
}

// ConfigFile 控制面声明路径：HEXCHORA_CONFIG_FILE 覆盖；系统状态根用 /etc/hexchora，
// 其他状态根用仓库内 control_plane/hexchora.yaml。
func (q DeployQuery) ConfigFile() string {
	if p := strings.TrimSpace(os.Getenv("HEXCHORA_CONFIG_FILE")); p != "" {
		if abs, err := filepath.Abs(p); err == nil {
			return abs
		}
		return p
	}
	if filepath.Clean(q.StateDir) == filepath.Clean(DefaultStateRoot) {
		return filepath.Join(SystemConfigDir, "hexchora.yaml")
	}
	return filepath.Join(q.RepoRoot, "control_plane", "hexchora.yaml")
}

// MasterKeyFile CA 主密钥路径：HEXCHORA_CA_MASTER_KEY_FILE 覆盖；系统部署用
// /etc/hexchora，其他状态根用 ~/.config/hexchora，均位于状态根之外。
func (q DeployQuery) MasterKeyFile() string {
	if p := strings.TrimSpace(os.Getenv("HEXCHORA_CA_MASTER_KEY_FILE")); p != "" {
		if abs, err := filepath.Abs(p); err == nil {
			return abs
		}
		return p
	}
	if filepath.Clean(q.StateDir) == filepath.Clean(DefaultStateRoot) {
		return filepath.Join(SystemConfigDir, "ca-master.key")
	}
	if home := fsx.UserHomeDir(); home != "" {
		return filepath.Join(home, ".config", "hexchora", "ca-master.key")
	}
	return ""
}

// ResolveDeployment 解析状态根、部署记录与仓库根：
//   - 状态根：--state-dir ＞ HEXCHORA_STATE_DIR ＞ /var/lib/hexchora（仅 root）；
//   - 记录：<state>/deployment.yaml（其 stateDir 必须与状态根一致）；
//   - 仓库根：--dir/显式路径 ＞ 部署记录 ＞ 从 cwd 上溯。
//
// 状态根先于记录解析（记录随状态根存放）；记录存在时其路径是部署身份：
// 状态根缺失不自动重建（由调用方报错），仓库根改名/移动由 init 显式更新记录。
func ResolveDeployment(explicitRepo, explicitState string) (DeployQuery, error) {
	state, err := ResolveStateRoot(explicitState)
	if err != nil {
		return DeployQuery{}, err
	}
	rec, err := ReadDeploymentRecord(state)
	if err != nil {
		return DeployQuery{}, err
	}
	repo, err := resolveRepoRoot(explicitRepo, rec)
	if err != nil {
		return DeployQuery{}, err
	}
	return DeployQuery{RepoRoot: repo, StateDir: state, Record: rec}, nil
}

// NormalizeComposeProject 复刻 docker compose 的项目名归一化：小写，
// 仅保留 [a-z0-9_-]，去掉开头非字母数字字符。用于识别旧部署的项目名
// （旧版未固定 name:，项目名默认取仓库目录 basename）。
func NormalizeComposeProject(name string) string {
	name = strings.ToLower(strings.TrimSpace(name))
	var b strings.Builder
	for _, r := range name {
		switch {
		case r >= 'a' && r <= 'z', r >= '0' && r <= '9', r == '_', r == '-':
			b.WriteRune(r)
		}
	}
	return strings.TrimLeft(b.String(), "_-")
}

// composeEnv 渲染 compose 插值变量：状态根是唯一权威，容器路径全部由它派生。
func (q DeployQuery) ComposeEnv() []string {
	httpsPort := strings.TrimSpace(os.Getenv("HEXCHORA_HTTPS_PORT"))
	if httpsPort == "" {
		httpsPort = "443"
	}
	return []string{
		"HEXCHORA_STATE_DIR=" + q.StateDir,
		"HEXCHORA_CONFIG_FILE=" + q.ConfigFile(),
		"HEXCHORA_CA_MASTER_KEY_FILE=" + q.MasterKeyFile(),
		"HEXCHORA_HTTPS_PORT=" + httpsPort,
	}
}

// nodeComposeEnv 渲染存储节点 compose 的插值变量：节点状态、身份、盘目录与 CP 信任锚。
func (q DeployQuery) NodeComposeEnv(agentID, diskDir, cpCA string) []string {
	paths := q.Storager(agentID)
	return []string{
		"HEXCHORA_NODE_STATE_DIR=" + paths.Root,
		"HEXCHORA_AGENT_ID=" + agentID,
		"HEXCHORA_DISK_DIR=" + diskDir,
		"HEXCHORA_CP_CA_FILE=" + cpCA,
	}
}

// ResolveRepoRoot 定位仓库根：--dir 显式；否则部署记录（部署身份优先于 cwd）；
// 再否则从 cwd 逐级上溯（含 control_plane/ 与 storager/）。--dir 也接受 control_plane/
// 或 storager/ 本身。状态根无法解析时退回 cwd 上溯（声明校验等只读路径不需要状态根）。
func ResolveRepoRoot(explicit string) (string, error) {
	if strings.TrimSpace(explicit) != "" {
		return resolveRepoRoot(explicit, nil)
	}
	var rec *DeploymentRecord
	if state, err := ResolveStateRoot(""); err == nil {
		record, err := ReadDeploymentRecord(state)
		if err != nil {
			return "", err
		}
		rec = record
	}
	return resolveRepoRoot("", rec)
}

func resolveRepoRoot(explicit string, rec *DeploymentRecord) (string, error) {
	start := strings.TrimSpace(explicit)
	if start == "" && rec != nil {
		if fsx.IsDir(filepath.Join(rec.RepoRoot, "control_plane")) && fsx.IsDir(filepath.Join(rec.RepoRoot, "storager")) {
			return rec.RepoRoot, nil
		}
		return "", fmt.Errorf("the deployment record points at %s, but that checkout no longer exists; pass --dir with its new location (or run hexchora init --dir <new-checkout>)", rec.RepoRoot)
	}
	if start == "" {
		cwd, err := os.Getwd()
		if err != nil {
			return "", fmt.Errorf("get current directory: %w", err)
		}
		start = cwd
	}
	abs, err := filepath.Abs(start)
	if err != nil {
		return "", fmt.Errorf("resolve --dir: %w", err)
	}
	if fi, err := os.Stat(abs); err != nil || !fi.IsDir() {
		return "", fmt.Errorf("--dir is not a directory: %s", abs)
	}
	base := filepath.Base(abs)
	if base == "control_plane" || base == "storager" {
		abs = filepath.Dir(abs)
	}
	for dir := abs; ; dir = filepath.Dir(dir) {
		if fsx.IsDir(filepath.Join(dir, "control_plane")) && fsx.IsDir(filepath.Join(dir, "storager")) {
			return dir, nil
		}
		if parent := filepath.Dir(dir); parent == dir {
			break
		}
	}
	return "", fmt.Errorf("repository root not found (control_plane/ and storager/ must both exist; run inside the repository or pass --dir)")
}
