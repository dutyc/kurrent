// 命令参数语义校验（严格解析之后的第二步）：URL / 身份 / IP / 吊销原因 / 序列号。
package validate

import (
	"fmt"
	"net"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"unicode"
)

var (
	hexSerialRe = regexp.MustCompile(`^[0-9a-fA-F]{1,64}$`)
	tokenIDRe   = regexp.MustCompile(`^[0-9a-f]{6}$`)
	// URL 主机名（不含 IPv4/IPv6 字面量）：单标签或多标签 DNS 名，允许末尾点。
	hostnameRe = regexp.MustCompile(`^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?$`)
	// 与控制面 pki.REVOCATION_REASONS 保持一致（RFC 5280 子集）。
	revocationReasons = map[string]bool{
		"unspecified":            true,
		"key_compromise":         true,
		"superseded":             true,
		"cessation_of_operation": true,
	}
)

// ValidateTokenID token 台账 key = token 明文点号前的前缀（6 位小写 hex）。
// 完整 token 含 secret，绝不能被拼进 URL 路径（会进服务端访问日志）。
func ValidateTokenID(raw string) (string, error) {
	id := strings.TrimSpace(raw)
	if strings.Contains(id, ".") {
		return "", fmt.Errorf("token_id is the prefix before the dot; do not paste the full token: %q", raw)
	}
	if !tokenIDRe.MatchString(id) {
		return "", fmt.Errorf("token_id must be 6 lowercase hex characters (see hexchora token list): %q", raw)
	}
	return id, nil
}

func ValidateAgentID(raw string) (string, error) {
	id := strings.TrimSpace(raw)
	if !ValidAgentID(id) {
		return "", fmt.Errorf("agent id must be 12 lowercase hex characters (machine identity; put descriptive names in --remark): %q", raw)
	}
	return id, nil
}

func ValidateHTTPURL(label, raw string) (string, error) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return "", fmt.Errorf("%s must be an http(s) URL: %q", label, raw)
	}
	for _, r := range s {
		if r < 0x20 || unicode.IsSpace(r) {
			return "", fmt.Errorf("%s must not contain whitespace or control characters: %q", label, raw)
		}
	}
	// 未加方括号的 IPv6 主机在 url.Parse 里报的是端口错误；先按 authority 判定并给出明确提示。
	if i := strings.Index(s, "://"); i >= 0 {
		authority := s[i+3:]
		if j := strings.IndexAny(authority, "/?#"); j >= 0 {
			authority = authority[:j]
		}
		if !strings.Contains(authority, "@") && !strings.Contains(authority, "[") && strings.Count(authority, ":") > 1 {
			return "", fmt.Errorf("%s must bracket IPv6 literal hosts (e.g. https://[fd00::1]): %q", label, raw)
		}
	}
	u, err := url.Parse(s)
	if err != nil || u.Host == "" || (u.Scheme != "http" && u.Scheme != "https") {
		return "", fmt.Errorf("%s must be an http(s) URL: %q", label, raw)
	}
	if u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return "", fmt.Errorf("%s must not contain credentials, a query string, or a fragment: %q", label, raw)
	}
	if err := validateURLAuthority(label, raw, u.Host); err != nil {
		return "", err
	}
	return strings.TrimRight(s, "/"), nil
}

// validateURLAuthority 校验 URL 的 host[:port] 原文：IPv6 必须加方括号，拒绝 zone id、
// IPv4-mapped IPv6、非法主机名/端口；纯 IPv4 与主机名保持既有行为。
func validateURLAuthority(label, raw, authority string) error {
	if authority == "" {
		return fmt.Errorf("%s must include a host: %q", label, raw)
	}
	if strings.Contains(authority, "%") {
		return fmt.Errorf("%s host must not include a zone id: %q", label, raw)
	}
	var host, port string
	if strings.HasPrefix(authority, "[") {
		end := strings.IndexByte(authority, ']')
		if end < 0 {
			return fmt.Errorf("%s has an unterminated IPv6 host: %q", label, raw)
		}
		host = authority[1:end]
		rest := authority[end+1:]
		if rest != "" {
			if !strings.HasPrefix(rest, ":") || len(rest) == 1 {
				return fmt.Errorf("%s has an invalid host: %q", label, raw)
			}
			port = rest[1:]
		}
		if !strings.Contains(host, ":") {
			return fmt.Errorf("%s bracketed host must be an IPv6 address: %q", label, raw)
		}
		ip := net.ParseIP(host)
		if ip == nil {
			return fmt.Errorf("%s has an invalid IPv6 host: %q", label, raw)
		}
		if ip.To4() != nil {
			return fmt.Errorf("%s must not use an IPv4-mapped IPv6 host: %q", label, raw)
		}
	} else {
		if strings.Count(authority, ":") > 1 {
			return fmt.Errorf("%s must bracket IPv6 literal hosts (e.g. https://[fd00::1]): %q", label, raw)
		}
		host = authority
		if i := strings.IndexByte(authority, ':'); i >= 0 {
			host, port = authority[:i], authority[i+1:]
			if port == "" {
				return fmt.Errorf("%s has an invalid port: %q", label, raw)
			}
		}
		if host == "" {
			return fmt.Errorf("%s must include a host: %q", label, raw)
		}
		if ip := net.ParseIP(host); ip != nil {
			if ip.To4() == nil {
				return fmt.Errorf("%s must bracket IPv6 literal hosts (e.g. https://[fd00::1]): %q", label, raw)
			}
			if ip.IsUnspecified() {
				return fmt.Errorf("%s host must not be the IPv4 unspecified address: %q", label, raw)
			}
			if ip.IsMulticast() {
				return fmt.Errorf("%s host must not be a multicast IPv4 address: %q", label, raw)
			}
		} else if len(strings.TrimSuffix(host, ".")) > 253 || !hostnameRe.MatchString(host) {
			return fmt.Errorf("%s has an invalid host: %q", label, raw)
		}
	}
	if port != "" {
		for _, r := range port {
			if r < '0' || r > '9' {
				return fmt.Errorf("%s has an invalid port: %q", label, raw)
			}
		}
		n, err := strconv.Atoi(port)
		if err != nil || n < 1 || n > 65535 {
			return fmt.Errorf("%s has an invalid port: %q", label, raw)
		}
	}
	return nil
}

