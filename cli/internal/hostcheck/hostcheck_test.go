// host check：角色矩阵、SKIP 语义、退出判定与 JSON 结构。
package hostcheck

import (
	"bytes"
	"encoding/json"
	"fmt"
	"hexchora/cli/internal/deploy"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const testMountFormat = `{{range .Mounts}}{{.Source}}:{{.Destination}} {{end}}`

func commandKey(name string, args ...string) string {
	return strings.Join(append([]string{name}, args...), " ")
}

// fakeCommands 按完整命令行返回输出；未登记的命令视为不存在。
func fakeCommands(outputs map[string]string) func(string, ...string) (string, error) {
	return func(name string, args ...string) (string, error) {
		key := commandKey(name, args...)
		if out, ok := outputs[key]; ok {
			return out, nil
		}
		return "", fmt.Errorf("unexpected command: %s", key)
	}
}

func fakeTools(available ...string) func(string) (string, error) {
	set := map[string]bool{}
	for _, name := range available {
		set[name] = true
	}
	return func(name string) (string, error) {
		if set[name] {
			return "/usr/bin/" + name, nil
		}
		return "", fmt.Errorf("%s not found", name)
	}
}

// listenerTables 构造同时登记 TCP 与 UDP 两张 ss 表的命令输出 map。
func listenerTables(tcp, udp string) map[string]string {
	return map[string]string{
		commandKey("ss", "-H", "-lnt"): tcp,
		commandKey("ss", "-H", "-lnu"): udp,
	}
}

func storageReadyEnv(t *testing.T) HostEnv {
	t.Helper()
	root := t.TempDir()
	mounts := filepath.Join(root, "mounts")
	if err := os.WriteFile(mounts, []byte("configfs /sys/kernel/config configfs rw 0 0\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	modRoot := filepath.Join(root, "module")
	for _, m := range []string{"nvmet", "nvmet_tcp"} {
		if err := os.MkdirAll(filepath.Join(modRoot, m), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	return HostEnv{
		ProcMounts:    mounts,
		SysModuleRoot: modRoot,
		TlshdVersion:  func() (string, error) { return "1.5.0", nil },
		lookPath:      fakeTools(),
		output:        fakeCommands(map[string]string{}),
		uid:           func() int { return 1000 },
	}
}

func statusOf(report HostReport, id string) CheckStatus {
	for _, c := range report.Checks {
		if c.ID == id {
			return c.Status
		}
	}
	return ""
}

func TestParseHostRole(t *testing.T) {
	for _, raw := range []string{"control", "storage", "all"} {
		if got, err := ParseHostRole(raw); err != nil || string(got) != raw {
			t.Errorf("ParseHostRole(%q) = %q, %v", raw, got, err)
		}
	}
	if _, err := ParseHostRole("worker"); err == nil {
		t.Fatal("unknown roles must be rejected")
	}
}

func TestInferHostRole(t *testing.T) {
	psKey := commandKey("docker", "ps", "--format", composePSFormat)
	cases := []struct {
		name   string
		ps     string
		want   HostRole
		wantEr bool
	}{
		{"control", "a|hexchora-control-plane|\n", RoleControl, false},
		{"storage", "a|storager-agent|\nb|nvmet-host|\n", RoleStorage, false},
		{"all", "a|hexchora-control-plane|\nb|nvmet-host|\nb|storager-agent|\n", RoleAll, false},
		{"none", "", "", true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			env := HostEnv{
				lookPath: fakeTools("docker"),
				output:   fakeCommands(map[string]string{psKey: tc.ps}),
			}
			got, err := InferHostRole(env)
			if tc.wantEr {
				if err == nil || !strings.Contains(err.Error(), "--role") {
					t.Fatalf("err = %v, want a --role hint", err)
				}
				return
			}
			if err != nil || got != tc.want {
				t.Fatalf("InferHostRole = %q, %v; want %q", got, err, tc.want)
			}
		})
	}
}

func TestTLSSnippetCheck(t *testing.T) {
	state := t.TempDir()
	dir := filepath.Join(state, "control-plane", "state", "pki", "nginx")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	env := HostEnv{
		DeploymentChecked: true,
		Deployment:        &deploy.DeploymentRecord{StateDir: state},
	}
	if got := tlsSnippetCheck(env); got.Status != checkFail {
		t.Fatalf("missing snippets: status=%s detail=%s", got.Status, got.Detail)
	}
	snippets := []string{
		"tls-management.conf", "tls-boot.conf", "http-redirect.conf",
		"listen-http.conf", "listen-https.conf", "listen-boot.conf",
	}
	for _, name := range snippets {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("ssl_protocols TLSv1.3;\n"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if got := tlsSnippetCheck(env); got.Status != checkOK {
		t.Fatalf("present snippets: status=%s detail=%s", got.Status, got.Detail)
	}
	if err := os.Chmod(filepath.Join(dir, "tls-management.conf"), 0o666); err != nil {
		t.Fatal(err)
	}
	if got := tlsSnippetCheck(env); got.Status != checkFail {
		t.Fatalf("writable snippet: status=%s detail=%s", got.Status, got.Detail)
	}
	if err := os.Chmod(filepath.Join(dir, "tls-management.conf"), 0o644); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"http-redirect.conf", "listen-http.conf", "listen-https.conf", "listen-boot.conf"} {
		if err := os.Remove(filepath.Join(dir, name)); err != nil {
			t.Fatal(err)
		}
		if got := tlsSnippetCheck(env); got.Status != checkFail || !strings.Contains(got.Detail, name) {
			t.Fatalf("missing %s: status=%s detail=%s", name, got.Status, got.Detail)
		}
		if err := os.WriteFile(filepath.Join(dir, name), []byte("listen 80;\n"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
}

func TestStorageChecksPass(t *testing.T) {
	report := RunHostChecks(storageReadyEnv(t), t.TempDir(), RoleStorage)
	for _, id := range []string{"storage.module.nvmet", "storage.module.nvmet-tcp", "storage.configfs", "storage.tlshd"} {
		if got := statusOf(report, id); got != checkOK {
			t.Errorf("%s = %s, want ok", id, got)
		}
	}
	if report.Summary.Fail != 0 {
		t.Fatalf("summary = %+v, want 0 fail", report.Summary)
	}
	if report.Blocks(false) {
		t.Fatal("all passing must not block")
	}
}

func TestStorageChecksFail(t *testing.T) {
	root := t.TempDir()
	mounts := filepath.Join(root, "mounts")
	if err := os.WriteFile(mounts, []byte("sysfs /sys sysfs rw 0 0\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	env := HostEnv{
		ProcMounts:    mounts,
		SysModuleRoot: filepath.Join(root, "module"),
		TlshdVersion:  func() (string, error) { return "1.4.9", nil },
		lookPath:      fakeTools(),
		output:        fakeCommands(map[string]string{}),
		uid:           func() int { return 1000 },
	}
	report := RunHostChecks(env, root, RoleStorage)
	if report.Summary.Fail != 4 {
		t.Fatalf("summary = %+v, want 4 fail", report.Summary)
	}
	if !report.Blocks(false) {
		t.Fatal("FAIL must block")
	}
	// join 预检复用同一套检查：错误内容与提示保持一致
	old := HostEnvPaths
	HostEnvPaths = env
	t.Cleanup(func() { HostEnvPaths = old })
	err := HostPreflightNvmet(filepath.Join(root, "storager"))
	if err == nil {
		t.Fatal("unready host prerequisites must fail")
	}
	for _, want := range []string{"nvmet", "nvmet-tcp", "configfs", "tlshd version too old: 1.4.9", "host-prepare.sh"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("error is missing %q:\n%v", want, err)
		}
	}
}

func TestListenerRoleMatrix(t *testing.T) {
	// 4840 只对存储节点放行，443 只对控制面放行；回环监听不参与判定。
	ssOutput := "LISTEN 0 128 0.0.0.0:4840 0.0.0.0:*\n" +
		"LISTEN 0 128 0.0.0.0:443 0.0.0.0:*\n" +
		"LISTEN 0 128 127.0.0.1:3306 0.0.0.0:*\n"
	env := storageReadyEnv(t)
	env.lookPath = fakeTools("ss")
	env.output = fakeCommands(listenerTables(ssOutput, ""))
	env.uid = func() int { return 1000 }

	control := RunHostChecks(env, t.TempDir(), RoleControl)
	if got := statusOf(control, "host.listeners"); got != checkFail {
		t.Fatalf("control role: listener=%s, 4840 must not be allowed for the control role", got)
	}
	storage := RunHostChecks(env, t.TempDir(), RoleStorage)
	if got := statusOf(storage, "host.listeners"); got != checkFail {
		t.Fatalf("storage role: listener=%s, 443 must not be allowed for the storage role", got)
	}
	all := RunHostChecks(env, t.TempDir(), RoleAll)
	if got := statusOf(all, "host.listeners"); got != checkOK {
		t.Fatalf("all role: listener=%s, 4840/443 must both be allowed", got)
	}
}

func TestListenerAllowsBootHTTPSPort(t *testing.T) {
	env := storageReadyEnv(t)
	env.lookPath = fakeTools("ss")
	env.uid = func() int { return 1000 }

	ssOutput := "LISTEN 0 128 0.0.0.0:443 0.0.0.0:*\n" +
		"LISTEN 0 128 *:4443 *:*\n"
	env.output = fakeCommands(listenerTables(ssOutput, ""))
	if got := statusOf(RunHostChecks(env, t.TempDir(), RoleControl), "host.listeners"); got != checkOK {
		t.Fatalf("control role: listener=%s, default boot HTTPS port 4443 must be allowed", got)
	}

	t.Setenv("HEXCHORA_HTTPS_PORT", "8443")
	t.Setenv("HEXCHORA_BOOT_HTTPS_PORT", "9443")
	ssOutput = "LISTEN 0 128 0.0.0.0:8443 0.0.0.0:*\n" +
		"LISTEN 0 128 *:9443 *:*\n"
	env.output = fakeCommands(listenerTables(ssOutput, ""))
	if got := statusOf(RunHostChecks(env, t.TempDir(), RoleControl), "host.listeners"); got != checkOK {
		t.Fatalf("control role: listener=%s, configured HTTPS ports must be allowed", got)
	}
}

func TestListenerAllowsDHCPv6Port(t *testing.T) {
	env := storageReadyEnv(t)
	env.lookPath = fakeTools("ss")
	env.uid = func() int { return 1000 }
	env.output = fakeCommands(listenerTables("", "UNCONN 0 0 *:547 *:*\n"))
	for _, role := range []HostRole{RoleControl, RoleAll} {
		if got := statusOf(RunHostChecks(env, t.TempDir(), role), "host.listeners"); got != checkOK {
			t.Fatalf("%s role: listener=%s, DHCPv6 port 547 must be allowed", role, got)
		}
	}
	if got := statusOf(RunHostChecks(env, t.TempDir(), RoleStorage), "host.listeners"); got != checkFail {
		t.Fatalf("storage role: listener=%s, DHCPv6 port 547 must not be allowed", got)
	}
	// TCP 547 不是白名单端口：只有 UDP 547 属于 DHCPv6。
	env.output = fakeCommands(listenerTables("LISTEN 0 128 *:547 *:*\n", ""))
	report := RunHostChecks(env, t.TempDir(), RoleControl)
	if got := statusOf(report, "host.listeners"); got != checkFail {
		t.Fatalf("control role: listener=%s, TCP port 547 must not be allowed", got)
	}
	for _, c := range report.Checks {
		if c.ID == "host.listeners" && !strings.Contains(c.Detail, "tcp 0.0.0.0:547") && !strings.Contains(c.Detail, "tcp *:547") {
			t.Fatalf("listener detail = %q, want tcp prefix", c.Detail)
		}
	}
}

func TestListenerUDPPortMatrix(t *testing.T) {
	env := storageReadyEnv(t)
	env.lookPath = fakeTools("ss")
	env.uid = func() int { return 1000 }

	for _, port := range []string{"53", "67", "69", "547"} {
		env.output = fakeCommands(listenerTables("", "UNCONN 0 0 *:"+port+" *:*\n"))
		for _, role := range []HostRole{RoleControl, RoleAll} {
			if got := statusOf(RunHostChecks(env, t.TempDir(), role), "host.listeners"); got != checkOK {
				t.Fatalf("%s role: listener=%s, UDP port %s must be allowed", role, got, port)
			}
		}
		if got := statusOf(RunHostChecks(env, t.TempDir(), RoleStorage), "host.listeners"); got != checkFail {
			t.Fatalf("storage role: listener=%s, UDP port %s must not be allowed", got, port)
		}
	}

	// 管理面与安全启动引导面的端口只允许 TCP，UDP 443/4443 不放行。
	env.output = fakeCommands(listenerTables("", "UNCONN 0 0 0.0.0.0:443 0.0.0.0:*\n"+
		"UNCONN 0 0 0.0.0.0:4443 0.0.0.0:*\n"))
	report := RunHostChecks(env, t.TempDir(), RoleControl)
	c := listenerCheckResult(report)
	if c.Status != checkFail {
		t.Fatalf("control role: listener=%s, UDP 443/4443 must not be allowed", c.Status)
	}
	if !strings.Contains(c.Detail, "udp 0.0.0.0:443") || !strings.Contains(c.Detail, "udp 0.0.0.0:4443") {
		t.Fatalf("listener detail = %q, want udp-prefixed listeners", c.Detail)
	}
}

func TestListenerUnexpectedUDPAndTitles(t *testing.T) {
	env := storageReadyEnv(t)
	env.lookPath = fakeTools("ss")
	env.uid = func() int { return 1000 }
	env.output = fakeCommands(listenerTables("", "UNCONN 0 0 0.0.0.0:5353 0.0.0.0:*\n"))
	c := listenerCheckResult(RunHostChecks(env, t.TempDir(), RoleControl))
	if c.ID != "host.listeners" {
		t.Fatalf("listener id = %q, want host.listeners", c.ID)
	}
	if c.Title != "public TCP/UDP listeners" {
		t.Fatalf("listener title = %q, want public TCP/UDP listeners", c.Title)
	}
	if c.Status != checkFail {
		t.Fatalf("listener=%s, unexpected UDP port 5353 must fail", c.Status)
	}
	if !strings.Contains(c.Detail, "udp 0.0.0.0:5353") {
		t.Fatalf("listener detail = %q, want udp-prefixed listener", c.Detail)
	}
}

func TestListenerTableReadFailureWarns(t *testing.T) {
	env := storageReadyEnv(t)
	env.lookPath = fakeTools("ss")
	env.uid = func() int { return 1000 }

	// 只有 UDP 表成功：TCP 表读取失败必须返回 warn 并指明是哪张表。
	env.output = fakeCommands(map[string]string{commandKey("ss", "-H", "-lnu"): ""})
	c := listenerCheckResult(RunHostChecks(env, t.TempDir(), RoleControl))
	if c.Status != checkWarn {
		t.Fatalf("TCP read failure: listener=%s, want warn", c.Status)
	}
	if !strings.Contains(c.Detail, "TCP") {
		t.Fatalf("TCP read failure detail = %q, want TCP table named", c.Detail)
	}

	// 只有 TCP 表成功：UDP 表读取失败必须返回 warn 并指明是哪张表。
	env.output = fakeCommands(map[string]string{commandKey("ss", "-H", "-lnt"): ""})
	c = listenerCheckResult(RunHostChecks(env, t.TempDir(), RoleControl))
	if c.Status != checkWarn {
		t.Fatalf("UDP read failure: listener=%s, want warn", c.Status)
	}
	if !strings.Contains(c.Detail, "UDP") {
		t.Fatalf("UDP read failure detail = %q, want UDP table named", c.Detail)
	}
}

func listenerCheckResult(report HostReport) HostCheck {
	for _, c := range report.Checks {
		if c.ID == "host.listeners" {
			return c
		}
	}
	return HostCheck{}
}

func TestMissingComposeLabelsAreSkip(t *testing.T) {
	// 容器存在但没有 compose 服务标签：不能当成控制面容器而“通过”。
	env := HostEnv{
		lookPath: fakeTools("docker", "ss"),
		uid:      func() int { return 1000 },
		output: fakeCommands(map[string]string{
			commandKey("docker", "info"):                            "Server Version: 28\n",
			commandKey("docker", "ps", "--format", composePSFormat): "abc||0.0.0.0:80->80/tcp\n",
			commandKey("ss", "-H", "-lnt"):                          "",
			commandKey("ss", "-H", "-lnu"):                          "",
		}),
	}
	report := RunHostChecks(env, t.TempDir(), RoleControl)
	for _, id := range []string{"control.control-plane", "control.docker-socket", "control.nginx-pki"} {
		if got := statusOf(report, id); got != checkSkip {
			t.Errorf("%s = %s, want skip", id, got)
		}
	}
}

func TestSkipIsNotPass(t *testing.T) {
	// 无 root + 无 docker + 无凭据目录：所有容器/防火墙/凭据检查为 SKIP。
	// 默认不阻断，--strict 必须阻断（SKIP 不计为通过）。
	env := HostEnv{
		lookPath: fakeTools("ss"),
		output: fakeCommands(map[string]string{
			commandKey("ss", "-H", "-lnt"): "",
			commandKey("ss", "-H", "-lnu"): "",
		}),
		uid: func() int { return 1000 },
	}
	report := RunHostChecks(env, t.TempDir(), RoleControl)
	if report.Summary.Fail != 0 || report.Summary.Skip == 0 {
		t.Fatalf("summary = %+v, want 0 fail / >0 skip", report.Summary)
	}
	if report.Blocks(false) {
		t.Fatal("SKIP must not block by default")
	}
	if !report.Blocks(true) {
		t.Fatal("--strict must treat SKIP as a failure")
	}
}

func TestDeploymentChecksSkipWithoutStateRoot(t *testing.T) {
	env := HostEnv{
		lookPath: fakeTools("ss"),
		output: fakeCommands(map[string]string{
			commandKey("ss", "-H", "-lnt"): "",
			commandKey("ss", "-H", "-lnu"): "",
		}),
		uid: func() int { return 1000 },
	}
	report := RunHostChecks(env, t.TempDir(), RoleControl)
	for _, id := range []string{"control.state-root", "control.Deployment-record"} {
		if got := statusOf(report, id); got != checkSkip {
			t.Errorf("%s = %s, want skip", id, got)
		}
	}
	for _, c := range report.Checks {
		if (c.ID == "control.state-root" || c.ID == "control.Deployment-record") &&
			!strings.Contains(c.Detail, "no state root configured") {
			t.Errorf("%s detail = %q, want no-state-root explanation", c.ID, c.Detail)
		}
	}
	if report.Blocks(false) {
		t.Fatal("missing state root must not block by default")
	}
	if !report.Blocks(true) {
		t.Fatal("--strict must treat skipped deployment checks as a failure")
	}
}

func TestControlContainerChecks(t *testing.T) {
	psKey := commandKey("docker", "ps", "--format", composePSFormat)
	cpInspectKey := commandKey("docker", "inspect", "cp1", "--format", testMountFormat)
	webuiInspectKey := commandKey("docker", "inspect", "w1", "--format", testMountFormat)
	env := HostEnv{
		lookPath: fakeTools("docker"),
		uid:      func() int { return 1000 },
		output: fakeCommands(map[string]string{
			commandKey("docker", "info"): "Server Version: 28\n",
			psKey: "cp1|hexchora-control-plane|0.0.0.0:80->80/tcp\n" +
				"w1|hexchora-nginx|",
			cpInspectKey:    "/var/run/docker.sock:/var/run/docker.sock ",
			webuiInspectKey: "/srv/hexchora/control_plane/state/pki/ca:/etc/nginx/ca ",
		}),
	}
	report := RunHostChecks(env, t.TempDir(), RoleControl)
	for _, id := range []string{"control.control-plane", "control.docker-socket", "control.nginx-pki"} {
		if got := statusOf(report, id); got != checkFail {
			t.Errorf("%s = %s, want fail", id, got)
		}
	}
}

func TestControlContainerChecksPass(t *testing.T) {
	psKey := commandKey("docker", "ps", "--format", composePSFormat)
	cpInspectKey := commandKey("docker", "inspect", "cp1", "--format", testMountFormat)
	webuiInspectKey := commandKey("docker", "inspect", "w1", "--format", testMountFormat)
	env := HostEnv{
		lookPath: fakeTools("docker"),
		uid:      func() int { return 1000 },
		output: fakeCommands(map[string]string{
			commandKey("docker", "info"): "Server Version: 28\n",
			psKey: "cp1|hexchora-control-plane|\n" +
				"w1|hexchora-nginx|",
			cpInspectKey:    "/srv/control_plane/state/certs:/etc/nginx/certs ",
			webuiInspectKey: "/srv/control_plane/state/pki/nginx:/etc/nginx/pki ",
		}),
	}
	report := RunHostChecks(env, t.TempDir(), RoleControl)
	for _, id := range []string{"control.control-plane", "control.docker-socket", "control.nginx-pki", "host.docker-daemon"} {
		if got := statusOf(report, id); got != checkOK {
			t.Errorf("%s = %s, want ok", id, got)
		}
	}
}

func TestHostReportJSON(t *testing.T) {
	report := RunHostChecks(storageReadyEnv(t), t.TempDir(), RoleStorage)
	report.Strict = true
	var buf bytes.Buffer
	if err := PrintHostReport(&buf, report, true); err != nil {
		t.Fatal(err)
	}
	var decoded HostReport
	if err := json.Unmarshal(buf.Bytes(), &decoded); err != nil {
		t.Fatalf("invalid JSON: %v\n%s", err, buf.String())
	}
	if decoded.Role != "storage" || !decoded.Strict || decoded.Summary.OK != 4 {
		t.Fatalf("decoded = %+v", decoded)
	}
	if decoded.Summary.Fail != 0 {
		t.Fatalf("decoded summary = %+v, want 0 fail", decoded.Summary)
	}
	if statusOf(decoded, "storage.module.nvmet") != checkOK || statusOf(decoded, "host.listeners") == "" {
		t.Fatalf("checks = %+v", decoded.Checks)
	}
}

func TestCredentialChecks(t *testing.T) {
	root := t.TempDir()
	state := filepath.Join(root, "control_plane", "state")
	caDir := filepath.Join(state, "pki", "ca", "nodes")
	if err := os.MkdirAll(caDir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(state, "hexchora.db"), []byte("db"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(state, "audit.db"), []byte("audit"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(caDir, "ca.key"), []byte("k"), 0o644); err != nil {
		t.Fatal(err)
	}
	env := HostEnv{
		ControlStateDir: state,
		lookPath:        fakeTools(),
		output:          fakeCommands(map[string]string{}),
		uid:             func() int { return 1000 },
	}
	report := RunHostChecks(env, root, RoleControl)
	if got := statusOf(report, "control.credentials.hexchora.db"); got != checkOK {
		t.Errorf("hexchora.db = %s, want ok", got)
	}
	if got := statusOf(report, "control.credentials.audit.db"); got != checkOK {
		t.Errorf("audit.db = %s, want ok", got)
	}
	if got := statusOf(report, "control.credentials.ca-key.nodes"); got != checkFail {
		t.Errorf("ca.key = %s, want fail (private keys must be 0600)", got)
	}
}

func TestParseTlshdVersion(t *testing.T) {
	ver, err := parseTlshdVersion("tlshd, built from ktls-utils 1.5.0 on Oct 27 2026 13:20:47")
	if err != nil || ver != "1.5.0" {
		t.Fatalf("parse = %q, %v; want 1.5.0", ver, err)
	}
	if _, err := parseTlshdVersion("tlshd, unknown build"); err == nil {
		t.Fatal("unparseable output must be rejected")
	}
}

func TestVersionAtLeast(t *testing.T) {
	cases := []struct {
		v, min string
		want   bool
	}{
		{"1.5.0", "1.5.0", true},
		{"1.5.1", "1.5.0", true},
		{"1.10.0", "1.5.0", true},
		{"2.0.0", "1.5.0", true},
		{"1.4.9", "1.5.0", false},
		{"1.4", "1.5.0", false},
		{"1.5", "1.5.0", true},
	}
	for _, tc := range cases {
		if got := versionAtLeast(tc.v, tc.min); got != tc.want {
			t.Errorf("versionAtLeast(%q, %q) = %v; want %v", tc.v, tc.min, got, tc.want)
		}
	}
}

func TestParseExecStartPath(t *testing.T) {
	out := "{ path=/usr/local/sbin/tlshd ; argv[]=/usr/local/sbin/tlshd -c /etc/tlshd/config ; ignore_errors=no ; }"
	if got := parseExecStartPath(out); got != "/usr/local/sbin/tlshd" {
		t.Fatalf("parseExecStartPath = %q", got)
	}
	if got := parseExecStartPath(""); got != "" {
		t.Fatalf("empty output should yield an empty path: %q", got)
	}
}

func TestMasterKeyChecks(t *testing.T) {
	root := t.TempDir()
	stateRoot := filepath.Join(root, "state")
	stateDir := filepath.Join(stateRoot, "control-plane", "state")
	if err := os.MkdirAll(stateDir, 0o700); err != nil {
		t.Fatal(err)
	}
	keyPath := filepath.Join(root, "ca-master.key")
	env := HostEnv{
		ControlStateDir: stateDir,
		StateRoot:       stateRoot,
		MasterKeyFile:   keyPath,
		lookPath:        fakeTools(),
		output:          fakeCommands(map[string]string{}),
		uid:             func() int { return 1000 },
	}
	report := RunHostChecks(env, root, RoleControl)
	if got := statusOf(report, "control.ca-master-key"); got != checkFail {
		t.Errorf("missing key = %s, want fail", got)
	}
	if err := os.WriteFile(keyPath, make([]byte, 32), 0o644); err != nil {
		t.Fatal(err)
	}
	report = RunHostChecks(env, root, RoleControl)
	if got := statusOf(report, "control.ca-master-key"); got != checkFail {
		t.Errorf("loose mode = %s, want fail", got)
	}
	if err := os.Chmod(keyPath, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(keyPath, make([]byte, 31), 0o600); err != nil {
		t.Fatal(err)
	}
	report = RunHostChecks(env, root, RoleControl)
	if got := statusOf(report, "control.ca-master-key"); got != checkFail {
		t.Errorf("short key = %s, want fail", got)
	}
	if err := os.WriteFile(keyPath, make([]byte, 32), 0o400); err != nil {
		t.Fatal(err)
	}
	report = RunHostChecks(env, root, RoleControl)
	if got := statusOf(report, "control.ca-master-key"); got != checkOK {
		t.Errorf("valid key = %s, want ok", got)
	}
	if got := statusOf(report, "control.ca-master-key-placement"); got != checkOK {
		t.Errorf("outside placement = %s, want ok", got)
	}
	env.MasterKeyFile = filepath.Join(stateRoot, "ca-master.key")
	if err := os.WriteFile(env.MasterKeyFile, make([]byte, 32), 0o600); err != nil {
		t.Fatal(err)
	}
	report = RunHostChecks(env, root, RoleControl)
	if got := statusOf(report, "control.ca-master-key-placement"); got != checkFail {
		t.Errorf("inside placement = %s, want fail", got)
	}
}

const hostIPv6OnlyDeclaration = `apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: hexchora-cp
spec:
  networking:
    interface: br0
    ipv6:
      subnet: fd00:80::/64
      dhcpRange: fd00:80::100,fd00:80::200
      dns: fd00:80::1
      bootServerIp: fd00:80::2
`

const hostIPv4OnlyDeclaration = `apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: hexchora-cp
spec:
  networking:
    interface: br0
    ipv4:
      subnet: 192.168.80.0/24
      dhcpRange: 192.168.80.50,192.168.80.100
      gateway: 192.168.80.2
      dns: 223.5.5.5
`

const hostNodeIPv6Declaration = `apiVersion: hexchora.io/v1
kind: NodeConfiguration
spec:
  agent:
    backend: nvmet
    storagerIp: fd00:80::10
    diskDir: /storager_img
    nqnBase: nqn.2026-12.com.hexchora
  controlPlane:
    url: https://[fd00:80::2]
`

const hostNodeIPv4Declaration = `apiVersion: hexchora.io/v1
kind: NodeConfiguration
spec:
  agent:
    backend: nvmet
    storagerIp: 192.168.80.10
    diskDir: /storager_img
    nqnBase: nqn.2026-12.com.hexchora
  controlPlane:
    url: https://192.168.80.2
`

const hostIPv6DnsmasqConf = `interface=br0
bind-interfaces
enable-ra
dhcp-range=fd00:80::100,fd00:80::200,64,12h
dhcp-option=option6:dns-server,[fd00:80::1]
dhcp-option=tag:!ipxe,option6:bootfile-url,tftp://[fd00:80::2]/snponly.efi
enable-tftp
tftp-root=/var/tftp
`

func writeHostDeclaration(t *testing.T, root, body string) string {
	t.Helper()
	path := filepath.Join(root, "control_plane", "hexchora.yaml")
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func writeHostSysctl(t *testing.T, root, rel, value string) {
	t.Helper()
	path := filepath.Join(root, "proc-sys", rel)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(value+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
}

func writeHostDnsmasqConf(t *testing.T, root, body string) {
	t.Helper()
	writeHostDnsmasqAt(t, filepath.Join(root, "dnsmasq", "dnsmasq.conf"), body)
}

func writeHostDnsmasqAt(t *testing.T, path, body string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
}

func writeHostNodeDeclaration(t *testing.T, root, body string) string {
	t.Helper()
	path := filepath.Join(root, "storager", "hexchora.yaml")
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func hostIPv6Env(root string, tools []string, outputs map[string]string) HostEnv {
	return HostEnv{
		ProcSysRoot: filepath.Join(root, "proc-sys"),
		ConfigFile:  filepath.Join(root, "control_plane", "hexchora.yaml"),
		lookPath:    fakeTools(tools...),
		output:      fakeCommands(outputs),
		uid:         func() int { return 0 },
	}
}

func TestListenerIPv6AddressesAndPorts(t *testing.T) {
	env := storageReadyEnv(t)
	env.lookPath = fakeTools("ss")
	env.uid = func() int { return 1000 }
	tcp := "LISTEN 0 128 [::]:443 [::]:*\n" +
		"LISTEN 0 128 [::]:4443 [::]:*\n" +
		"LISTEN 0 128 [fd00:80::2]:80 [fd00:80::2]:*\n" +
		"LISTEN 0 128 [::1]:3306 [::1]:*\n"
	udp := "UNCONN 0 0 [::]:547 [::]:*\n" +
		"UNCONN 0 0 [::]:69 [::]:*\n" +
		"UNCONN 0 0 [fd00:80::2]:53 [fd00:80::2]:*\n" +
		"UNCONN 0 0 [::1]:5353 [::1]:*\n"
	env.output = fakeCommands(listenerTables(tcp, udp))

	// 控制面：IPv6 管理/引导/DHCPv6/TFTP 端口放行，loopback [::1] 忽略。
	if got := statusOf(RunHostChecks(env, t.TempDir(), RoleControl), "host.listeners"); got != checkOK {
		t.Fatalf("control IPv6 listeners = %s, want ok", got)
	}
	// 存储角色：4840 不在白名单（即使只绑在宿主 IPv6 地址上）。
	if got := statusOf(RunHostChecks(env, t.TempDir(), RoleStorage), "host.listeners"); got != checkFail {
		t.Fatalf("storage IPv6 listeners = %s, want fail", got)
	}
	// all 角色：两套端口都放行。
	if got := statusOf(RunHostChecks(env, t.TempDir(), RoleAll), "host.listeners"); got != checkOK {
		t.Fatalf("all IPv6 listeners = %s, want ok", got)
	}

	// 存储角色：IPv6 宿主绑定与通配的 Agent 4840 / 数据面 4421 放行。
	storageTCP := "LISTEN 0 128 [fd00:80::2]:4840 [fd00:80::2]:*\n" +
		"LISTEN 0 128 [::]:4421 [::]:*\n" +
		"LISTEN 0 128 [::1]:3306 [::1]:*\n"
	env.output = fakeCommands(listenerTables(storageTCP, "UNCONN 0 0 [::1]:5353 [::1]:*\n"))
	if got := statusOf(RunHostChecks(env, t.TempDir(), RoleStorage), "host.listeners"); got != checkOK {
		t.Fatalf("storage IPv6 data-plane listeners = %s, want ok", got)
	}
	if got := statusOf(RunHostChecks(env, t.TempDir(), RoleControl), "host.listeners"); got != checkFail {
		t.Fatalf("control IPv6 data-plane listeners = %s, want fail", got)
	}
}

func TestFirewallIPv6OnlyUsesIP6Tables(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv6OnlyDeclaration)
	env := hostIPv6Env(root, []string{"ufw", "ip6tables", "nft"}, map[string]string{
		commandKey("ufw", "status"):          "Status: inactive\n",
		commandKey("ip6tables", "-S"):        "-P INPUT ACCEPT\n-A INPUT -p ipv6-icmp -j ACCEPT\n-A INPUT -p udp --dport 547 -j ACCEPT\n",
		commandKey("nft", "list", "ruleset"): "",
	})
	env.uid = func() int { return 1000 } // 非 root 仍为 skip
	if got := statusOf(RunHostChecks(env, root, RoleControl), "host.firewall"); got != checkSkip {
		t.Fatalf("non-root firewall = %s, want skip", got)
	}
	env.uid = func() int { return 0 }
	// 默认 ACCEPT 下的 ACCEPT 规则不构成过滤证据。
	if c := checkByID(RunHostChecks(env, root, RoleControl), "host.firewall"); c.Status != checkWarn ||
		!strings.Contains(c.Detail, "no IPv6 firewall rules") {
		t.Fatalf("accept-only IPv6 rules = %s (%s), want warn", c.Status, c.Detail)
	}
	env.output = fakeCommands(map[string]string{
		commandKey("ufw", "status"):   "Status: inactive\n",
		commandKey("ip6tables", "-S"): "-P INPUT DROP\n-A INPUT -p ipv6-icmp -j ACCEPT\n-A INPUT -p udp --dport 547 -j ACCEPT\n",
	})
	report := RunHostChecks(env, root, RoleControl)
	c := checkByID(report, "host.firewall")
	if c.Status != checkOK {
		t.Fatalf("IPv6-only firewall = %s (%s), want ok (IPv4 DOCKER-USER must not be required)", c.Status, c.Detail)
	}
	if !strings.Contains(c.Detail, "IPv6") {
		t.Fatalf("firewall detail = %q, want IPv6 evidence", c.Detail)
	}
}

func TestFirewallUfwActiveRequiresIPv6EnabledForIPv6(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv6OnlyDeclaration)
	env := hostIPv6Env(root, []string{"ufw"}, map[string]string{
		commandKey("ufw", "status"): "Status: active\n",
	})
	env.readFile = func(path string) ([]byte, error) {
		if path == "/etc/default/ufw" {
			return []byte("IPV6=no\n"), nil
		}
		return os.ReadFile(path)
	}
	c := checkByID(RunHostChecks(env, root, RoleControl), "host.firewall")
	if c.Status != checkWarn || !strings.Contains(c.Detail, "IPv6 disabled") {
		t.Fatalf("ufw with IPv6 disabled = %s (%s), want warn", c.Status, c.Detail)
	}
	env.readFile = func(path string) ([]byte, error) {
		if path == "/etc/default/ufw" {
			return []byte("IPV6=yes\n"), nil
		}
		return os.ReadFile(path)
	}
	c = checkByID(RunHostChecks(env, root, RoleControl), "host.firewall")
	if c.Status != checkOK || !strings.Contains(c.Detail, "IPv6: ufw active") {
		t.Fatalf("ufw with IPv6 enabled = %s (%s), want ok", c.Status, c.Detail)
	}
}

func TestFirewallIPv4UsesUfwOrFilterRulesWithoutDockerUser(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv4OnlyDeclaration)
	outputs := map[string]string{
		commandKey("ufw", "status"):  "Status: active\n",
		commandKey("iptables", "-S"): "-P INPUT ACCEPT\n-P FORWARD ACCEPT\n-N DOCKER-USER\n-P DOCKER-USER RETURN\n",
	}
	env := HostEnv{
		ConfigFile: filepath.Join(root, "control_plane", "hexchora.yaml"),
		lookPath:   fakeTools("ufw", "iptables"),
		output:     fakeCommands(outputs),
		uid:        func() int { return 0 },
	}
	c := checkByID(RunHostChecks(env, root, RoleControl), "host.firewall")
	if c.Status != checkOK || !strings.Contains(c.Detail, "ufw active") {
		t.Fatalf("ufw active IPv4 firewall = %s (%s), want ok via ufw", c.Status, c.Detail)
	}

	outputs[commandKey("ufw", "status")] = "Status: inactive\n"
	c = checkByID(RunHostChecks(env, root, RoleControl), "host.firewall")
	if c.Status != checkWarn || !strings.Contains(c.Detail, "no IPv4 firewall rules") {
		t.Fatalf("inactive ufw empty iptables = %s (%s), want warn", c.Status, c.Detail)
	}
	outputs[commandKey("iptables", "-S")] = "-P INPUT ACCEPT\n-A INPUT -p tcp --dport 443 -j ACCEPT\n"
	c = checkByID(RunHostChecks(env, root, RoleControl), "host.firewall")
	if c.Status != checkWarn || !strings.Contains(c.Detail, "no IPv4 firewall rules") {
		t.Fatalf("accept-only iptables = %s (%s), want warn", c.Status, c.Detail)
	}
	outputs[commandKey("iptables", "-S")] = "-P INPUT ACCEPT\n-A INPUT -p tcp --dport 443 -j ACCEPT\n-A INPUT -j REJECT\n"
	c = checkByID(RunHostChecks(env, root, RoleControl), "host.firewall")
	if c.Status != checkOK || !strings.Contains(c.Detail, "IPv4: filtering rules present") {
		t.Fatalf("iptables reject rule = %s (%s), want ok", c.Status, c.Detail)
	}
	outputs[commandKey("iptables", "-S")] = "-P INPUT DROP\n-A INPUT -p tcp --dport 443 -j ACCEPT\n"
	c = checkByID(RunHostChecks(env, root, RoleControl), "host.firewall")
	if c.Status != checkOK || !strings.Contains(c.Detail, "IPv4: filtering rules present") {
		t.Fatalf("iptables policy drop = %s (%s), want ok", c.Status, c.Detail)
	}
}

func TestFirewallIgnoresDockerDefaultChains(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv4OnlyDeclaration)
	env := HostEnv{
		ConfigFile: filepath.Join(root, "control_plane", "hexchora.yaml"),
		lookPath:   fakeTools("ufw", "iptables"),
		output: fakeCommands(map[string]string{
			commandKey("ufw", "status"): "Status: inactive\n",
			commandKey("iptables", "-S"): "-P INPUT ACCEPT\n-P FORWARD DROP\n-N DOCKER\n" +
				"-A FORWARD -j DOCKER-USER\n-A DOCKER-USER -j RETURN\n-A DOCKER -i br0 -j RETURN\n",
		}),
		uid: func() int { return 0 },
	}
	c := checkByID(RunHostChecks(env, root, RoleControl), "host.firewall")
	if c.Status != checkWarn || !strings.Contains(c.Detail, "no IPv4 firewall rules") {
		t.Fatalf("Docker-only iptables = %s (%s), want warn without IPv4 firewall rules", c.Status, c.Detail)
	}
}

func TestFirewallIPv6IgnoresDockerAndIPv4OnlyNftRules(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv6OnlyDeclaration)
	env := hostIPv6Env(root, []string{"ufw", "ip6tables", "nft"}, map[string]string{
		commandKey("ufw", "status"):   "Status: inactive\n",
		commandKey("ip6tables", "-S"): "-P INPUT ACCEPT\n-A FORWARD -j DOCKER-USER\n-A DOCKER-USER -j RETURN\n",
		commandKey("nft", "list", "ruleset"): "table ip filter {\n  chain input {\n" +
			"    type filter hook input priority filter; policy drop;\n    tcp dport 443 accept\n  }\n}\n" +
			"table ip nat {\n  chain PREROUTING {\n    dnat to 172.18.0.2\n  }\n}\n" +
			"table inet mixed {\n  chain input {\n    type filter hook input priority filter; policy accept;\n" +
			"    ip saddr 192.168.0.0/16 accept\n  }\n}\n",
	})
	c := checkByID(RunHostChecks(env, root, RoleControl), "host.firewall")
	if c.Status != checkWarn || !strings.Contains(c.Detail, "no IPv6 firewall rules") {
		t.Fatalf("Docker and IPv4-only nft = %s (%s), want warn without IPv6 firewall rules", c.Status, c.Detail)
	}
}

func TestFirewallAcceptsNftRules(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv6OnlyDeclaration)
	env := hostIPv6Env(root, []string{"nft"}, map[string]string{
		commandKey("nft", "list", "ruleset"): "table inet filter {\n  chain input {\n    type filter hook input priority filter; policy drop;\n    tcp dport 443 accept\n  }\n}\n",
	})
	c := checkByID(RunHostChecks(env, root, RoleControl), "host.firewall")
	if c.Status != checkOK {
		t.Fatalf("nft-only IPv6 firewall = %s (%s), want ok", c.Status, c.Detail)
	}
	env.output = fakeCommands(map[string]string{
		commandKey("nft", "list", "ruleset"): "table ip6 filter {\n  chain INPUT {\n" +
			"    type filter hook input priority filter; policy drop;\n    tcp dport 443 accept\n  }\n}\n",
	})
	if c := checkByID(RunHostChecks(env, root, RoleControl), "host.firewall"); c.Status != checkOK {
		t.Fatalf("nft ip6 input rules = %s (%s), want ok", c.Status, c.Detail)
	}
	env.output = fakeCommands(map[string]string{
		commandKey("nft", "list", "ruleset"): "table inet filter {\n  chain input {\n    type filter hook input priority filter; policy accept;\n    tcp dport 443 accept\n  }\n}\n",
	})
	if c := checkByID(RunHostChecks(env, root, RoleControl), "host.firewall"); c.Status != checkWarn {
		t.Fatalf("nft accept-only rules = %s (%s), want warn", c.Status, c.Detail)
	}
	env.output = fakeCommands(map[string]string{
		commandKey("nft", "list", "ruleset"): "table inet filter {\n  chain input {\n    type filter hook input priority filter; policy accept;\n" +
			"    ip6 saddr fd00:80::/64 drop\n  }\n}\n",
	})
	if c := checkByID(RunHostChecks(env, root, RoleControl), "host.firewall"); c.Status != checkOK {
		t.Fatalf("nft inet ip6 drop rule = %s (%s), want ok", c.Status, c.Detail)
	}
	env.output = fakeCommands(map[string]string{
		commandKey("nft", "list", "ruleset"): "table inet filter {\n  chain input {\n    type filter hook input priority filter; policy accept;\n" +
			"    ip saddr 10.0.0.0/8 drop\n  }\n}\n",
	})
	if c := checkByID(RunHostChecks(env, root, RoleControl), "host.firewall"); c.Status != checkWarn {
		t.Fatalf("nft inet ipv4-only drop rule = %s (%s), want warn for IPv6", c.Status, c.Detail)
	}
	// 仅有空 table/policy 行不视为过滤规则。
	env.output = fakeCommands(map[string]string{
		commandKey("nft", "list", "ruleset"): "table inet filter {\n  chain input {\n    type filter hook input priority filter; policy accept;\n  }\n}\n",
	})
	if c := checkByID(RunHostChecks(env, root, RoleControl), "host.firewall"); c.Status != checkWarn {
		t.Fatalf("nft policy-only ruleset = %s (%s), want warn", c.Status, c.Detail)
	}
}

func TestFirewallStorageRoleUsesNodeDeclaration(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv4OnlyDeclaration)
	writeHostNodeDeclaration(t, root, hostNodeIPv6Declaration)
	env := HostEnv{
		ConfigFile: filepath.Join(root, "control_plane", "hexchora.yaml"),
		lookPath:   fakeTools("ufw", "iptables", "ip6tables"),
		output: fakeCommands(map[string]string{
			commandKey("ufw", "status"):   "Status: inactive\n",
			commandKey("iptables", "-S"):  "-P INPUT DROP\n",
			commandKey("ip6tables", "-S"): "-P INPUT ACCEPT\n",
		}),
		uid: func() int { return 0 },
	}
	// 节点声明含 IPv6：Agent 监听双栈通配地址，IPv6 也必须具备过滤规则。
	c := checkByID(RunHostChecks(env, root, RoleStorage), "host.firewall")
	if c.Status != checkWarn || !strings.Contains(c.Detail, "no IPv6 firewall rules") {
		t.Fatalf("storage node IPv6 firewall = %s (%s), want warn for IPv6", c.Status, c.Detail)
	}
	env.output = fakeCommands(map[string]string{
		commandKey("ufw", "status"):   "Status: inactive\n",
		commandKey("iptables", "-S"):  "-P INPUT DROP\n",
		commandKey("ip6tables", "-S"): "-P INPUT DROP\n",
	})
	if c := checkByID(RunHostChecks(env, root, RoleStorage), "host.firewall"); c.Status != checkOK {
		t.Fatalf("storage node dual-stack firewall = %s (%s), want ok", c.Status, c.Detail)
	}
}

func TestFirewallAllRoleRequiresIPv4WhenNodeDeclarationIsMissing(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv6OnlyDeclaration)
	env := HostEnv{
		ConfigFile: filepath.Join(root, "control_plane", "hexchora.yaml"),
		lookPath:   fakeTools("ufw", "iptables", "ip6tables"),
		output: fakeCommands(map[string]string{
			commandKey("ufw", "status"):   "Status: inactive\n",
			commandKey("iptables", "-S"):  "-P INPUT ACCEPT\n",
			commandKey("ip6tables", "-S"): "-P INPUT DROP\n",
		}),
		uid: func() int { return 0 },
	}
	c := checkByID(RunHostChecks(env, root, RoleAll), "host.firewall")
	if c.Status != checkWarn || !strings.Contains(c.Detail, "no IPv4 firewall rules") {
		t.Fatalf("all role without node declaration = %s (%s), want IPv4 warn", c.Status, c.Detail)
	}
	env.output = fakeCommands(map[string]string{
		commandKey("ufw", "status"):   "Status: inactive\n",
		commandKey("iptables", "-S"):  "-P INPUT DROP\n",
		commandKey("ip6tables", "-S"): "-P INPUT DROP\n",
	})
	if c := checkByID(RunHostChecks(env, root, RoleAll), "host.firewall"); c.Status != checkOK {
		t.Fatalf("all role dual-stack firewall = %s (%s), want ok", c.Status, c.Detail)
	}
}

func TestFirewallStorageRoleIgnoresControlPlaneIPv6Declaration(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv6OnlyDeclaration)
	writeHostNodeDeclaration(t, root, hostNodeIPv4Declaration)
	env := HostEnv{
		ConfigFile: filepath.Join(root, "control_plane", "hexchora.yaml"),
		lookPath:   fakeTools("ufw", "iptables", "ip6tables"),
		output: fakeCommands(map[string]string{
			commandKey("ufw", "status"):   "Status: inactive\n",
			commandKey("iptables", "-S"):  "-P INPUT DROP\n",
			commandKey("ip6tables", "-S"): "-P INPUT ACCEPT\n",
		}),
		uid: func() int { return 0 },
	}
	c := checkByID(RunHostChecks(env, root, RoleStorage), "host.firewall")
	if c.Status != checkOK || !strings.Contains(c.Detail, "IPv4: filtering rules present") {
		t.Fatalf("storage role must use node declaration, got %s (%s)", c.Status, c.Detail)
	}
}

func TestIPv6ForwardingIsConditionalAndInterfaceAware(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv6OnlyDeclaration)
	writeHostDnsmasqConf(t, root, hostIPv6DnsmasqConf)
	outputs := map[string]string{
		commandKey("ss", "-H", "-lnt"):                       "",
		commandKey("ss", "-H", "-lnu"):                       "",
		commandKey("ip", "-o", "addr", "show", "dev", "br0"): "2: br0    inet6 fd00:80::2/64 scope global\n",
	}
	env := hostIPv6Env(root, []string{"ss", "ip", "ufw", "ip6tables"}, outputs)
	env.output = fakeCommands(map[string]string{
		commandKey("ss", "-H", "-lnt"):                       "",
		commandKey("ss", "-H", "-lnu"):                       "",
		commandKey("ufw", "status"):                          "Status: active\n",
		commandKey("ip6tables", "-S"):                        "-A INPUT -p ipv6-icmp -j ACCEPT\n",
		commandKey("ip", "-o", "addr", "show", "dev", "br0"): "2: br0    inet6 fd00:80::2/64 scope global\n",
	})
	writeHostSysctl(t, root, "net/ipv6/conf/all/forwarding", "0")
	writeHostSysctl(t, root, "net/ipv6/conf/br0/forwarding", "1")
	if c := checkByID(RunHostChecks(env, root, RoleControl), "host.ipv6-forwarding"); c.Status != checkOK {
		t.Fatalf("interface forwarding = %s (%s), want ok", c.Status, c.Detail)
	}
	writeHostSysctl(t, root, "net/ipv6/conf/br0/forwarding", "0")
	writeHostSysctl(t, root, "net/ipv6/conf/all/forwarding", "1")
	if c := checkByID(RunHostChecks(env, root, RoleControl), "host.ipv6-forwarding"); c.Status != checkOK {
		t.Fatalf("global forwarding = %s (%s), want ok", c.Status, c.Detail)
	}
	writeHostSysctl(t, root, "net/ipv6/conf/all/forwarding", "0")
	c := checkByID(RunHostChecks(env, root, RoleControl), "host.ipv6-forwarding")
	if c.Status != checkWarn || !strings.Contains(c.Detail, "disabled") {
		t.Fatalf("disabled forwarding = %s (%s), want warn", c.Status, c.Detail)
	}
	// IPv4-only 声明不产生 IPv6 转发检查（条件性检查）。
	root4 := t.TempDir()
	writeHostDeclaration(t, root4, hostIPv4OnlyDeclaration)
	env4 := hostIPv6Env(root4, []string{"ss"}, map[string]string{
		commandKey("ss", "-H", "-lnt"): "",
		commandKey("ss", "-H", "-lnu"): "",
	})
	if got := statusOf(RunHostChecks(env4, root4, RoleControl), "host.ipv6-forwarding"); got != "" {
		t.Fatalf("IPv4-only declaration produced ipv6-forwarding check: %s", got)
	}
}

func TestDeclaredIPv6AddressCheck(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv6OnlyDeclaration)
	writeHostDnsmasqConf(t, root, hostIPv6DnsmasqConf)
	writeHostSysctl(t, root, "net/ipv6/conf/all/forwarding", "1")
	outputs := map[string]string{
		commandKey("ss", "-H", "-lnt"):                       "",
		commandKey("ss", "-H", "-lnu"):                       "",
		commandKey("ufw", "status"):                          "Status: active\n",
		commandKey("ip6tables", "-S"):                        "-A INPUT -p ipv6-icmp -j ACCEPT\n",
		commandKey("ip", "-o", "addr", "show", "dev", "br0"): "2: br0    inet6 fd00:80::2/64 scope global\n",
	}
	env := hostIPv6Env(root, []string{"ss", "ip", "ufw", "ip6tables"}, outputs)
	if c := checkByID(RunHostChecks(env, root, RoleControl), "host.declared-addresses"); c.Status != checkOK {
		t.Fatalf("declared address present = %s (%s), want ok", c.Status, c.Detail)
	}
	outputs[commandKey("ip", "-o", "addr", "show", "dev", "br0")] = "2: br0    inet6 fd00:80::99/64 scope global\n"
	c := checkByID(RunHostChecks(env, root, RoleControl), "host.declared-addresses")
	if c.Status != checkFail || !strings.Contains(c.Detail, "fd00:80::2") {
		t.Fatalf("missing declared address = %s (%s), want fail", c.Status, c.Detail)
	}
	// 没有 ip 工具时降级为 warn。
	env.lookPath = fakeTools("ss", "ufw", "ip6tables")
	env.output = fakeCommands(map[string]string{
		commandKey("ss", "-H", "-lnt"): "",
		commandKey("ss", "-H", "-lnu"): "",
		commandKey("ufw", "status"):    "Status: active\n",
		commandKey("ip6tables", "-S"):  "-A INPUT -p ipv6-icmp -j ACCEPT\n",
	})
	if c := checkByID(RunHostChecks(env, root, RoleControl), "host.declared-addresses"); c.Status != checkWarn {
		t.Fatalf("missing ip tool = %s (%s), want warn", c.Status, c.Detail)
	}
}

func TestDnsmasqIPv6ConfigurationCheck(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv6OnlyDeclaration)
	writeHostDnsmasqConf(t, root, hostIPv6DnsmasqConf)
	env := hostIPv6Env(root, []string{"ss"}, map[string]string{
		commandKey("ss", "-H", "-lnt"): "",
		commandKey("ss", "-H", "-lnu"): "",
	})
	env.uid = func() int { return 1000 }
	if c := checkByID(RunHostChecks(env, root, RoleControl), "control.dnsmasq-ipv6"); c.Status != checkOK {
		t.Fatalf("IPv6 dnsmasq conf = %s (%s), want ok", c.Status, c.Detail)
	}
	writeHostDnsmasqConf(t, root, "interface=br0\ndhcp-range=::,static\nenable-tftp\ntftp-root=/var/tftp\n")
	c := checkByID(RunHostChecks(env, root, RoleControl), "control.dnsmasq-ipv6")
	if c.Status != checkFail || !strings.Contains(c.Detail, "enable-ra") || !strings.Contains(c.Detail, "option6:bootfile-url") {
		t.Fatalf("IPv4-only dnsmasq conf under IPv6 declaration = %s (%s), want fail naming missing features", c.Status, c.Detail)
	}
	writeHostDnsmasqConf(t, root, "interface=br0\nenable-ra\ndhcp-range=fd00:80::100,fd00:80::200,64,12h\n"+
		"dhcp-option=option6:dns-server,[fd00:80::1]\nenable-tftp\ntftp-root=/var/tftp\n")
	c = checkByID(RunHostChecks(env, root, RoleControl), "control.dnsmasq-ipv6")
	if c.Status != checkFail || !strings.Contains(c.Detail, "option6:bootfile-url") {
		t.Fatalf("DNS-only dnsmasq conf = %s (%s), want fail naming missing option6:bootfile-url", c.Status, c.Detail)
	}
	writeHostDnsmasqConf(t, root, strings.Replace(
		hostIPv6DnsmasqConf, "dhcp-option=option6:dns-server,[fd00:80::1]\n", "", 1))
	c = checkByID(RunHostChecks(env, root, RoleControl), "control.dnsmasq-ipv6")
	if c.Status != checkFail || !strings.Contains(c.Detail, "option6:dns-server") {
		t.Fatalf("missing DHCPv6 DNS option = %s (%s), want fail naming option6:dns-server", c.Status, c.Detail)
	}
	writeHostDnsmasqConf(t, root, "# enable-ra\n# dhcp-range=fd00:80::100,fd00:80::200,64,12h\n"+
		"# dhcp-option=option6:dns-server,[fd00:80::1]\n# dhcp-option=option6:bootfile-url,tftp://[fd00:80::2]/snponly.efi\n"+
		"# enable-tftp\n# tftp-root=/var/tftp\n")
	c = checkByID(RunHostChecks(env, root, RoleControl), "control.dnsmasq-ipv6")
	if c.Status != checkFail || !strings.Contains(c.Detail, "enable-ra") || !strings.Contains(c.Detail, "TFTP") {
		t.Fatalf("comment-only dnsmasq conf = %s (%s), want fail", c.Status, c.Detail)
	}
	writeHostDnsmasqConf(t, root, hostIPv6DnsmasqConf)
	if err := os.Remove(filepath.Join(root, "dnsmasq", "dnsmasq.conf")); err != nil {
		t.Fatal(err)
	}
	if c := checkByID(RunHostChecks(env, root, RoleControl), "control.dnsmasq-ipv6"); c.Status != checkSkip {
		t.Fatalf("unrendered dnsmasq conf = %s (%s), want skip", c.Status, c.Detail)
	}
}

func TestDnsmasqIPv6CheckUsesStateRootPath(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv6OnlyDeclaration)
	state := filepath.Join(root, "state")
	writeHostDnsmasqAt(t, filepath.Join(state, "control-plane", "dnsmasq", "dnsmasq.conf"), hostIPv6DnsmasqConf)
	env := hostIPv6Env(root, []string{"ss"}, map[string]string{
		commandKey("ss", "-H", "-lnt"): "",
		commandKey("ss", "-H", "-lnu"): "",
	})
	env.ControlStateDir = filepath.Join(state, "control-plane", "state")
	env.StateRoot = state
	env.uid = func() int { return 1000 }
	if c := checkByID(RunHostChecks(env, root, RoleControl), "control.dnsmasq-ipv6"); c.Status != checkOK {
		t.Fatalf("new layout dnsmasq conf = %s (%s), want ok", c.Status, c.Detail)
	}
}

func TestHostCheckIPv6OnlyManagementEnvironment(t *testing.T) {
	root := t.TempDir()
	writeHostDeclaration(t, root, hostIPv6OnlyDeclaration)
	writeHostDnsmasqConf(t, root, hostIPv6DnsmasqConf)
	writeHostSysctl(t, root, "net/ipv6/conf/all/forwarding", "1")
	tcp := "LISTEN 0 128 [::]:80 [::]:*\n" +
		"LISTEN 0 128 [::]:443 [::]:*\n" +
		"LISTEN 0 128 [::]:4443 [::]:*\n" +
		"LISTEN 0 128 [::1]:3306 [::1]:*\n"
	udp := "UNCONN 0 0 [::]:53 [::]:*\n" +
		"UNCONN 0 0 [::]:547 [::]:*\n" +
		"UNCONN 0 0 [::]:69 [::]:*\n"
	env := hostIPv6Env(root, []string{"ss", "ip", "ufw", "ip6tables"}, nil)
	env.output = fakeCommands(map[string]string{
		commandKey("ss", "-H", "-lnt"):                       tcp,
		commandKey("ss", "-H", "-lnu"):                       udp,
		commandKey("ufw", "status"):                          "Status: inactive\n",
		commandKey("ip6tables", "-S"):                        "-P INPUT DROP\n-A INPUT -i lo -j ACCEPT\n-A INPUT -p ipv6-icmp -j ACCEPT\n",
		commandKey("ip", "-o", "addr", "show", "dev", "br0"): "2: br0    inet6 fd00:80::2/64 scope global\n",
	})
	report := RunHostChecks(env, root, RoleControl)
	for id, want := range map[string]CheckStatus{
		"host.listeners":          checkOK,
		"host.firewall":           checkOK,
		"host.declared-addresses": checkOK,
		"host.ipv6-forwarding":    checkOK,
		"control.dnsmasq-ipv6":    checkOK,
	} {
		if got := statusOf(report, id); got != want {
			c := checkByID(report, id)
			t.Errorf("%s = %s (%s), want %s", id, got, c.Detail, want)
		}
	}
	if report.Summary.Fail != 0 {
		t.Fatalf("IPv6-only control host has failures: %+v checks=%+v", report.Summary, report.Checks)
	}
}

func checkByID(report HostReport, id string) HostCheck {
	for _, c := range report.Checks {
		if c.ID == id {
			return c
		}
	}
	return HostCheck{}
}
