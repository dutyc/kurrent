// host_check.go：宿主机只读基线检查（hexchora host check 与 join 的存储节点预检共用）。
//
// 监听面、Docker 守护进程与防火墙检查对两种角色都生效（端口白名单按角色区分）；
// control 另查控制面容器暴露面与凭据权限，storage 另查内核 nvmet 前置。
// 全部只读，不修改系统状态；无 root 时防火墙类检查标记为 SKIP（--strict 可将其视为失败）。
package hostcheck

import (
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"hexchora/cli/internal/deploy"
	"net"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"unicode"

	"gopkg.in/yaml.v3"
)

type CheckStatus string

const (
	checkOK   CheckStatus = "ok"
	checkWarn CheckStatus = "warn"
	checkFail CheckStatus = "fail"
	checkSkip CheckStatus = "skip"
)

type HostCheck struct {
	ID     string      `json:"id"`
	Title  string      `json:"title"`
	Status CheckStatus `json:"status"`
	Detail string      `json:"detail,omitempty"`
	Hint   string      `json:"hint,omitempty"`
}

type HostSummary struct {
	OK   int `json:"ok"`
	Warn int `json:"warn"`
	Fail int `json:"fail"`
	Skip int `json:"skip"`
}

type HostReport struct {
	Role    string      `json:"role"`
	Strict  bool        `json:"strict"`
	Summary HostSummary `json:"summary"`
	Checks  []HostCheck `json:"checks"`
}

type HostRole string

const (
	RoleControl HostRole = "control"
	RoleStorage HostRole = "storage"
	RoleAll     HostRole = "all"
)

// HostEnv 宿主检查的只读探针。字段为 nil 时回落到真实系统调用；
// 测试按需替换路径、命令输出或权限判定。
type HostEnv struct {
	ProcMounts        string
	ProcSysRoot       string
	SysModuleRoot     string
	ConfigFile        string
	NodeConfigFile    string
	ControlStateDir   string
	StateRoot         string
	MasterKeyFile     string
	Deployment        *deploy.DeploymentRecord
	DeploymentErr     string
	DeploymentChecked bool
	TlshdVersion      func() (string, error)
	uid               func() int
	readFile          func(string) ([]byte, error)
	statFile          func(string) (fs.FileInfo, error)
	glob              func(string) ([]string, error)
	lookPath          func(string) (string, error)
	output            func(string, ...string) (string, error)
}

var HostEnvPaths = HostEnv{ProcMounts: "/proc/mounts", SysModuleRoot: "/sys/module"}

func (e HostEnv) mountsPath() string {
	if e.ProcMounts != "" {
		return e.ProcMounts
	}
	return "/proc/mounts"
}

func (e HostEnv) procSysRoot() string {
	if e.ProcSysRoot != "" {
		return e.ProcSysRoot
	}
	return "/proc/sys"
}

func (e HostEnv) configFile(root string) string {
	if e.ConfigFile != "" {
		return e.ConfigFile
	}
	return filepath.Join(root, "control_plane", "hexchora.yaml")
}

func (e HostEnv) nodeConfigFile(root string) string {
	if e.NodeConfigFile != "" {
		return e.NodeConfigFile
	}
	return filepath.Join(root, "storager", "hexchora.yaml")
}

func (e HostEnv) moduleRoot() string {
	if e.SysModuleRoot != "" {
		return e.SysModuleRoot
	}
	return "/sys/module"
}

func (e HostEnv) stateDir(root string) string {
	if e.ControlStateDir != "" {
		return e.ControlStateDir
	}
	return filepath.Join(root, "control_plane", "state")
}

func (e HostEnv) dnsmasqConfigFile(root string) string {
	stateDir := e.stateDir(root)
	legacy := deploy.LegacyControlPlanePaths(root)
	if filepath.Clean(stateDir) == filepath.Clean(legacy.State) {
		return filepath.Join(legacy.Dnsmasq, "dnsmasq.conf")
	}
	return filepath.Join(filepath.Dir(stateDir), "dnsmasq", "dnsmasq.conf")
}

func (e HostEnv) out(name string, args ...string) (string, error) {
	if e.output != nil {
		return e.output(name, args...)
	}
	out, err := exec.Command(name, args...).Output()
	return string(out), err
}

func (e HostEnv) hasTool(name string) bool {
	if e.lookPath != nil {
		_, err := e.lookPath(name)
		return err == nil
	}
	_, err := exec.LookPath(name)
	return err == nil
}

func (e HostEnv) uidValue() int {
	if e.uid != nil {
		return e.uid()
	}
	return os.Geteuid()
}

func (e HostEnv) read(path string) ([]byte, error) {
	if e.readFile != nil {
		return e.readFile(path)
	}
	return os.ReadFile(path)
}

func (e HostEnv) stat(path string) (fs.FileInfo, error) {
	if e.statFile != nil {
		return e.statFile(path)
	}
	return os.Stat(path)
}

func (e HostEnv) globFiles(pattern string) []string {
	if e.glob != nil {
		out, _ := e.glob(pattern)
		return out
	}
	out, _ := filepath.Glob(pattern)
	return out
}

func (e HostEnv) tlshd() (string, error) {
	if e.TlshdVersion != nil {
		return e.TlshdVersion()
	}
	return detectTlshdVersion()
}

// ── 角色与检查矩阵 ──

func ParseHostRole(v string) (HostRole, error) {
	switch HostRole(v) {
	case RoleControl, RoleStorage, RoleAll:
		return HostRole(v), nil
	}
	return "", fmt.Errorf("invalid role %q (expected control|storage|all)", v)
}

// InferHostRole 按运行中的 compose 服务推断角色；显式 --role 时不调用。
func InferHostRole(env HostEnv) (HostRole, error) {
	if !env.hasTool("docker") {
		return "", fmt.Errorf("cannot infer the host role: docker is not available; pass --role control|storage|all")
	}
	out, err := env.out("docker", "ps", "--format", composePSFormat)
	if err != nil {
		return "", fmt.Errorf("cannot infer the host role: docker ps failed; pass --role control|storage|all")
	}
	control, storage := false, false
	for _, c := range parseComposePS(out) {
		switch c.service {
		case "hexchora-control-plane", "hexchora-dnsmasq", "hexchora-nginx":
			control = true
		case "storager-agent", "storager-iscsi", "nvmet-host":
			storage = true
		}
	}
	switch {
	case control && storage:
		return RoleAll, nil
	case control:
		return RoleControl, nil
	case storage:
		return RoleStorage, nil
	}
	return "", fmt.Errorf("no Hexchora containers are running; pass --role control|storage|all")
}

