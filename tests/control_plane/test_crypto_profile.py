"""spec.crypto：默认值、校验、签发算法选择与 nginx 片段渲染。"""

import datetime as dt

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from control_plane.app.core import config
from control_plane.app.core.config_schema import CryptoSpec
from control_plane.app.pki import profile as crypto_profile
from control_plane.app import pki


def _rsa():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _ec():
    return ec.generate_private_key(ec.SECP256R1())


def _set_crypto(monkeypatch, data: dict) -> None:
    monkeypatch.setattr(config.CONFIG.spec, "crypto", CryptoSpec.model_validate(data))


def test_default_crypto_profile_matches_current_behaviour():
    crypto = config.CONFIG.spec.crypto
    assert crypto.tls.management.min_version == "1.2"
    assert crypto.tls.management.kex_groups == []
    assert crypto.tls.management.hybrid_required is False
    assert crypto.tls.boot.min_version == "1.2"
    assert crypto.signatures.ca_keys == ["rsa-3072"]
    assert crypto.signatures.leaf_keys == ["rsa-2048", "ecdsa-p256"]
    assert crypto.signatures.hashes == ["sha256"]
    assert crypto.signatures.deprecate == []


def test_hybrid_requires_tls13_and_a_hybrid_group():
    with pytest.raises(ValueError, match="minVersion 1.3"):
        CryptoSpec.model_validate({"tls": {"management": {"hybridRequired": True,
                                                          "kexGroups": ["X25519"]}}})
    with pytest.raises(ValueError, match="hybrid group"):
        CryptoSpec.model_validate({"tls": {"management": {"hybridRequired": True,
                                                          "minVersion": "1.3",
                                                          "kexGroups": ["X25519"]}}})
    ok = CryptoSpec.model_validate({"tls": {"management": {"hybridRequired": True,
                                                           "minVersion": "1.3",
                                                           "kexGroups": ["X25519MLKEM768"]}}})
    assert ok.tls.management.hybrid_required is True


def test_allowlists_must_be_non_empty_and_deprecations_must_reference_them():
    with pytest.raises(ValueError, match="leafKeys"):
        CryptoSpec.model_validate({"signatures": {"leafKeys": []}})
    with pytest.raises(ValueError, match="outside the allowlists"):
        CryptoSpec.model_validate({"signatures": {"deprecate": [
            {"algorithm": "ml-dsa-65", "at": "2030-01-01"}]}})
    with pytest.raises(ValueError, match="ISO date"):
        CryptoSpec.model_validate({"signatures": {"deprecate": [
            {"algorithm": "sha256", "at": "2026-13-01"}]}})


def test_render_snippet_default_preserves_existing_directives():
    text = crypto_profile.render_tls_snippet("management")
    assert "ssl_protocols TLSv1.2 TLSv1.3;" in text
    assert "ssl_ciphers ECDHE-RSA-AES128-GCM-SHA256:" in text
    assert "ssl_prefer_server_ciphers on;" in text
    assert "ssl_conf_command" not in text


def test_render_snippet_can_tighten_management_and_keep_boot_separate(monkeypatch):
    _set_crypto(monkeypatch, {"tls": {
        "management": {"minVersion": "1.3", "kexGroups": ["X25519MLKEM768"],
                       "hybridRequired": True},
    }})
    management = crypto_profile.render_tls_snippet("management")
    boot = crypto_profile.render_tls_snippet("boot")
    assert "ssl_protocols TLSv1.3;" in management
    assert "ssl_conf_command Groups X25519MLKEM768;" in management
    assert "ssl_protocols TLSv1.2 TLSv1.3;" in boot
    assert "ssl_conf_command" not in boot


def test_write_snippets_is_atomic_and_matches_render(tmp_path):
    target = tmp_path / "pki"
    written = crypto_profile.write_tls_snippets(target)
    assert set(written) == {"management", "boot"}
    for face, path in written.items():
        assert path.read_text(encoding="utf-8") == crypto_profile.render_tls_snippet(face)
        assert path.stat().st_mode & 0o777 == 0o644


