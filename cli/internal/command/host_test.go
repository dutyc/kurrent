package command

import (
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
