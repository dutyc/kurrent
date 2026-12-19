// 编排清单静态断言：项目名固定、运行时状态挂载源只来自状态根环境变量、
// 旧仓库内相对状态路径不再出现。
package deploy

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"gopkg.in/yaml.v3"
)

type composeDoc struct {
	Name     string `yaml:"name"`
	Services map[string]struct {
		Environment []string `yaml:"environment"`
		Volumes     []string `yaml:"volumes"`
	} `yaml:"services"`
}

func readCompose(t *testing.T, path string) composeDoc {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var doc composeDoc
	if err := yaml.Unmarshal(data, &doc); err != nil {
		t.Fatalf("parse %s: %v", path, err)
	}
	return doc
}

// splitVolume 按顶层冒号切分挂载三元组；${VAR:?...} 内的冒号不算分隔符。
func splitVolume(volume string) []string {
	var parts []string
	depth, start := 0, 0
	for i, r := range volume {
		switch r {
		case '{':
			depth++
		case '}':
			if depth > 0 {
				depth--
			}
		case ':':
			if depth == 0 {
				parts = append(parts, volume[start:i])
				start = i + 1
			}
		}
	}
	return append(parts, volume[start:])
}

func volumeSource(volume string) string {
	return splitVolume(volume)[0]
}

var legacyStateSources = []string{
	"./control_plane/state",
	"./control_plane/config",
	"./dnsmasq",
	"../state",
	"../bootstrap",
	"../agent/logs",
	"../../control_plane/state/certs",
	"./lio/etc/target",
}

func TestRootComposePinsProjectAndStateRoot(t *testing.T) {
	doc := readCompose(t, filepath.Join("..", "..", "..", "docker-compose.yml"))
	if doc.Name != DefaultComposeProject {
		t.Fatalf("name = %q, want %q", doc.Name, DefaultComposeProject)
	}
	var stateMounts int
	for service, svc := range doc.Services {
		for _, volume := range svc.Volumes {
			source := volumeSource(volume)
			for _, legacy := range legacyStateSources {
				if source == legacy || strings.HasPrefix(source, legacy+"/") {
					t.Errorf("%s still mounts legacy in-repository state: %s", service, volume)
				}
			}
			if strings.Contains(source, "KURRENT_STATE_DIR") || strings.Contains(source, "KURRENT_NODE_STATE_DIR") || strings.Contains(source, "KURRENT_CP_CA_FILE") {
				stateMounts++
			}
			if strings.Contains(volume, "/app/state") || strings.Contains(volume, "/app/bootstrap") || strings.Contains(volume, "/app/dnsmasq") {
				if !strings.Contains(source, "${KURRENT_STATE_DIR") {
					t.Errorf("%s state mount is not sourced from KURRENT_STATE_DIR: %s", service, volume)
				}
			}
			if strings.Contains(volume, "/etc/kurrent/kurrent.yaml") && !strings.Contains(source, "${KURRENT_CONFIG_FILE") {
				t.Errorf("%s declaration mount is not sourced from KURRENT_CONFIG_FILE: %s", service, volume)
			}
		}
	}
	if stateMounts == 0 {
		t.Fatal("no state-root mounts found in the root compose file")
	}
}

func TestControlPlaneMountsMasterKeyReadOnly(t *testing.T) {
	doc := readCompose(t, filepath.Join("..", "..", "..", "docker-compose.yml"))
	control, ok := doc.Services["kurrent-control-plane"]
	if !ok {
		t.Fatal("kurrent-control-plane service is missing")
	}
	foundEnv := false
	for _, entry := range control.Environment {
		if entry == "KURRENT_CP_CA_MASTER_KEY_FILE=/run/secrets/ca-master.key" {
			foundEnv = true
		}
	}
	if !foundEnv {
		t.Fatalf("control-plane environment does not point at /run/secrets/ca-master.key: %v", control.Environment)
	}
	foundMount := false
	for _, volume := range control.Volumes {
		parts := splitVolume(volume)
		if len(parts) == 3 && parts[0] == "${KURRENT_CA_MASTER_KEY_FILE:?run kurrent init to provide the CA master key}" &&
			parts[1] == "/run/secrets/ca-master.key" && parts[2] == "ro" {
			foundMount = true
		}
	}
	if !foundMount {
		t.Fatalf("control-plane does not mount KURRENT_CA_MASTER_KEY_FILE read-only: %v", control.Volumes)
	}
	for service, svc := range doc.Services {
		if service == "kurrent-control-plane" {
			continue
		}
		for _, volume := range svc.Volumes {
			if strings.Contains(volume, "ca-master.key") {
				t.Errorf("%s must not mount the CA master key: %s", service, volume)
			}
		}
	}
}

func TestStorageComposePinsProjectAndNodeState(t *testing.T) {
	for _, file := range []string{
		filepath.Join("..", "..", "..", "storager", "nvmeof", "docker-compose.yml"),
		filepath.Join("..", "..", "..", "storager", "iscsi", "docker-compose.yml"),
	} {
		doc := readCompose(t, file)
		if doc.Name != DefaultStorageProject {
			t.Errorf("%s: name = %q, want %q", file, doc.Name, DefaultStorageProject)
		}
		destinations := map[string]string{}
		for service, svc := range doc.Services {
			for _, volume := range svc.Volumes {
				source := volumeSource(volume)
				parts := splitVolume(volume)
				if len(parts) >= 2 {
					destinations[parts[1]] = source
				}
				for _, legacy := range legacyStateSources {
					if source == legacy || strings.HasPrefix(source, legacy+"/") {
						t.Errorf("%s: %s still mounts legacy state: %s", service, service, volume)
					}
				}
			}
		}
		for _, dest := range []string{"/etc/kurrent/state", "/etc/kurrent/bootstrap", "/etc/kurrent/pki", "/etc/kurrent/cp-ca.crt", "/var/log/kurrent"} {
			source, ok := destinations[dest]
			if !ok {
				t.Errorf("%s: missing mount for %s", file, dest)
				continue
			}
			if dest == "/etc/kurrent/cp-ca.crt" {
				if !strings.Contains(source, "${KURRENT_CP_CA_FILE") {
					t.Errorf("%s: %s is not sourced from KURRENT_CP_CA_FILE: %s", file, dest, source)
				}
				continue
			}
			if !strings.Contains(source, "${KURRENT_NODE_STATE_DIR") {
				t.Errorf("%s: %s is not sourced from KURRENT_NODE_STATE_DIR: %s", file, dest, source)
			}
		}
		if strings.Contains(file, "iscsi") {
			source, ok := destinations["/etc/rtslib-fb-target/saveconfig.json"]
			if !ok {
				t.Errorf("%s: missing mount for /etc/rtslib-fb-target/saveconfig.json", file)
			} else if !strings.Contains(source, "${KURRENT_NODE_STATE_DIR") ||
				!strings.HasSuffix(source, "/lio-target/saveconfig.json") {
				t.Errorf("%s: /etc/rtslib-fb-target/saveconfig.json is not sourced from the node state root: %s", file, source)
			}
			if _, ok := destinations["/etc/rtslib-fb-target"]; ok {
				t.Errorf("%s: /etc/rtslib-fb-target directory must not be mounted", file)
			}
		}
	}
}