func RunHostChecks(env HostEnv, root string, role HostRole) HostReport {
	var controlDeclared *declaredNetworking
	if role == RoleControl || role == RoleAll {
		controlDeclared = readDeclaredNetworking(env, root)
	}
	var nodeDeclared *nodeDeclaredNetworking
	if role == RoleStorage || role == RoleAll {
		nodeDeclared = readNodeDeclaredNetworking(env, root)
	}
	declared := controlDeclared
	report := HostReport{Role: string(role)}
	report.Checks = append(report.Checks,
		listenerCheck(env, role),
		dockerDaemonCheck(env),
	)
	if role == RoleControl || role == RoleAll {
		report.Checks = append(report.Checks, controlContainerChecks(env)...)
	}
	report.Checks = append(report.Checks, firewallCheck(env, role, controlDeclared, nodeDeclared))
	if role == RoleControl || role == RoleAll {
		if declared != nil && declared.IPv6 {
			report.Checks = append(report.Checks, declaredAddressCheck(env, declared))
			report.Checks = append(report.Checks, ipv6ForwardingCheck(env, declared))
			report.Checks = append(report.Checks, dnsmasqIPv6Check(env, root))
		}
		report.Checks = append(report.Checks, deploymentChecks(env, root)...)
		report.Checks = append(report.Checks, tlsSnippetCheck(env))
		report.Checks = append(report.Checks, credentialChecks(env, root)...)
		report.Checks = append(report.Checks, masterKeyChecks(env, root)...)
	}
	if role == RoleStorage || role == RoleAll {
		report.Checks = append(report.Checks, StorageHostChecks(env, root)...)
	}
	for _, c := range report.Checks {
		switch c.Status {
		case checkOK:
			report.Summary.OK++
		case checkWarn:
			report.Summary.Warn++
		case checkFail:
			report.Summary.Fail++
		case checkSkip:
			report.Summary.Skip++
		}
	}
	return report
}

func (r HostReport) Blocks(strict bool) bool {
	return r.Summary.Fail > 0 || (strict && r.Summary.Skip > 0)
}

// ── storage 角色：内核 nvmet 数据面前置 ──

const TlshdMinVersion = "1.5.0"

func StorageHostChecks(env HostEnv, root string) []HostCheck {
	prepareHint := "sudo bash " + filepath.Join(root, "storager", "nvmeof", "host-prepare.sh")
	var checks []HostCheck
	for _, mod := range []string{"nvmet", "nvmet_tcp"} {
		name := strings.ReplaceAll(mod, "_", "-")
		c := HostCheck{ID: "storage.module." + name, Title: "kernel module " + name}
		if _, err := env.stat(filepath.Join(env.moduleRoot(), mod)); err != nil {
			c.Status = checkFail
			c.Detail = "kernel module not loaded: " + name
			c.Hint = prepareHint
		} else {
			c.Status = checkOK
			c.Detail = "loaded"
		}
		checks = append(checks, c)
	}

	c := HostCheck{ID: "storage.configfs", Title: "configfs mounted"}
	if configfsMounted(env) {
		c.Status = checkOK
		c.Detail = "configfs mounted at /sys/kernel/config"
	} else {
		c.Status = checkFail
		c.Detail = "configfs not mounted: /sys/kernel/config"
		c.Hint = prepareHint
	}
	checks = append(checks, c)

	c = HostCheck{ID: "storage.tlshd", Title: "tlshd >= " + TlshdMinVersion}
	ver, err := env.tlshd()
	switch {
	case err != nil:
		c.Status = checkFail
		c.Detail = "tlshd unavailable: " + err.Error()
		c.Hint = fmt.Sprintf("install/upgrade ktls-utils >= %s and run sudo systemctl enable --now tlshd (build steps: %s)",
			TlshdMinVersion, filepath.Join(root, "storager", "nvmeof", "nvmet-host", "README.md"))
	case !versionAtLeast(ver, TlshdMinVersion):
		c.Status = checkFail
		c.Detail = fmt.Sprintf("tlshd version too old: %s (requires >= %s; 1.5.0+ prefers the process keyring, older versions mask new keys after a PSK rotation)", ver, TlshdMinVersion)
		c.Hint = "install/upgrade ktls-utils and run sudo systemctl enable --now tlshd"
	default:
		c.Status = checkOK
		c.Detail = "version " + ver + " (service running)"
	}
	checks = append(checks, c)
	return checks
}

func configfsMounted(env HostEnv) bool {
	data, err := env.read(env.mountsPath())
	if err != nil {
		return false
	}
	for _, line := range strings.Split(string(data), "\n") {
		fields := strings.Fields(line)
		if len(fields) >= 3 && fields[1] == "/sys/kernel/config" && fields[2] == "configfs" {
			return true
		}
	}
	return false
}

// ── control 角色：宿主暴露面与凭据权限 ──

const composePSFormat = `{{.ID}}|{{.Label "com.docker.compose.service"}}|{{.Ports}}`

type composeContainer struct {
	id      string
	service string
	ports   string
}

func parseComposePS(out string) []composeContainer {
	var containers []composeContainer
	for _, line := range strings.Split(out, "\n") {
		if strings.TrimSpace(line) == "" {
			continue
		}
		parts := strings.SplitN(line, "|", 3)
		if len(parts) < 2 {
			continue
		}
		c := composeContainer{id: strings.TrimSpace(parts[0]), service: strings.TrimSpace(parts[1])}
		if len(parts) == 3 {
			c.ports = strings.TrimSpace(parts[2])
		}
		containers = append(containers, c)
	}
	return containers
}

func findComposeService(containers []composeContainer, service string) (composeContainer, bool) {
	for _, c := range containers {
		if c.service == service {
			return c, true
		}
	}
	return composeContainer{}, false
}

func controlContainerChecks(env HostEnv) []HostCheck {
	var checks []HostCheck
	containers, dockerOK := listComposeContainers(env)
	if !dockerOK {
		return []HostCheck{
			{ID: "control.control-plane", Title: "control plane exposure", Status: checkSkip,
				Detail: "docker is not available; container exposure was not checked"},
			{ID: "control.docker-socket", Title: "docker.sock mount", Status: checkSkip,
				Detail: "docker is not available; container mounts were not checked"},
			{ID: "control.nginx-pki", Title: "nginx PKI mounts", Status: checkSkip,
				Detail: "docker is not available; container mounts were not checked"},
		}
	}
	checks = append(checks, controlPlaneExposureCheck(env, containers))
	checks = append(checks, dockerSocketCheck(env, containers))
	checks = append(checks, nginxPKICheck(env, containers))
	return checks
}

func listenerCheck(env HostEnv, role HostRole) HostCheck {
	c := HostCheck{ID: "host.listeners", Title: "public TCP/UDP listeners"}
	if !env.hasTool("ss") {
		c.Status = checkWarn
		c.Detail = "cannot read the listener tables (ss is not installed)"
		return c
	}
	tcpOut, err := env.out("ss", "-H", "-lnt")
	if err != nil {
		c.Status = checkWarn
		c.Detail = "cannot read the TCP listener table (ss failed)"
		return c
	}
	udpOut, err := env.out("ss", "-H", "-lnu")
	if err != nil {
		c.Status = checkWarn
		c.Detail = "cannot read the UDP listener table (ss failed)"
		return c
	}
	allowedTCP, allowedUDP := allowedPorts(role)
	var unexpected []string
	for _, addr := range publicListeners(tcpOut) {
		port := listenerPort(addr)
		if !allowedTCP[port] {
			unexpected = append(unexpected, "tcp "+addr+portHint(port))
		}
	}
	for _, addr := range publicListeners(udpOut) {
		port := listenerPort(addr)
		if !allowedUDP[port] {
			unexpected = append(unexpected, "udp "+addr+portHint(port))
		}
	}
	if len(unexpected) == 0 {
		c.Status = checkOK
		c.Detail = "no unexpected public listeners"
	} else {
		c.Status = checkFail
		c.Detail = "unexpected public listener: " + strings.Join(unexpected, ", ")
		c.Hint = "stop the service or bind it to loopback"
	}
	return c
}

