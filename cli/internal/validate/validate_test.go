package validate

import (
	"strings"
	"testing"
)

func TestNormalizeCpURL(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{"plain", "https://cp.example.com", "https://cp.example.com"},
		{"trailing slash", "https://cp.example.com/", "https://cp.example.com"},
		{"api root suffix", "https://cp.example.com/api/cp", "https://cp.example.com"},
		{"api root with slash", "https://cp.example.com/api/cp/", "https://cp.example.com"},
		{"proxy prefix kept", "https://cp.example.com/proxy/api/cp", "https://cp.example.com/proxy"},
		{"port kept", "https://cp.example.com:8443/api/cp", "https://cp.example.com:8443"},
		{"api cp as path segment", "https://cp.example.com/api/cpx", "https://cp.example.com/api/cpx"},
		{"IPv6 literal", "https://[fd00:80::2]", "https://[fd00:80::2]"},
		{"IPv6 literal with port", "https://[fd00:80::2]:8443", "https://[fd00:80::2]:8443"},
		{"IPv6 api root", "https://[fd00:80::2]:8443/api/cp/", "https://[fd00:80::2]:8443"},
		{"IPv4 literal with port", "https://192.168.1.10:8443/api/cp", "https://192.168.1.10:8443"},
		{"single label host", "https://cp2", "https://cp2"},
		{"hostname with trailing dot", "https://cp.example.com.", "https://cp.example.com."},
	}
	for _, c := range cases {
		got, err := NormalizeCPURL("--cp-url", c.in)
		if err != nil || got != c.want {
			t.Errorf("%s: got %q err=%v, want %q", c.name, got, err, c.want)
		}
	}
}

func TestNormalizeCpURLRejectsBadHosts(t *testing.T) {
	for _, raw := range []string{
		"https://fd00:80::2",
		"https://fd00:80::2:8443",
		"https://[fd00:80::2%25eth0]",
		"https://fd00:80::2%25eth0",
		"https://[fe80::2%25eth0]:8443",
		"https://[::ffff:192.0.2.1]",
		"https://[::ffff:c000:201]:8443",
		"https://[192.0.2.1]",
		"https://[fd00:80::2]extra",
		"https://[fd00:80::2]:",
		"https://cp.example.com:",
		"https://cp.example.com:/x",
		"https://192.168.1.10:",
		"https://[fd00:80::2]:99999",
		"https:///no-host",
		"https://bad_host/",
		"https://-bad.example/",
		"https://bad..example/",
		"https://0.0.0.0/",
		"https://224.0.0.1/",
		"https://" + strings.Repeat("a", 254) + ".example/",
		"https://cp.example.com:notaport",
		"not-a-url",
	} {
		if got, err := NormalizeCPURL("--cp-url", raw); err == nil {
			t.Errorf("%q must be rejected, got %q", raw, got)
		}
	}
	// 错误信息应指向方括号或 IPv4-mapped 规则。
	if _, err := NormalizeCPURL("--cp-url", "https://fd00:80::2"); err == nil || !strings.Contains(err.Error(), "bracket") {
		t.Errorf("unbracketed IPv6 error = %v, want bracket hint", err)
	}
	if _, err := NormalizeCPURL("--cp-url", "https://[::ffff:192.0.2.1]"); err == nil || !strings.Contains(err.Error(), "IPv4-mapped") {
		t.Errorf("mapped IPv6 error = %v, want IPv4-mapped hint", err)
	}
}

func TestValidateHTTPURLRejectsSensitiveParts(t *testing.T) {
	for _, raw := range []string{
		"https://user:pass@cp.example.com",
		"https://cp.example.com?x=1",
		"https://cp.example.com#frag",
		"ftp://cp.example.com",
		"https:///no-host",
		"https://cp.example.com:notaport",
		"https://cp.example.com:",
		"https://192.168.1.10:",
		"https://cp.example.com:0",
		"https://cp.example.com:65536",
		" https://cp.example.com/a b",
		"https://user@fd00::1",
	} {
		if _, err := ValidateHTTPURL("--server", raw); err == nil {
			t.Errorf("%q must be rejected", raw)
		}
	}
}

func TestValidateTokenID(t *testing.T) {
	if got, err := ValidateTokenID(" abcdef "); err != nil || got != "abcdef" {
		t.Fatalf("token id = %q, %v", got, err)
	}
	for _, raw := range []string{"abcdef.0123456789abcdef", "ABCDEF", "abcde", "abcdef0", ""} {
		if _, err := ValidateTokenID(raw); err == nil {
			t.Errorf("%q must be rejected", raw)
		}
	}
}

func TestValidateSerialAndReason(t *testing.T) {
	if got, err := ValidateSerial("ABCDEF0123"); err != nil || got != "abcdef0123" {
		t.Fatalf("serial = %q, %v", got, err)
	}
	if got, err := ValidateSerial("0xABCDEF"); err != nil || got != "abcdef" {
		t.Fatalf("0x serial = %q, %v", got, err)
	}
	for _, raw := range []string{"not-hex", "0x"} {
		if _, err := ValidateSerial(raw); err == nil {
			t.Errorf("%q must be rejected", raw)
		}
	}
	if _, err := ValidateRevocationReason("lost"); err == nil || !strings.Contains(err.Error(), "unspecified") {
		t.Fatalf("unknown reason err = %v", err)
	}
}

func TestValidateIPRejectsZoneAndMappedIPv6(t *testing.T) {
	for _, raw := range []string{"192.168.1.10", "2001:db8::10", "fd00::10", "2001:DB8::10"} {
		if got, err := ValidateIP("--storager-ip", raw); err != nil || got != raw {
			t.Errorf("ValidateIP(%q) = %q, %v", raw, got, err)
		}
	}
	if got, err := ValidateIP("--storager-ip", " fd00::10 "); err != nil || got != "fd00::10" {
		t.Errorf("ValidateIP with surrounding whitespace = %q, %v; want trimmed fd00::10", got, err)
	}
	for _, raw := range []string{
		"host.docker.internal", "192.168.1.999", "fe80::1%eth0", "::ffff:192.168.1.10",
		"::FFFF:192.168.1.10", "::ffff:c000:201", "::", "::1", "fe80::1", "ff02::1", "ff01::1",
		"0.0.0.0", "127.0.0.1", "169.254.1.1", "224.0.0.1",
		"192.168.1.10/24", "[fd00::10]", "192.168.1.10:4840", "192.168.1.10 fd00::10",
	} {
		if _, err := ValidateIP("--storager-ip", raw); err == nil {
			t.Errorf("ValidateIP(%q) must fail", raw)
		}
	}
	for raw, want := range map[string]string{
		"::ffff:192.168.1.10": "IPv4-mapped",
		"::1":                 "loopback",
		"127.0.0.1":           "loopback",
		"::":                  "unspecified",
		"0.0.0.0":             "unspecified",
		"fe80::1":             "link-local",
		"169.254.1.1":         "link-local",
		"ff02::1":             "multicast",
		"224.0.0.1":           "multicast",
	} {
		_, err := ValidateIP("--storager-ip", raw)
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("ValidateIP(%q) error = %v, want %q", raw, err, want)
		}
	}
}