def test_leaf_key_switch_to_ecdsa(monkeypatch):
    _set_crypto(monkeypatch, {"signatures": {"leafKeys": ["ecdsa-p256"]}})
    key = crypto_profile.generate_leaf_key()
    assert isinstance(key, ec.EllipticCurvePrivateKey)
    assert isinstance(key.curve, ec.SECP256R1)
    with pytest.raises(ValueError, match="not allowed"):
        pki._parse_csr(pki._build_csr(_rsa(), "admin"))


def test_removing_rsa_rejects_rsa_csr_and_accepts_ec(monkeypatch):
    _set_crypto(monkeypatch, {"signatures": {"leafKeys": ["ecdsa-p256"]}})
    ec_csr = pki._build_csr(_ec(), "admin")
    assert pki._parse_csr(ec_csr).subject is not None
    with pytest.raises(ValueError, match="not allowed"):
        pki._parse_csr(pki._build_csr(_rsa(), "admin"))


def test_hash_switch_drives_new_ca_and_leaf_signatures(tmp_path, monkeypatch):
    _set_crypto(monkeypatch, {"signatures": {"hashes": ["sha384"]}})
    ca_cert, ca_key = pki.ensure_ca(tmp_path, "users")
    assert isinstance(ca_cert.signature_hash_algorithm, hashes.SHA384)
    csr = pki._build_csr(_rsa(), "admin")
    cert_pem = pki._sign_csr(ca_cert, ca_key, csr, "clientAuth", [], 30, subject_cn="admin")
    cert = x509.load_pem_x509_certificate(cert_pem)
    assert isinstance(cert.signature_hash_algorithm, hashes.SHA384)


def test_deprecation_warning_only_after_due_date(monkeypatch):
    _set_crypto(monkeypatch, {"signatures": {"deprecate": [
        {"algorithm": "sha256", "at": "2020-01-01"}]}})
    assert crypto_profile.deprecation_warnings(dt.date(2026, 12, 6))
    _set_crypto(monkeypatch, {"signatures": {"deprecate": [
        {"algorithm": "sha256", "at": "2030-01-01"}]}})
    assert crypto_profile.deprecation_warnings(dt.date(2026, 12, 6)) == []


def test_render_http_redirect_snippet_allows_san_hosts_and_custom_port():
    text = crypto_profile.render_http_redirect_snippet(
        "IP:127.0.0.1,DNS:Example.COM,DNS:*.apps.example.com", 8443)
    assert 'if ($host = "127.0.0.1") { return 301 https://$host:8443$request_uri; }' in text
    assert 'if ($host = "example.com") { return 301 https://$host:8443$request_uri; }' in text
    assert r'"^[^.]+\.apps\.example\.com$"' in text
    assert text.rstrip().endswith("return 444;")
    assert "evil.example" not in text


def test_render_http_redirect_snippet_default_port_and_ipv6():
    text = crypto_profile.render_http_redirect_snippet("IP:2001:db8::1", 443)
    assert r'if ($host ~* "^\[?2001:db8::1\]?$") { return 301 https://[2001:db8::1]$request_uri; }' in text
    assert ":443" not in text


def test_write_http_redirect_snippet_uses_declared_san_and_env(tmp_path, monkeypatch):
    from control_plane.app.core import config

    monkeypatch.setenv("HEXCHORA_HTTPS_PORT", "9443")
    monkeypatch.setattr(config.CONFIG.spec.server_cert, "san", "IP:127.0.0.1,DNS:portal.internal")
    path = crypto_profile.write_http_redirect_snippet(tmp_path)
    assert path == tmp_path / "nginx" / "http-redirect.conf"
    text = path.read_text(encoding="utf-8")
    assert "https://$host:9443$request_uri" in text
    assert 'if ($host = "portal.internal")' in text
    assert path.stat().st_mode & 0o777 == 0o644