func listenerPort(addr string) string {
	return addr[strings.LastIndex(addr, ":")+1:]
}

func publicListeners(out string) []string {
	var listeners []string
	for _, line := range strings.Split(out, "\n") {
		fields := strings.Fields(line)
		if len(fields) < 4 {
			continue
		}
		local := fields[3]
		host := local[:strings.LastIndex(local, ":")]
		switch {
		case strings.HasPrefix(host, "127."), host == "[::1]", host == "::1":
			continue
		}
		listeners = append(listeners, local)
	}
	return listeners
}

func allowedPorts(role HostRole) (tcp, udp map[string]bool) {
	tcp = map[string]bool{"22": true}
	udp = map[string]bool{}
	if role == RoleControl || role == RoleAll {
		// 管理面与安全启动引导面端口可经 compose 环境变量改，默认 443/4443；
		// 53 为 DNS，80 为 WebUI 入口
		for _, p := range []string{"53", "80",
			envPort("HEXCHORA_HTTPS_PORT", "443"),
			envPort("HEXCHORA_BOOT_HTTPS_PORT", "4443")} {
			tcp[p] = true
		}
		// 53 为 DNS，67 为 DHCPv4，69 为 TFTP，547 为 DHCPv6 服务端口
		for _, p := range []string{"53", "67", "69", "547"} {
			udp[p] = true
		}
	}
	if role == RoleStorage || role == RoleAll {
		for _, p := range []string{"4840", "4421"} {
			tcp[p] = true
		}
	}
	return tcp, udp
}

// envPort 读取端口环境变量；空值或非数字时回退默认端口。
func envPort(name, fallback string) string {
	value := strings.TrimSpace(os.Getenv(name))
	if _, err := strconv.Atoi(value); err == nil {
		return value
	}
	return fallback
}

func portHint(port string) string {
	switch port {
	case "2375", "2376":
		return " (Docker TCP; equivalent to host root)"
	case "3306":
		return " (MySQL)"
	case "7897":
		return " (proxy)"
	case "53317":
		return " (LocalSend)"
	}
	return ""
}

func dockerDaemonCheck(env HostEnv) HostCheck {
	c := HostCheck{ID: "host.docker-daemon", Title: "docker daemon exposure"}
	if !env.hasTool("docker") {
		c.Status = checkWarn
		c.Detail = "docker is not installed; container checks were skipped"
		return c
	}
	info, err := env.out("docker", "info")
	if err != nil {
		c.Status = checkWarn
		c.Detail = "cannot query the docker daemon"
		return c
	}
	if strings.Contains(info, "tcp://") {
		c.Status = checkFail
		c.Detail = "the docker daemon is exposed over TCP (2375/2376); this is equivalent to host root"
		c.Hint = "remove the TCP listener from the docker daemon configuration"
		return c
	}
	c.Status = checkOK
	c.Detail = "the docker daemon does not listen on TCP"
	return c
}

func listComposeContainers(env HostEnv) ([]composeContainer, bool) {
	if !env.hasTool("docker") {
		return nil, false
	}
	out, err := env.out("docker", "ps", "--format", composePSFormat)
	if err != nil {
		return nil, false
	}
	return parseComposePS(out), true
}

func controlPlaneExposureCheck(env HostEnv, containers []composeContainer) HostCheck {
	c := HostCheck{ID: "control.control-plane", Title: "control plane exposure"}
	cp, ok := findComposeService(containers, "hexchora-control-plane")
	if !ok {
		c.Status = checkSkip
		c.Detail = "the control plane container is not running"
		return c
	}
	if publishedToHost(cp.ports) {
		c.Status = checkFail
		c.Detail = "the control plane publishes a host port (the management plane must go through the unix socket): " + cp.ports
		c.Hint = "remove the published port from docker-compose.yml"
		return c
	}
	c.Status = checkOK
	c.Detail = "no host port is published"
	return c
}

func publishedToHost(ports string) bool {
	return strings.Contains(ports, "0.0.0.0:") || strings.Contains(ports, "[::]:")
}

func dockerSocketCheck(env HostEnv, containers []composeContainer) HostCheck {
	c := HostCheck{ID: "control.docker-socket", Title: "docker.sock mount"}
	cp, ok := findComposeService(containers, "hexchora-control-plane")
	if !ok {
		c.Status = checkSkip
		c.Detail = "the control plane container is not running"
		return c
	}
	mounts, err := containerMounts(env, cp.id)
	if err != nil {
		c.Status = checkWarn
		c.Detail = "cannot inspect container mounts"
		return c
	}
	if strings.Contains(mounts, "/var/run/docker.sock") {
		c.Status = checkFail
		c.Detail = "the control plane mounts docker.sock"
		c.Hint = "remove the mount; dnsmasq and nginx manage themselves"
		return c
	}
	c.Status = checkOK
	c.Detail = "docker.sock is not mounted"
	return c
}

func nginxPKICheck(env HostEnv, containers []composeContainer) HostCheck {
	c := HostCheck{ID: "control.nginx-pki", Title: "nginx PKI mounts"}
	webui, ok := findComposeService(containers, "hexchora-nginx")
	if !ok {
		c.Status = checkSkip
		c.Detail = "the webui container is not running"
		return c
	}
	mounts, err := containerMounts(env, webui.id)
	if err != nil {
		c.Status = checkWarn
		c.Detail = "cannot inspect container mounts"
		return c
	}
	if exposesPKIPrivateKey(mounts) {
		c.Status = checkFail
		c.Detail = "the webui container mounts the PKI private-key directory"
		c.Hint = "mount only the nginx trust bundle"
		return c
	}
	c.Status = checkOK
	c.Detail = "no PKI private key is mounted"
	return c
}

// exposesPKIPrivateKey：nginx 只应挂载公开信任包（pki/nginx）；CA 目录与私钥文件
// 一旦进入容器即可被用于签发，视为失败。
func exposesPKIPrivateKey(mounts string) bool {
	for _, entry := range strings.Fields(mounts) {
		source, _, _ := strings.Cut(entry, ":")
		source = filepath.Clean(source)
		switch {
		case strings.HasSuffix(source, "/pki"), strings.Contains(source, "/pki/ca"), strings.Contains(source, "ca.key"):
			return true
		}
	}
	return false
}

func containerMounts(env HostEnv, id string) (string, error) {
	return env.out("docker", "inspect", id, "--format",
		`{{range .Mounts}}{{.Source}}:{{.Destination}} {{end}}`)
}

