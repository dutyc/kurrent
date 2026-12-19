package command

import (
	"crypto/rand"
	"encoding/base64"
	"hash/crc32"
	"strings"
	"testing"
)

func makeTestDHHC1(t *testing.T) string {
	t.Helper()
	key := make([]byte, 32)
	if _, err := rand.Read(key); err != nil {
		t.Fatal(err)
	}
	sum := crc32.ChecksumIEEE(key)
	payload := append(key, byte(sum), byte(sum>>8), byte(sum>>16), byte(sum>>24))
	return "DHHC-1:01:" + base64.StdEncoding.EncodeToString(payload)
}

// TestValidateSecretInput：只有完整的 DHHC-1:01（32B 密钥 + CRC32 小端）才被接受。
func TestValidateSecretInput(t *testing.T) {
	valid := makeTestDHHC1(t)
	if got, err := validateSecretInput(valid + "\n"); err != nil || got != valid {
		t.Fatalf("a valid secret must pass: got=%q err=%v", got, err)
	}

	parts := strings.SplitN(valid, ":", 3)
	payload, err := base64.StdEncoding.DecodeString(parts[2])
	if err != nil {
		t.Fatal(err)
	}
	corrupt := append([]byte(nil), payload...)
	corrupt[0] ^= 0xff
	badCRC := "DHHC-1:01:" + base64.StdEncoding.EncodeToString(corrupt)
	short := "DHHC-1:01:" + base64.StdEncoding.EncodeToString(payload[:20])

	for _, c := range []struct {
		name string
		in   string
		want string
	}{
		{"empty", "  ", "empty"},
		{"prefix", "AABB-1:01:" + parts[2], "invalid secret format"},
		{"type", "DHHC-1:02:" + parts[2], "invalid secret format"},
		{"truncated", short, "invalid secret payload"},
		{"bad crc", badCRC, "CRC32"},
		{"bad base64", "DHHC-1:01:!!!", "invalid secret payload"},
	} {
		if _, err := validateSecretInput(c.in); err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%s: err = %v, want contains %q", c.name, err, c.want)
		}
	}
}
