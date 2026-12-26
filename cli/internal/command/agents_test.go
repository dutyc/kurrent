package command

import (
	"strings"
	"testing"
)

func TestAgentsAddAcceptsIPv6BaseURLAndStoragerIP(t *testing.T) {
	isolateCLI(t)
	stub := newAPIStub(t, 201, `{"id":"0123456789ab"}`)
	code, _, stderr := captureCLI(t, func() {
		agentsAdd([]string{"0123456789ab",
			"--base-url", "https://[fd00:80::10]:4840",
			"--storager-ip", "fd00:80::10"})
	})
	if code != 0 {
		t.Fatalf("code=%d stderr=%s", code, stderr)
	}
	calls := stub.Calls()
	if len(calls) != 1 {
		t.Fatalf("API calls = %+v", calls)
	}
	body := decodeBody(t, calls[0])
	if body["base_url"] != "https://[fd00:80::10]:4840" || body["storager_ip"] != "fd00:80::10" {
		t.Fatalf("request body = %v", body)
	}
}

func TestAgentsAddRejectsBadURLAndStoragerIP(t *testing.T) {
	for _, tc := range []struct {
		name string
		args []string
		want string
	}{
		{
			name: "unbracketed IPv6 base URL",
			args: []string{"0123456789ab", "--base-url", "https://fd00:80::10:4840"},
			want: "bracket",
		},
		{
			name: "IPv4-mapped IPv6 base URL",
			args: []string{"0123456789ab", "--base-url", "https://[::ffff:192.0.2.10]:4840"},
			want: "IPv4-mapped",
		},
		{
			name: "zone id in base URL",
			args: []string{"0123456789ab", "--base-url", "https://[fe80::10%25eth0]:4840"},
			want: "zone id",
		},
		{
			name: "IPv4-mapped storager IP",
			args: []string{"0123456789ab", "--base-url", "https://[fd00:80::10]:4840",
				"--storager-ip", "::ffff:192.168.1.10"},
			want: "IPv4-mapped",
		},
		{
			name: "reserved storager IP",
			args: []string{"0123456789ab", "--base-url", "https://[fd00:80::10]:4840",
				"--storager-ip", "fe80::10"},
			want: "link-local",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			isolateCLI(t)
			stub := newAPIStub(t, 201, `{"id":"0123456789ab"}`)
			code, _, stderr := captureCLI(t, func() { agentsAdd(tc.args) })
			if code != 2 || !strings.Contains(stderr, tc.want) {
				t.Fatalf("code=%d stderr=%s, want code=2 containing %q", code, stderr, tc.want)
			}
			if stub.HitCount() != 0 {
				t.Fatalf("invalid input reached API: %+v", stub.Calls())
			}
		})
	}
}