func firewallCheck(env HostEnv, role HostRole, control *declaredNetworking,
	node *nodeDeclaredNetworking) HostCheck {
	c := HostCheck{ID: "host.firewall", Title: "host firewall filtering"}
	if env.uidValue() != 0 {
		c.Status = checkSkip
		c.Detail = "requires root; re-run with sudo to check firewall state"
		return c
	}
	// 未读到声明时保持原有 IPv4 行为；读到声明后按角色与地址族检查。
	needV4, needV6 := firewallFamilies(role, control, node)
	ufwAvailable := env.hasTool("ufw")
	ufwActive := false
	if ufwAvailable {
		if out, err := env.out("ufw", "status"); err == nil && strings.Contains(out, "Status: active") {
			ufwActive = true
		}
	}
	ufwIPv6 := ufwActive && ufwIPv6Enabled(env)
	v4Rules := false
	iptablesAvailable := env.hasTool("iptables")
	if iptablesAvailable {
		if out, err := env.out("iptables", "-S"); err == nil {
			v4Rules = hasIptablesRule(out)
		}
	}
	v6Rules := false
	ip6tablesAvailable := env.hasTool("ip6tables")
	if ip6tablesAvailable {
		if out, err := env.out("ip6tables", "-S"); err == nil {
			v6Rules = hasIptablesRule(out)
		}
	}
	nftAvailable := env.hasTool("nft")
	nftV4Rules, nftV6Rules := false, false
	if nftAvailable {
		if out, err := env.out("nft", "list", "ruleset"); err == nil {
			nftV4Rules = hasNftRules(out, false)
			nftV6Rules = hasNftRules(out, true)
		}
	}
	if !ufwAvailable && !iptablesAvailable && !ip6tablesAvailable && !nftAvailable {
		c.Status = checkWarn
		c.Detail = "no firewall tooling is readable (ufw, nft, iptables, ip6tables)"
		return c
	}
	var problems, okParts []string
	if needV4 {
		switch {
		case v4Rules || nftV4Rules:
			okParts = append(okParts, "IPv4: filtering rules present")
		case ufwAvailable && ufwActive:
			okParts = append(okParts, "IPv4: ufw active")
		case !ufwAvailable && !iptablesAvailable && !nftAvailable:
			problems = append(problems, "no IPv4 firewall tooling is readable (ufw, iptables, nft)")
		default:
			problems = append(problems, "no IPv4 firewall rules detected (nft, iptables, ufw)")
		}
	}
	if needV6 {
		switch {
		case v6Rules || nftV6Rules:
			okParts = append(okParts, "IPv6: filtering rules present")
		case ufwIPv6:
			okParts = append(okParts, "IPv6: ufw active")
		case ufwAvailable && ufwActive:
			problems = append(problems, "ufw has IPv6 disabled (set IPV6=yes in /etc/default/ufw)")
		case !ip6tablesAvailable && !nftAvailable && !ufwAvailable:
			problems = append(problems, "no IPv6 firewall tooling is readable (ip6tables, nft, ufw)")
		default:
			problems = append(problems, "no IPv6 firewall rules detected (ip6tables, nft, ufw)")
		}
	}
	if len(problems) > 0 {
		c.Status = checkWarn
		c.Detail = strings.Join(problems, "; ")
		c.Hint = "allow the declared management/boot services and filter other traffic (nft, ip6tables, ufw)"
		return c
	}
	c.Status = checkOK
	c.Detail = strings.Join(okParts, "; ")
	return c
}

// ufwIPv6Enabled 判断 ufw 是否启用 IPv6 规则（/etc/default/ufw 的 IPV6=yes）。
// ufw status 不显示该开关；读不到配置时不能把 ufw active 当作 IPv6 过滤证据。
func ufwIPv6Enabled(env HostEnv) bool {
	data, err := env.read("/etc/default/ufw")
	if err != nil {
		return false
	}
	for _, line := range strings.Split(string(data), "\n") {
		line = strings.TrimSpace(strings.SplitN(line, "#", 2)[0])
		if line == "" {
			continue
		}
		key, value, ok := strings.Cut(line, "=")
		if !ok || strings.TrimSpace(key) != "IPV6" {
			continue
		}
		value = strings.Trim(strings.TrimSpace(value), `"'`)
		return strings.EqualFold(value, "yes")
	}
	return false
}

// hasIptablesRule 只把默认拒绝策略或明确的 DROP/REJECT 规则视为过滤证据；
// 默认 ACCEPT 下的 ACCEPT 规则不构成入站过滤。
func hasIptablesRule(out string) bool {
	for _, line := range strings.Split(out, "\n") {
		fields := strings.Fields(strings.TrimSpace(line))
		if len(fields) < 3 {
			continue
		}
		if fields[0] == "-P" && fields[1] == "INPUT" &&
			(fields[2] == "DROP" || fields[2] == "REJECT") {
			return true
		}
		if fields[0] != "-A" || fields[1] != "INPUT" {
			continue
		}
		for i := 2; i+1 < len(fields); i++ {
			if (fields[i] == "-j" || fields[i] == "--jump") &&
				(fields[i+1] == "DROP" || fields[i+1] == "REJECT") {
				return true
			}
		}
	}
	return false
}

func nftFamilyMatches(family string, ipv6 bool) bool {
	if family == "inet" {
		return true
	}
	if ipv6 {
		return family == "ip6"
	}
	return family == "ip"
}

// nftRuleMatchesFamily 在 inet 表中按规则内的 ip/ip6（或 nfproto ipv4/ipv6）
// 选择器判断规则是否作用于目标地址族；无选择器时规则作用于双栈。
func nftRuleMatchesFamily(trimmed, tableFamily string, ipv6 bool) bool {
	if tableFamily != "inet" {
		return nftFamilyMatches(tableFamily, ipv6)
	}
	fields := strings.FieldsFunc(trimmed, func(r rune) bool {
		return unicode.IsSpace(r) || r == ';' || r == ',' || r == '{' || r == '}'
	})
	hasV4, hasV6 := false, false
	for i, field := range fields {
		switch field {
		case "ip":
			hasV4 = true
		case "ip6":
			hasV6 = true
		case "nfproto":
			if i+1 < len(fields) {
				switch fields[i+1] {
				case "ipv4":
					hasV4 = true
				case "ipv6":
					hasV6 = true
				}
			}
		}
	}
	if hasV4 && !hasV6 {
		return !ipv6
	}
	if hasV6 && !hasV4 {
		return ipv6
	}
	return true
}

// hasNftRules 判断 nft ruleset 是否包含指定地址族的 input 链过滤证据：
// 默认 drop 策略或明确的 drop/reject 规则；允许多个地址族的 inet 表按规则选择器区分。
func hasNftRules(out string, ipv6 bool) bool {
	tableFamily := ""
	chainName := ""
	chainIsInput := false
	depth := 0
	tableDepth := 0
	chainDepth := 0
	for _, line := range strings.Split(out, "\n") {
		trimmed := strings.TrimSpace(line)
		if trimmed == "" || strings.HasPrefix(trimmed, "#") {
			continue
		}
		fields := strings.Fields(trimmed)
		if len(fields) >= 2 && fields[0] == "table" && strings.Contains(trimmed, "{") {
			tableFamily = fields[1]
			chainName = ""
			chainIsInput = false
			tableDepth = depth + 1
		}
		if len(fields) >= 2 && fields[0] == "chain" && strings.Contains(trimmed, "{") {
			chainName = fields[1]
			chainIsInput = strings.EqualFold(chainName, "input") ||
				strings.Contains(trimmed, "hook input")
			chainDepth = depth + 1
		}
		if chainName != "" && strings.Contains(trimmed, "hook input") {
			chainIsInput = true
		}
		tableMatches := nftFamilyMatches(tableFamily, ipv6)
		inInputChain := chainName != "" && chainIsInput && tableMatches
		if inInputChain && strings.Contains(trimmed, "policy drop") {
			return true
		}
		if inInputChain && nftRuleMatchesFamily(trimmed, tableFamily, ipv6) &&
			!strings.HasPrefix(trimmed, "chain ") &&
			!strings.HasPrefix(trimmed, "type ") &&
			!strings.Contains(trimmed, "policy ") {
			for _, field := range fields {
				switch strings.Trim(field, ";{},()") {
				case "drop", "reject":
					return true
				}
			}
		}
		depth += strings.Count(trimmed, "{") - strings.Count(trimmed, "}")
		if depth < chainDepth {
			chainName = ""
			chainIsInput = false
			chainDepth = 0
		}
		if depth < tableDepth {
			tableFamily = ""
			tableDepth = 0
		}
	}
	return false
}

