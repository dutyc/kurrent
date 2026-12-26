package command

import (
	"strings"
	"testing"
)

func TestAgentsNvmeofShowAndLifecycle(t *testing.T) {
	isolateCLI(t)
	stub := newAPIStub(t, 200, `{"operation_id":"op-1","status":"ok","error":"","steps":[],"resource":{"kind":"volume","id":"data.img","state":"synced"}}`)
	code, stdout, stderr := captureCLI(t, func() {
		cmdAgentsNvmeof([]string{"volumes", "create", "a1b2c3d4e5f6", "--name", "data.img", "--size", "10G"})
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	calls := stub.Calls()
	if len(calls) != 1 || calls[0].Method != "POST" || calls[0].Path != "/agents/a1b2c3d4e5f6/nvmeof/volumes" {
		t.Fatalf("API calls = %+v", calls)
	}
	body := decodeBody(t, calls[0])
	if body["name"] != "data.img" || body["size"] != "10G" || body["master"] != "" {
		t.Fatalf("request body = %v", body)
	}
	if !strings.Contains(stdout, "operation op-1: ok") {
		t.Fatalf("stdout = %q", stdout)
	}
}

func TestAgentsNvmeofStatusFailureExitsOne(t *testing.T) {
	isolateCLI(t)
	newAPIStub(t, 200, `{"operation_id":"op-2","status":"failed","error":"node offline","steps":[]}`)
	code, stdout, stderr := captureCLI(t, func() {
		cmdAgentsNvmeof([]string{"retry", "a1b2c3d4e5f6"})
	})
	if code != 1 {
		t.Fatalf("code=%d want 1 (stderr=%s)", code, stderr)
	}
	if !strings.Contains(stdout, "operation op-2: failed") || !strings.Contains(stderr, "node offline") {
		t.Fatalf("stdout=%q stderr=%q", stdout, stderr)
	}
}

func TestAgentsNvmeofHostSecretNeverOnCommandLine(t *testing.T) {
	isolateCLI(t)
	stub := newAPIStub(t, 201, `{"status":"ok","operation_id":"op-3"}`)
	code, _, stderr := captureCLI(t, func() {
		cmdAgentsNvmeof([]string{"hosts", "create", "a1b2c3d4e5f6",
			"--hostnqn", "nqn.2026-07.com.test:host.client", "--secret", "DHHC-1:01:x"})
	})
	if code != 2 || !strings.Contains(stderr, "does not accept plaintext") {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	if stub.HitCount() != 0 {
		t.Fatalf("usage error triggered an API call: %+v", stub.Calls())
	}
}

func TestAgentsNvmeofHostGenerateDoesNotEchoSecret(t *testing.T) {
	isolateCLI(t)
	stub := newAPIStub(t, 201, `{"status":"ok","operation_id":"op-4"}`)
	code, stdout, stderr := captureCLI(t, func() {
		cmdAgentsNvmeof([]string{"hosts", "create", "a1b2c3d4e5f6",
			"--hostnqn", "nqn.2026-07.com.test:host.client", "--generate"})
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	calls := stub.Calls()
	if len(calls) != 1 {
		t.Fatalf("API calls = %+v", calls)
	}
	body := decodeBody(t, calls[0])
	if body["generate_secret"] != true {
		t.Fatalf("create --generate must ask the control plane to generate: %v", body)
	}
	if _, ok := body["secret"]; ok {
		t.Fatalf("create --generate must not send a client secret: %v", body)
	}
	if strings.Contains(stdout, "DHHC-1") || strings.Contains(stderr, "DHHC-1") {
		t.Fatalf("create --generate echoed a secret: stdout=%q stderr=%q", stdout, stderr)
	}
}

func TestAgentsNvmeofHostGenerateRejectsWorkerCredentialSource(t *testing.T) {
	isolateCLI(t)
	stub := newAPIStub(t, 201, `{"status":"ok"}`)
	code, _, stderr := captureCLI(t, func() {
		cmdAgentsNvmeof([]string{"hosts", "create", "a1b2c3d4e5f6",
			"--hostnqn", "nqn.2026-07.com.test:host.client",
			"--credential-source", "worker:0a1b2c3d4e5f", "--generate"})
	})
	if code != 2 {
		t.Fatalf("code=%d want 2 (stderr=%s)", code, stderr)
	}
	if !strings.Contains(stderr, "--credential-source local") {
		t.Fatalf("stderr = %q", stderr)
	}
	if stub.HitCount() != 0 {
		t.Fatalf("usage error triggered an API call: %+v", stub.Calls())
	}
}

func TestAgentsNvmeofHostSetCredentialGenerateUsesGenerateEndpoint(t *testing.T) {
	isolateCLI(t)
	stub := newAPIStub(t, 200, `{"status":"ok","operation_id":"op-5"}`)
	code, _, stderr := captureCLI(t, func() {
		cmdAgentsNvmeof([]string{"hosts", "set-credential", "a1b2c3d4e5f6",
			"nqn.2026-07.com.test:host.client", "--generate"})
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	calls := stub.Calls()
	if len(calls) != 1 {
		t.Fatalf("API calls = %+v", calls)
	}
	want := "/agents/a1b2c3d4e5f6/nvmeof/hosts/nqn.2026-07.com.test:host.client/credential/generate"
	if calls[0].Method != "POST" || calls[0].Path != want {
		t.Fatalf("want POST %s, got %s %s", want, calls[0].Method, calls[0].Path)
	}
	if len(calls[0].Body) != 0 {
		t.Fatalf("generate request must have no body, got %s", calls[0].Body)
	}
}

func TestAgentsNvmeofAdoptHostRejectsGenerate(t *testing.T) {
	isolateCLI(t)
	stub := newAPIStub(t, 201, `{"status":"ok","operation_id":"op-adopt"}`)
	code, _, stderr := captureCLI(t, func() {
		cmdAgentsNvmeof([]string{"adopt", "a1b2c3d4e5f6", "host",
			"nqn.2026-07.com.test:host.client", "--generate"})
	})
	if code != 2 {
		t.Fatalf("code=%d want 2 (stderr=%s)", code, stderr)
	}
	if stub.HitCount() != 0 {
		t.Fatalf("adopt --generate triggered an API call: %+v", stub.Calls())
	}
}

func TestAgentsNvmeofHelpLeavesResolve(t *testing.T) {
	for _, topic := range [][]string{
		{"agents", "nvmeof", "show"},
		{"agents", "nvmeof", "volumes", "create"},
		{"agents", "nvmeof", "hosts", "set-credential"},
		{"agents", "nvmeof", "operations"},
	} {
		code, stdout, stderr := captureCLI(t, func() { helpCommand(topic) })
		if code != 0 || !strings.Contains(stdout, "Usage:") || stderr != "" {
			t.Fatalf("%v: code=%d stdout=%q stderr=%q", topic, code, stdout, stderr)
		}
	}
	isolateCLI(t)
	code, stdout, stderr := captureCLI(t, func() {
		cmdAgentsNvmeof([]string{"volumes", "help", "create"})
	})
	if code != 0 || !strings.Contains(stdout, "Usage:") || stderr != "" {
		t.Fatalf("group help leaf: code=%d stdout=%q stderr=%q", code, stdout, stderr)
	}
}

func TestAgentsNvmeofPortAddressFamilyMatchesBackend(t *testing.T) {
	// 正向：IPv6 字面量与端口通配地址在同一地址族下接受。
	for _, tc := range []struct{ adrfam, traddr string }{
		{"ipv6", "fd00:80::10"},
		{"ipv6", "::"},
		{"ipv4", "192.168.1.10"},
		{"ipv4", "0.0.0.0"},
	} {
		isolateCLI(t)
		stub := newAPIStub(t, 201, `{"status":"ok","operation_id":"op-port"}`)
		code, _, stderr := captureCLI(t, func() {
			cmdAgentsNvmeof([]string{"ports", "create", "a1b2c3d4e5f6",
				"--port-id", "3", "--trsvcid", "4431", "--adrfam", tc.adrfam, "--traddr", tc.traddr})
		})
		if code != 0 {
			t.Fatalf("%s traddr %q should be accepted: code=%d stderr=%s", tc.adrfam, tc.traddr, code, stderr)
		}
		if stub.HitCount() != 1 {
			t.Fatalf("API calls = %+v", stub.Calls())
		}
	}

	// 负面：IPv4-mapped IPv6、zone id 与地址族不匹配都必须在 CLI 侧拒绝。
	for _, tc := range []struct {
		adrfam, traddr, want string
	}{
		{"ipv6", "::ffff:192.0.2.1", "IPv4-mapped"},
		{"ipv4", "::ffff:192.0.2.1", "IPv4-mapped"},
		{"ipv6", "fe80::1%eth0", "zone id"},
		{"ipv4", "fe80::1%eth0", "zone id"},
		{"ipv4", "::1", "not a valid ipv4 address"},
		{"ipv6", "192.168.1.10", "not a valid ipv6 address"},
	} {
		isolateCLI(t)
		stub := newAPIStub(t, 201, `{"status":"ok","operation_id":"op-port"}`)
		code, _, stderr := captureCLI(t, func() {
			cmdAgentsNvmeof([]string{"ports", "create", "a1b2c3d4e5f6",
				"--port-id", "3", "--trsvcid", "4431", "--adrfam", tc.adrfam, "--traddr", tc.traddr})
		})
		if code != 2 || !strings.Contains(stderr, tc.want) {
			t.Fatalf("%s traddr %q: code=%d stderr=%s, want code=2 containing %q", tc.adrfam, tc.traddr, code, stderr, tc.want)
		}
		if stub.HitCount() != 0 {
			t.Fatalf("invalid request reached API: %+v", stub.Calls())
		}
	}
}

func TestAgentsNvmeofUsageValidationHasNoSideEffects(t *testing.T) {
	cases := [][]string{
		{"volumes", "create", "a1b2c3d4e5f6", "--name", "data.img"},
		{"volumes", "create", "a1b2c3d4e5f6", "--name", "data.img", "--size", "1G", "--master", "m"},
		{"ports", "create", "a1b2c3d4e5f6", "--port-id", "2", "--trsvcid", "4431", "--adrfam", "bad"},
		{"ports", "create", "a1b2c3d4e5f6", "--port-id", "2", "--trsvcid", "4431", "--adrfam", "ipv4", "--traddr", "::1"},
	}
	for _, args := range cases {
		isolateCLI(t)
		stub := newAPIStub(t, 201, `{"status":"ok","operation_id":"op"}`)
		code, _, stderr := captureCLI(t, func() { cmdAgentsNvmeof(args) })
		if code != 2 || stderr == "" {
			t.Fatalf("%v: code=%d stderr=%q", args, code, stderr)
		}
		if stub.HitCount() != 0 {
			t.Fatalf("%v triggered API call: %+v", args, stub.Calls())
		}
	}
}
