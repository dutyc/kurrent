// devices 子命令：set-mac 请求构造与用法错误零副作用。
package command

import (
	"strings"
	"testing"
)

func TestDevicesSetMac(t *testing.T) {
	isolateCLI(t)
	stub := newAPIStub(t, 200, `{"mac":"00:11:22:33:44:66","state":"pooled","identity":null}`)
	code, stdout, stderr := captureCLI(t, func() {
		devicesSetMac([]string{"00:11:22:33:44:55", "00:11:22:33:44:66"})
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	calls := stub.Calls()
	if len(calls) != 1 || calls[0].Method != "PUT" ||
		!strings.HasSuffix(calls[0].Path, "/devices/00:11:22:33:44:55/mac") {
		t.Fatalf("API calls = %+v", calls)
	}
	if body := decodeBody(t, calls[0]); body["mac"] != "00:11:22:33:44:66" {
		t.Fatalf("request body = %v", body)
	}
	if !strings.Contains(stdout, "device MAC changed to 00:11:22:33:44:66") {
		t.Fatalf("stdout = %s", stdout)
	}
}

func TestDevicesSetMacSameMACNoAPI(t *testing.T) {
	isolateCLI(t)
	stub := newAPIStub(t, 200, `{}`)
	code, _, stderr := captureCLI(t, func() {
		devicesSetMac([]string{"00:11:22:33:44:55", "00:11:22:33:44:55"})
	})
	if code != 2 || !strings.Contains(stderr, "must differ") {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	if stub.HitCount() != 0 {
		t.Fatalf("usage error must not call the API: %+v", stub.Calls())
	}
}

func TestDevicesSetMacMissingArgsNoAPI(t *testing.T) {
	isolateCLI(t)
	stub := newAPIStub(t, 200, `{}`)
	code, _, _ := captureCLI(t, func() {
		devicesSetMac([]string{"00:11:22:33:44:55"})
	})
	if code != 2 {
		t.Fatalf("code=%d, want usage error", code)
	}
	if stub.HitCount() != 0 {
		t.Fatalf("usage error must not call the API: %+v", stub.Calls())
	}
}

func TestDevicesHelp(t *testing.T) {
	code, stdout, _ := captureCLI(t, func() {
		helpCommand([]string{"devices", "set-mac"})
	})
	if code != 0 || !strings.Contains(stdout, "hexchora devices set-mac <old> <new>") {
		t.Fatalf("code=%d stdout=%s", code, stdout)
	}
}