// declaredNetworking 是从控制面声明中投影出的地址族与接口事实（host check 只读使用）。
type declaredNetworking struct {
	IPv4         bool
	IPv6         bool
	Interface    string
	BootServerIP string
}

func readDeclaredNetworking(env HostEnv, root string) *declaredNetworking {
	data, err := env.read(env.configFile(root))
	if err != nil {
		return nil
	}
	var doc yaml.Node
	if err := yaml.Unmarshal(data, &doc); err != nil {
		return nil
	}
	netNode := yamlPath(&doc, "spec", "networking")
	if netNode == nil || netNode.Kind != yaml.MappingNode {
		return nil
	}
	d := &declaredNetworking{Interface: yamlScalar(yamlMapValue(netNode, "interface"))}
	if block := yamlMapValue(netNode, "ipv4"); block != nil && block.Kind == yaml.MappingNode {
		d.IPv4 = true
	}
	if block := yamlMapValue(netNode, "ipv6"); block != nil && block.Kind == yaml.MappingNode {
		d.IPv6 = true
		d.BootServerIP = yamlScalar(yamlMapValue(block, "bootServerIp"))
	}
	return d
}

// nodeDeclaredNetworking 是从节点声明推导出的监听地址族事实（storage 角色 host check 使用）。
type nodeDeclaredNetworking struct {
	usesIPv6 bool
}

func readNodeDeclaredNetworking(env HostEnv, root string) *nodeDeclaredNetworking {
	data, err := env.read(env.nodeConfigFile(root))
	if err != nil {
		return nil
	}
	var doc yaml.Node
	if err := yaml.Unmarshal(data, &doc); err != nil {
		return nil
	}
	agent := yamlPath(&doc, "spec", "agent")
	controlPlane := yamlPath(&doc, "spec", "controlPlane")
	if agent == nil && controlPlane == nil {
		return nil
	}
	d := &nodeDeclaredNetworking{}
	if agent != nil && agent.Kind == yaml.MappingNode {
		if ipLiteralVersion(yamlScalar(yamlMapValue(agent, "storagerIp"))) == 6 {
			d.usesIPv6 = true
		}
		if urlHostVersion(yamlScalar(yamlMapValue(agent, "advertiseUrl"))) == 6 {
			d.usesIPv6 = true
		}
	}
	if controlPlane != nil && controlPlane.Kind == yaml.MappingNode &&
		urlHostVersion(yamlScalar(yamlMapValue(controlPlane, "url"))) == 6 {
		d.usesIPv6 = true
	}
	return d
}

func ipLiteralVersion(raw string) int {
	ip := net.ParseIP(strings.TrimSpace(raw))
	if ip == nil {
		return 0
	}
	if ip.To4() != nil {
		return 4
	}
	return 6
}

func urlHostVersion(raw string) int {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 0
	}
	parsed, err := url.Parse(raw)
	if err != nil {
		return 0
	}
	return ipLiteralVersion(parsed.Hostname())
}

// firewallFamilies 合并角色可见的声明：control 按控制面 networking 地址族；
// storage 按节点声明可达地址推导，节点声明含 IPv6 时 Agent 绑定双栈通配地址，需要两族过滤。
// 无法读取任何声明时保持原有 IPv4 默认。
func firewallFamilies(role HostRole, control *declaredNetworking,
	node *nodeDeclaredNetworking) (bool, bool) {
	needV4, needV6 := false, false
	controlKnown := false
	if (role == RoleControl || role == RoleAll) && control != nil &&
		(control.IPv4 || control.IPv6) {
		needV4, needV6 = control.IPv4, control.IPv6
		controlKnown = true
	}
	nodeKnown := false
	if role == RoleStorage || role == RoleAll {
		// 节点声明缺失时沿用 IPv4 默认（Agent 默认绑定 0.0.0.0），
		// 不能因控制面 IPv6-only 声明而漏掉 IPv4 检查。
		needV4 = true
		if node != nil {
			nodeKnown = true
			if node.usesIPv6 {
				needV6 = true
			}
		}
	}
	if !controlKnown && !nodeKnown {
		needV4 = true
	}
	return needV4, needV6
}

func yamlRootMapping(root *yaml.Node) *yaml.Node {
	if root.Kind == yaml.DocumentNode && len(root.Content) > 0 && root.Content[0].Kind == yaml.MappingNode {
		return root.Content[0]
	}
	if root.Kind == yaml.MappingNode {
		return root
	}
	return nil
}

func yamlMapValue(m *yaml.Node, key string) *yaml.Node {
	if m == nil || m.Kind != yaml.MappingNode {
		return nil
	}
	for i := 0; i+1 < len(m.Content); i += 2 {
		if m.Content[i].Value == key {
			return m.Content[i+1]
		}
	}
	return nil
}

func yamlPath(root *yaml.Node, keys ...string) *yaml.Node {
	cur := yamlRootMapping(root)
	for _, key := range keys {
		cur = yamlMapValue(cur, key)
		if cur == nil {
			return nil
		}
	}
	return cur
}

func yamlScalar(node *yaml.Node) string {
	if node == nil || node.Kind != yaml.ScalarNode {
		return ""
	}
	return strings.TrimSpace(node.Value)
}

func declaredAddressCheck(env HostEnv, d *declaredNetworking) HostCheck {
	c := HostCheck{ID: "host.declared-addresses", Title: "declared management addresses"}
	if d.BootServerIP == "" {
		c.Status = checkSkip
		c.Detail = "no IPv6 bootServerIp is declared"
		return c
	}
	want := net.ParseIP(d.BootServerIP)
	if want == nil {
		c.Status = checkFail
		c.Detail = "declared IPv6 bootServerIp is not a valid address: " + d.BootServerIP
		c.Hint = "fix spec.networking.ipv6.bootServerIp and re-run hexchora init"
		return c
	}
	if !env.hasTool("ip") {
		c.Status = checkWarn
		c.Detail = "cannot inspect interface addresses (ip is not installed)"
		return c
	}
	args := []string{"-o", "addr", "show"}
	if d.Interface != "" {
		args = append(args, "dev", d.Interface)
	}
	out, err := env.out("ip", args...)
	if err != nil {
		c.Status = checkWarn
		c.Detail = "cannot inspect interface addresses (ip failed)"
		return c
	}
	iface := d.Interface
	if iface == "" {
		iface = "any interface"
	}
	if !interfaceHasIP(out, want) {
		c.Status = checkFail
		c.Detail = fmt.Sprintf("declared IPv6 bootServerIp %s is not assigned to %s", d.BootServerIP, iface)
		c.Hint = "assign the address to the interface or update spec.networking.ipv6.bootServerIp"
		return c
	}
	c.Status = checkOK
	c.Detail = fmt.Sprintf("%s is assigned on %s", d.BootServerIP, iface)
	return c
}

