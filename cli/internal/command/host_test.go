package command

import (
	"errors"
	"hexchora/cli/internal/deploy"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestBuildHostCheckEnvWithoutStateRootSkipsDeploymentChecks(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("requires non-root default state-root behavior")
	}
	t.Setenv("HEXCHORA_STATE_DIR", "")
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	root := t.TempDir()
	env := buildHostCheckEnv(root, "")
	if env.DeploymentChecked {
		t.Fatalf("deployment checks should be skipped without a state root: %+v", env)
	}
}

func TestBuildHostCheckEnvWithExplicitStateRootReportsMissingRecord(t *testing.T) {
	t.Setenv("HEXCHORA_STATE_DIR", "")
	t.Setenv("HEXCHORA_DEPLOYMENT_FILE", "")
	root := t.TempDir()
	for _, dir := range []string{"control_plane", "storager"} {
		if err := os.MkdirAll(filepath.Join(root, dir), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	state := t.TempDir()
	env := buildHostCheckEnv(root, state)
	if !env.DeploymentChecked || env.DeploymentErr != "" || env.Deployment != nil {
		t.Fatalf("unexpected deployment env: %+v", env)
	}
	if !strings.HasPrefix(env.ControlStateDir, state) {
		t.Fatalf("ControlStateDir = %q, want under %q", env.ControlStateDir, state)
	}
}

func TestHostCheckConfigFileLegacyUsesRepoConfigAndOverride(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HEXCHORA_CONFIG_FILE", "")
	t.Setenv("HEXCHORA_STATE_DIR", "")
	userState := filepath.Join(root, ".local", "state", "hexchora")
	q := deploy.DeployQuery{RepoRoot: root, StateDir: userState}
	got := hostCheckConfigFile(q, nil, nil, userState, root, "")
	want := filepath.Join(root, "control_plane", "hexchora.yaml")
	if got != want {
		t.Fatalf("legacy config = %q, want %q", got, want)
	}
	override := filepath.Join(t.TempDir(), "custom.yaml")
	t.Setenv("HEXCHORA_CONFIG_FILE", override)
	got = hostCheckConfigFile(q, nil, nil, userState, root, "")
	if got != override {
		t.Fatalf("legacy config override = %q, want %q", got, override)
	}
	for _, tc := range []struct {
		name     string
		qerr     error
		stateErr error
		state    string
	}{
		{name: "deployment query error", qerr: errors.New("broken deployment record"), state: userState},
		{name: "state root error", stateErr: errors.New("state root unavailable")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("HEXCHORA_CONFIG_FILE", "")
			if got := hostCheckConfigFile(q, tc.qerr, tc.stateErr, tc.state, root, ""); got != want {
				t.Fatalf("fallback config = %q, want %q", got, want)
			}
			t.Setenv("HEXCHORA_CONFIG_FILE", override)
			if got := hostCheckConfigFile(q, tc.qerr, tc.stateErr, tc.state, root, ""); got != override {
				t.Fatalf("override config = %q, want %q", got, override)
			}
		})
	}
}

func TestHostCheckConfigFileSystemFallbackUsesEtcHexchora(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HEXCHORA_CONFIG_FILE", "")
	t.Setenv("HEXCHORA_STATE_DIR", "")
	q := deploy.DeployQuery{RepoRoot: root, StateDir: deploy.DefaultStateRoot}
	want := filepath.Join(deploy.SystemConfigDir, "hexchora.yaml")
	// 无记录、记录损坏或状态根不可解析：只要状态根落在系统默认位置，就读取系统声明。
	cases := []struct {
		name     string
		qerr     error
		stateErr error
		state    string
	}{
		{name: "no deployment record", state: deploy.DefaultStateRoot},
		{name: "deployment query error", qerr: errors.New("broken deployment record"), state: deploy.DefaultStateRoot},
		{name: "explicit system state root", state: deploy.DefaultStateRoot},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := hostCheckConfigFile(q, tc.qerr, tc.stateErr, tc.state, root, ""); got != want {
				t.Fatalf("system fallback config = %q, want %q", got, want)
			}
		})
	}
}

func TestHostCheckConfigFileDeploymentUsesQueryConfig(t *testing.T) {
	root := t.TempDir()
	t.Setenv("HEXCHORA_CONFIG_FILE", "")
	t.Setenv("HEXCHORA_STATE_DIR", "")
	q := deploy.DeployQuery{
		RepoRoot: root,
		StateDir: deploy.DefaultStateRoot,
		Record:   &deploy.DeploymentRecord{StateDir: deploy.DefaultStateRoot},
	}
	got := hostCheckConfigFile(q, nil, nil, deploy.DefaultStateRoot, root, "")
	want := filepath.Join(deploy.SystemConfigDir, "hexchora.yaml")
	if got != want {
		t.Fatalf("system deployment config = %q, want %q", got, want)
	}
	override := filepath.Join(t.TempDir(), "custom.yaml")
	t.Setenv("HEXCHORA_CONFIG_FILE", override)
	got = hostCheckConfigFile(q, nil, nil, deploy.DefaultStateRoot, root, "")
	if got != override {
		t.Fatalf("system deployment config override = %q, want %q", got, override)
	}
}