// NormalizeCPURL 校验控制面入口并去掉误贴的 /api/cp 后缀：agent/nvmet-host 自己
// 在该地址后追加 /api/cp/enroll；粘贴 API 根会把路径拼成 /api/cp/api/cp/enroll。
// 其他路径前缀（反向代理）保留。
func NormalizeCPURL(label, raw string) (string, error) {
	s, err := ValidateHTTPURL(label, raw)
	if err != nil {
		return "", err
	}
	if strings.HasSuffix(s, "/api/cp") {
		s = strings.TrimRight(strings.TrimSuffix(s, "/api/cp"), "/")
	}
	return s, nil
}

func ValidateIP(label, raw string) (string, error) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return "", nil
	}
	if strings.IndexFunc(s, unicode.IsSpace) >= 0 {
		return "", fmt.Errorf("%s must be an IP address literal without whitespace: %q", label, raw)
	}
	if strings.Contains(s, "%") {
		return "", fmt.Errorf("%s must not include a zone id: %q", label, raw)
	}
	if strings.Contains(s, "/") {
		return "", fmt.Errorf("%s must be an IP address, not a CIDR: %q", label, raw)
	}
	if strings.ContainsAny(s, "[]") {
		return "", fmt.Errorf("%s must be a bare IP address without brackets: %q", label, raw)
	}
	ip := net.ParseIP(s)
	if ip == nil {
		return "", fmt.Errorf("%s must be an IP address: %q", label, raw)
	}
	if strings.Contains(s, ":") && ip.To4() != nil {
		return "", fmt.Errorf("%s must not be an IPv4-mapped IPv6 address: %q", label, raw)
	}
	if ip.IsLoopback() {
		return "", fmt.Errorf("%s must not be the loopback address: %q", label, raw)
	}
	if ip.IsUnspecified() {
		return "", fmt.Errorf("%s must not be the unspecified address: %q", label, raw)
	}
	if ip.IsMulticast() {
		return "", fmt.Errorf("%s must not be a multicast address: %q", label, raw)
	}
	if ip.IsLinkLocalUnicast() {
		return "", fmt.Errorf("%s must not be a link-local address: %q", label, raw)
	}
	return s, nil
}

func ValidateRevocationReason(raw string) (string, error) {
	reason := strings.TrimSpace(raw)
	if !revocationReasons[reason] {
		return "", fmt.Errorf("--reason accepts only unspecified|key_compromise|superseded|cessation_of_operation (got %q)", raw)
	}
	return reason, nil
}

func ValidateSerial(raw string) (string, error) {
	serial := strings.ToLower(strings.TrimSpace(raw))
	if serial == "" {
		return "", nil
	}
	// 与控制面一致：接受可选的 0x 前缀（列表输出不带前缀）
	serial = strings.TrimPrefix(serial, "0x")
	if !hexSerialRe.MatchString(serial) {
		return "", fmt.Errorf("--serial must be 1..64 hex digits (optional 0x prefix): %q", raw)
	}
	return serial, nil
}

// ValidAgentID 节点身份（agent_id）只接受 12 位小写 hex：证书 CN、控制面登记键与
// 状态文件名共用这一形态，任何宽松格式都会在证书/台账/文件系统之间产生歧义。
func ValidAgentID(id string) bool {
	if len(id) != 12 {
		return false
	}
	for _, c := range id {
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
			return false
		}
	}
	return true
}