// interfaceHasIP 在 `ip -o addr show` 输出里查找指定地址（含 IPv6 地址，忽略 prefix 与 zone）。
func interfaceHasIP(out string, want net.IP) bool {
	for _, line := range strings.Split(out, "\n") {
		fields := strings.Fields(line)
		for i := 0; i+1 < len(fields); i++ {
			if fields[i] != "inet" && fields[i] != "inet6" {
				continue
			}
			addr := fields[i+1]
			if cut := strings.IndexByte(addr, '/'); cut >= 0 {
				addr = addr[:cut]
			}
			if cut := strings.IndexByte(addr, '%'); cut >= 0 {
				addr = addr[:cut]
			}
			if ip := net.ParseIP(addr); ip != nil && ip.Equal(want) {
				return true
			}
		}
	}
	return false
}

// ipv6ForwardingCheck 仅在声明了 IPv6 时运行：全局或声明接口任一开启 IPv6 forwarding 即可；
// 关闭只告警（同网段二层部署可能不需要转发），不无条件要求全局开关。
func ipv6ForwardingCheck(env HostEnv, d *declaredNetworking) HostCheck {
	c := HostCheck{ID: "host.ipv6-forwarding", Title: "IPv6 forwarding"}
	readSetting := func(path string) string {
		data, err := env.read(path)
		if err != nil {
			return ""
		}
		return strings.TrimSpace(string(data))
	}
	all := readSetting(filepath.Join(env.procSysRoot(), "net", "ipv6", "conf", "all", "forwarding"))
	ifaceVal := ""
	if d.Interface != "" {
		ifaceVal = readSetting(filepath.Join(env.procSysRoot(), "net", "ipv6", "conf", d.Interface, "forwarding"))
	}
	switch {
	case all == "1":
		c.Status = checkOK
		c.Detail = "net.ipv6.conf.all.forwarding=1"
	case ifaceVal == "1":
		c.Status = checkOK
		c.Detail = fmt.Sprintf("net.ipv6.conf.%s.forwarding=1", d.Interface)
	case all == "" && ifaceVal == "":
		c.Status = checkWarn
		c.Detail = "cannot read the IPv6 forwarding sysctl"
		c.Hint = "check /proc/sys/net/ipv6/conf/*/forwarding"
	default:
		c.Status = checkWarn
		c.Detail = fmt.Sprintf("IPv6 forwarding is disabled (all=%q, %s=%q)", valueOrUnset(all), d.Interface, valueOrUnset(ifaceVal))
		c.Hint = "enable it only when the control plane routes between networks: sysctl -w net.ipv6.conf.all.forwarding=1"
	}
	return c
}

func valueOrUnset(v string) string {
	if v == "" {
		return "unset"
	}
	return v
}

// dnsmasqIPv6Check 校验渲染后的 dnsmasq.conf 包含 IPv6 引导所需服务（RA、DHCPv6 地址池/
// DNS/option 59、TFTP）；未渲染时 SKIP，不把尚未初始化的状态误判为失败。
func dnsmasqIPv6Check(env HostEnv, root string) HostCheck {
	c := HostCheck{ID: "control.dnsmasq-ipv6", Title: "DHCPv6/RA/TFTPv6 configuration"}
	confPath := env.dnsmasqConfigFile(root)
	data, err := env.read(confPath)
	if err != nil {
		c.Status = checkSkip
		c.Detail = "dnsmasq.conf is not rendered yet: " + confPath
		return c
	}
	lines := dnsmasqEffectiveLines(string(data))
	var missing []string
	if !dnsmasqHasLine(lines, "enable-ra") {
		missing = append(missing, "enable-ra")
	}
	if !hasIPv6DHCPRange(lines) {
		missing = append(missing, "IPv6 dhcp-range")
	}
	if !dnsmasqHasDHCPOption(lines, "option6:dns-server") {
		missing = append(missing, "option6:dns-server")
	}
	if !dnsmasqHasDHCPOption(lines, "option6:bootfile-url") {
		missing = append(missing, "option6:bootfile-url")
	}
	if !dnsmasqHasLine(lines, "enable-tftp") || !dnsmasqHasPrefix(lines, "tftp-root=") {
		missing = append(missing, "TFTP")
	}
	if len(missing) > 0 {
		c.Status = checkFail
		c.Detail = "rendered dnsmasq.conf is missing IPv6 services: " + strings.Join(missing, ", ")
		c.Hint = "run hexchora init to render dnsmasq.conf from spec.networking"
		return c
	}
	c.Status = checkOK
	c.Detail = "enable-ra, DHCPv6 pool/DNS/boot option and TFTP are configured"
	return c
}

// dnsmasqEffectiveLines 去掉注释与空行，按有效配置行检查，避免注释文本造成误判。
func dnsmasqEffectiveLines(conf string) []string {
	var lines []string
	for _, raw := range strings.Split(conf, "\n") {
		if cut := strings.IndexByte(raw, '#'); cut >= 0 {
			raw = raw[:cut]
		}
		line := strings.TrimSpace(raw)
		if line != "" {
			lines = append(lines, line)
		}
	}
	return lines
}

func dnsmasqHasLine(lines []string, want string) bool {
	for _, line := range lines {
		if line == want {
			return true
		}
	}
	return false
}

func dnsmasqHasPrefix(lines []string, prefix string) bool {
	for _, line := range lines {
		if strings.HasPrefix(line, prefix) {
			return true
		}
	}
	return false
}

func dnsmasqHasDHCPOption(lines []string, option string) bool {
	for _, line := range lines {
		if strings.HasPrefix(line, "dhcp-option=") &&
			strings.Contains(line, option+",") {
			return true
		}
	}
	return false
}

func hasIPv6DHCPRange(lines []string) bool {
	for _, line := range lines {
		if !strings.HasPrefix(line, "dhcp-range=") {
			continue
		}
		value := strings.TrimPrefix(line, "dhcp-range=")
		if strings.Contains(value, "static") {
			continue // IPv4-only 占位行
		}
		if first := strings.SplitN(value, ",", 2)[0]; strings.Contains(first, ":") {
			return true
		}
	}
	return false
}

