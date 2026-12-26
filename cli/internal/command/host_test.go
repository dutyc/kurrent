package command

import (
	"errors"
	"kurrent/cli/internal/deploy"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestBuildHostCheckEnvWithoutStateRootSkipsDeploymentChecks(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("requires non-root default state-root behavior")
	}
	t.Setenv("KURRENT_STATE_DIR", "")
	t.Setenv("KURRENT_DEPLOYMENT_FILE", "")
	root := t.TempDir()
	env := buildHostCheckEnv(root, "")
	if env.DeploymentChecked {
		t.Fatalf("deployment checks should be skipped without a state root: %+v", env)
	}
}

func TestBuildHostCheckEnvWithExplicitStateRootReportsMissingRecord(t *testing.T) {
	t.Setenv("KURRENT_STATE_DIR", "")
	t.Setenv("KURRENT_DEPLOYMENT_FILE", "")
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
	t.Setenv("KURRENT_CONFIG_FILE", "")
	t.Setenv("KURRENT_STATE_DIR", "")
	q := deploy.DeployQuery{RepoRoot: root, StateDir: deploy.DefaultStateRoot}
	got := hostCheckConfigFile(q, nil, nil, root, "")
	want := filepath.Join(root, "control_plane", "kurrent.yaml")
	if got != want {
		t.Fatalf("legacy config = %q, want %q", got, want)
	}
	override := filepath.Join(t.TempDir(), "custom.yaml")
	t.Setenv("KURRENT_CONFIG_FILE", override)
	got = hostCheckConfigFile(q, nil, nil, root, "")
	if got != override {
		t.Fatalf("legacy config override = %q, want %q", got, override)
	}
	for _, tc := range []struct {
		name     string
		qerr     error
		stateErr error
	}{
		{name: "deployment query error", qerr: errors.New("broken deployment record")},
		{name: "state root error", stateErr: errors.New("state root unavailable")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("KURRENT_CONFIG_FILE", "")
			if got := hostCheckConfigFile(q, tc.qerr, tc.stateErr, root, ""); got != want {
				t.Fatalf("fallback config = %q, want %q", got, want)
			}
			t.Setenv("KURRENT_CONFIG_FILE", override)
			if got := hostCheckConfigFile(q, tc.qerr, tc.stateErr, root, ""); got != override {
				t.Fatalf("override config = %q, want %q", got, override)
			}
		})
	}
}

func TestHostCheckConfigFileDeploymentUsesQueryConfig(t *testing.T) {
	root := t.TempDir()
	t.Setenv("KURRENT_CONFIG_FILE", "")
	t.Setenv("KURRENT_STATE_DIR", "")
	q := deploy.DeployQuery{
		RepoRoot: root,
		StateDir: deploy.DefaultStateRoot,
		Record:   &deploy.DeploymentRecord{StateDir: deploy.DefaultStateRoot},
	}
	got := hostCheckConfigFile(q, nil, nil, root, "")
	want := filepath.Join(deploy.SystemConfigDir, "kurrent.yaml")
	if got != want {
		t.Fatalf("system deployment config = %q, want %q", got, want)
	}
	override := filepath.Join(t.TempDir(), "custom.yaml")
	t.Setenv("KURRENT_CONFIG_FILE", override)
	got = hostCheckConfigFile(q, nil, nil, root, "")
	if got != override {
		t.Fatalf("system deployment config override = %q, want %q", got, override)
	}
}