// tlsSnippetCheck 校验 spec.crypto 渲染的 nginx TLS 片段存在且不可被组/其他用户改写；
// 内容与声明的一致性由控制面 GET /config 判断（这里不重复解析声明）。
func tlsSnippetCheck(env HostEnv) HostCheck {
	c := HostCheck{ID: "control.tls-profile", Title: "rendered TLS profile"}
	if !env.DeploymentChecked || env.Deployment == nil {
		c.Status = checkSkip
		c.Detail = "deployment record is not available"
		return c
	}
	dir := filepath.Join(env.Deployment.StateDir, "control-plane", "state", "pki", "nginx")
	for _, name := range []string{
		"tls-management.conf", "tls-boot.conf",
		"http-redirect.conf",
		"listen-http.conf", "listen-https.conf", "listen-boot.conf",
	} {
		path := filepath.Join(dir, name)
		fi, err := env.stat(path)
		if err != nil {
			c.Status = checkFail
			c.Detail = "missing " + path
			c.Hint = "run hexchora init to render spec.crypto"
			return c
		}
		if !fi.Mode().IsRegular() || fi.Mode().Perm()&0o022 != 0 {
			c.Status = checkFail
			c.Detail = fmt.Sprintf("%s is not a regular file with safe permissions (mode=%04o)", path, uint32(fi.Mode().Perm()))
			c.Hint = "run hexchora init to rewrite the rendered TLS snippets"
			return c
		}
	}
	c.Status = checkOK
	c.Detail = dir + " (rendered from spec.crypto)"
	return c
}

// deploymentChecks 校验状态根与部署记录：状态必须落在仓库之外、目录 0700 且属于
// 当前用户；记录存在且可解析。未配置状态根时显式 SKIP（--strict 视为失败）。
func deploymentChecks(env HostEnv, root string) []HostCheck {
	if !env.DeploymentChecked {
		const detail = "not checked: no state root configured (pass --state-dir or set HEXCHORA_STATE_DIR)"
		return []HostCheck{
			{ID: "control.state-root", Title: "state root outside the repository", Status: checkSkip, Detail: detail},
			{ID: "control.Deployment-record", Title: "deployment record", Status: checkSkip, Detail: detail},
		}
	}
	stateRoot := env.StateRoot
	if stateRoot == "" {
		stateRoot = filepath.Dir(filepath.Dir(env.stateDir(root)))
	}
	c := HostCheck{ID: "control.state-root", Title: "state root outside the repository"}
	insideRepo := false
	if rel, err := filepath.Rel(root, stateRoot); err == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(os.PathSeparator)) {
		insideRepo = true
	}
	fi, statErr := env.stat(stateRoot)
	switch {
	case insideRepo:
		c.Status = checkFail
		c.Detail = stateRoot + " is inside the checkout"
		c.Hint = "pass --state-dir with a path outside the repository (default ~/.local/state/hexchora)"
	case statErr != nil:
		c.Status = checkSkip
		c.Detail = "not initialized: " + stateRoot
	default:
		mode := fi.Mode().Perm()
		c.Status = checkOK
		c.Detail = fmt.Sprintf("%s (mode=%04o)", stateRoot, uint32(mode))
		if mode != 0o700 {
			c.Status = checkWarn
			c.Hint = "chmod 700 " + stateRoot
		}
		if st, ok := fi.Sys().(*syscall.Stat_t); ok && int(st.Uid) != env.uidValue() {
			c.Status = checkFail
			c.Detail = fmt.Sprintf("%s is owned by uid %d (hexchora runs as uid %d)", stateRoot, st.Uid, env.uidValue())
			c.Hint = fmt.Sprintf("sudo chown -R \"$(id -u):$(id -g)\" %s", stateRoot)
		}
	}

	r := HostCheck{ID: "control.Deployment-record", Title: "deployment record"}
	switch {
	case env.DeploymentErr != "":
		r.Status = checkFail
		r.Detail = env.DeploymentErr
		r.Hint = "remove ~/.hexchora/deployment.yaml and re-run hexchora init"
	case env.Deployment == nil:
		r.Status = checkWarn
		r.Detail = "no deployment record (<state>/deployment.yaml)"
		r.Hint = "run hexchora init (or --adopt-state for a legacy deployment)"
	default:
		r.Status = checkOK
		r.Detail = fmt.Sprintf("repo=%s state=%s status=%s", env.Deployment.RepoRoot, env.Deployment.StateDir, env.Deployment.Status)
		if env.Deployment.StateDir != stateRoot {
			r.Status = checkWarn
			r.Detail += fmt.Sprintf(" (record state root differs from %s)", stateRoot)
		}
	}
	return []HostCheck{c, r}
}

func credentialChecks(env HostEnv, root string) []HostCheck {
	stateDir := env.stateDir(root)
	if fi, err := env.stat(stateDir); err != nil || !fi.IsDir() {
		return []HostCheck{{ID: "control.credentials", Title: "control-plane credentials",
			Status: checkSkip, Detail: "control-plane state directory not found: " + stateDir}}
	}
	var checks []HostCheck
	paths := []string{
		filepath.Join(stateDir, "pki", "ca"),
		filepath.Join(stateDir, "hexchora.db"),
		filepath.Join(stateDir, "audit.db"),
		filepath.Join(stateDir, "admin.conf"),
	}
	for _, path := range paths {
		fi, err := env.stat(path)
		if err != nil {
			continue
		}
		mode := fi.Mode().Perm()
		c := HostCheck{ID: "control.credentials." + filepath.Base(path),
			Title: "credential file " + filepath.Base(path)}
		if secureMode(mode) {
			c.Status = checkOK
		} else {
			c.Status = checkWarn
			c.Hint = "restrict it to 600/700"
		}
		c.Detail = fmt.Sprintf("mode=%04o", uint32(mode))
		checks = append(checks, c)
	}
	keys := env.globFiles(filepath.Join(stateDir, "pki", "ca", "*", "ca.key"))
	sort.Strings(keys)
	for _, key := range keys {
		fi, err := env.stat(key)
		if err != nil {
			continue
		}
		mode := fi.Mode().Perm()
		c := HostCheck{ID: "control.credentials.ca-key." + filepath.Base(filepath.Dir(key)),
			Title: "CA private key " + filepath.Base(filepath.Dir(key))}
		if mode == 0o600 {
			c.Status = checkOK
			c.Detail = "mode=0600"
		} else {
			c.Status = checkFail
			c.Detail = fmt.Sprintf("mode=%04o (private keys must be 0600)", uint32(mode))
			c.Hint = "chmod 600 " + key
		}
		checks = append(checks, c)
	}
	if len(checks) == 0 {
		checks = append(checks, HostCheck{ID: "control.credentials", Title: "control-plane credentials",
			Status: checkSkip, Detail: "no credential files found in " + stateDir})
	}
	return checks
}

func masterKeyChecks(env HostEnv, root string) []HostCheck {
	stateDir := env.stateDir(root)
	if fi, err := env.stat(stateDir); err != nil || !fi.IsDir() {
		return nil
	}
	keyPath := env.MasterKeyFile
	stateRoot := env.StateRoot
	if stateRoot == "" && env.Deployment != nil {
		stateRoot = env.Deployment.StateDir
	}
	if stateRoot == "" {
		stateRoot = filepath.Dir(filepath.Dir(stateDir))
	}
	if keyPath == "" {
		keyPath = deploy.DeployQuery{StateDir: stateRoot}.MasterKeyFile()
	}
	c := HostCheck{ID: "control.ca-master-key", Title: "CA master key"}
	fi, err := env.stat(keyPath)
	switch {
	case keyPath == "":
		c.Status = checkFail
		c.Detail = "cannot determine the CA master key path"
		c.Hint = "set HEXCHORA_CA_MASTER_KEY_FILE or run hexchora init"
	case err != nil:
		c.Status = checkFail
		c.Detail = "missing or unreadable: " + keyPath
		c.Hint = "run hexchora init to generate the CA master key (keep an offline backup)"
	default:
		mode := fi.Mode().Perm()
		data, readErr := env.read(keyPath)
		switch {
		case mode != 0o400 && mode != 0o600:
			c.Status = checkFail
			c.Detail = fmt.Sprintf("mode=%04o (must be 0400 or 0600)", uint32(mode))
			c.Hint = "chmod 400 " + keyPath
		case readErr != nil:
			c.Status = checkFail
			c.Detail = "unreadable: " + readErr.Error()
			c.Hint = "ensure the control-plane host user can read " + keyPath
		case len(data) != deploy.MasterKeyBytes:
			c.Status = checkFail
			c.Detail = fmt.Sprintf("length=%d (must be %d bytes)", len(data), deploy.MasterKeyBytes)
			c.Hint = "restore the backed-up CA master key; do not regenerate it for an existing state root"
		default:
			c.Status = checkOK
			c.Detail = fmt.Sprintf("%s (mode=%04o)", keyPath, uint32(mode))
		}
	}
	placement := HostCheck{ID: "control.ca-master-key-placement", Title: "CA master key outside the state root"}
	if keyPath == "" {
		placement.Status = checkFail
		placement.Detail = "cannot determine the CA master key path"
	} else if rel, err := filepath.Rel(stateRoot, keyPath); err == nil && rel != ".." &&
		!strings.HasPrefix(rel, ".."+string(os.PathSeparator)) {
		placement.Status = checkFail
		placement.Detail = fmt.Sprintf("%s is inside the state root %s", keyPath, stateRoot)
		placement.Hint = "move the master key outside the state root and set HEXCHORA_CA_MASTER_KEY_FILE"
	} else {
		placement.Status = checkOK
		placement.Detail = keyPath + " is outside " + stateRoot
	}
	return []HostCheck{c, placement}
}

func secureMode(mode fs.FileMode) bool {
	switch mode {
	case 0o600, 0o700, 0o750, 0o755, 0o640, 0o644:
		return true
	}
	return false
}

// ── 输出 ──

func PrintHostReport(w io.Writer, report HostReport, asJSON bool) error {
	if asJSON {
		enc := json.NewEncoder(w)
		enc.SetIndent("", "  ")
		return enc.Encode(report)
	}
	fmt.Fprintf(w, "role: %s (strict: %t)\n", report.Role, report.Strict)
	for _, c := range report.Checks {
		fmt.Fprintf(w, "%-4s %s", statusLabel(c.Status), c.Title)
		if c.Detail != "" {
			fmt.Fprintf(w, ": %s", c.Detail)
		}
		fmt.Fprintln(w)
		if c.Hint != "" {
			fmt.Fprintf(w, "     hint: %s\n", c.Hint)
		}
	}
	fmt.Fprintf(w, "\nsummary: %d ok, %d warn, %d fail, %d skip\n",
		report.Summary.OK, report.Summary.Warn, report.Summary.Fail, report.Summary.Skip)
	return nil
}

func statusLabel(s CheckStatus) string {
	if s == checkFail {
		return "FAIL"
	}
	return string(s)
}

func detectTlshdVersion() (string, error) {
	bin := tlshdBinaryPath()
	if bin == "" {
		return "", fmt.Errorf("not installed (ktls-utils >= %s required)", TlshdMinVersion)
	}
	out, err := exec.Command(bin, "-v").CombinedOutput()
	if err != nil {
		return "", fmt.Errorf("%s -v failed: %v", bin, err)
	}
	ver, err := parseTlshdVersion(string(out))
	if err != nil {
		return "", err
	}
	// 单元存在时服务必须在运行（tlshd 常驻承接内核 TLS 握手 upcall）；
	// 无单元的自定义部署不在此判定。
	if state, err := exec.Command("systemctl", "show", "-p", "LoadState", "--value", "tlshd").Output(); err == nil {
		switch strings.TrimSpace(string(state)) {
		case "loaded":
			if err := exec.Command("systemctl", "is-active", "--quiet", "tlshd").Run(); err != nil {
				return "", fmt.Errorf("service not running (run sudo systemctl enable --now tlshd)")
			}
		case "masked":
			return "", fmt.Errorf("tlshd.service is masked")
		}
	}
	return ver, nil
}

func tlshdBinaryPath() string {
	if out, err := exec.Command("systemctl", "show", "-p", "ExecStart", "--value", "tlshd").Output(); err == nil {
		if p := parseExecStartPath(string(out)); p != "" {
			if _, statErr := os.Stat(p); statErr == nil {
				return p
			}
		}
	}
	if p, err := exec.LookPath("tlshd"); err == nil {
		return p
	}
	return ""
}

var execStartPathRe = regexp.MustCompile(`path=([^ ;}]+)`)

func parseExecStartPath(out string) string {
	if m := execStartPathRe.FindStringSubmatch(out); m != nil {
		return m[1]
	}
	return ""
}

var tlshdVersionRe = regexp.MustCompile(`ktls-utils\s+([0-9]+(?:\.[0-9]+){1,3})`)

func parseTlshdVersion(out string) (string, error) {
	if m := tlshdVersionRe.FindStringSubmatch(out); m != nil {
		return m[1], nil
	}
	return "", fmt.Errorf("cannot parse tlshd version output: %q", strings.TrimSpace(out))
}

func versionAtLeast(v, min string) bool {
	a, b := strings.Split(v, "."), strings.Split(min, ".")
	for i := range b {
		x, y := 0, 0
		if i < len(a) {
			x, _ = strconv.Atoi(a[i])
		}
		y, _ = strconv.Atoi(b[i])
		if x != y {
			return x > y
		}
	}
	return true
}

// HostPreflightNvmet 校验 nvmet 数据面的宿主前置（join 预检与 host check 共用同一套检查）。
func HostPreflightNvmet(storagerDir string) error {
	var missing []string
	tlshdBad := false
	for _, c := range StorageHostChecks(HostEnvPaths, filepath.Dir(storagerDir)) {
		if c.Status != checkFail {
			continue
		}
		missing = append(missing, c.Detail)
		if c.ID == "storage.tlshd" {
			tlshdBad = true
		}
	}
	if len(missing) == 0 {
		return nil
	}
	hint := fmt.Sprintf("fix (root required, idempotent): sudo bash %s", filepath.Join(storagerDir, "nvmeof", "host-prepare.sh"))
	if tlshdBad {
		hint += fmt.Sprintf("\n  tlshd: install/upgrade ktls-utils >= %s and run sudo systemctl enable --now tlshd (build steps: %s)",
			TlshdMinVersion, filepath.Join(storagerDir, "nvmeof", "nvmet-host", "README.md"))
	}
	return fmt.Errorf("host nvmet prerequisites are not ready (the storage data plane cannot start):\n  %s\n  %s",
		strings.Join(missing, "\n  "), hint)
}
