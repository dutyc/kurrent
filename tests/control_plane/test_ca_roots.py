"""CA 双根重叠：根集合、签发路由、合并 CRL、回滚与下线门禁。"""

import datetime as dt
from pathlib import Path

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from control_plane.app import pki
from control_plane.app.pki import registries


def _csr(cn: str) -> tuple[rsa.RSAPrivateKey, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
           .sign(key, hashes.SHA256()))
    return key, csr.public_bytes(serialization.Encoding.PEM)


def _issue_user(pki_dir: Path, cn: str) -> dict:
    _, csr = _csr(cn)
    return pki.issue_user_cert(pki_dir, cn, csr, days=5)


def _cert_blocks(data: bytes) -> list[x509.Certificate]:
    import re
    blocks = re.findall(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", data, re.S)
    return [x509.load_pem_x509_certificate(block) for block in blocks]


def _crls(data: bytes) -> list[x509.CertificateRevocationList]:
    return pki.load_pem_crls(data)


def _entry(pki_dir: Path, cn: str, serial: str) -> dict:
    return next(e for e in pki.list_user_certs(pki_dir)
                if e["cn"] == cn and e["serial"] == serial)


def test_root_layout_uses_symlinked_active_files(tmp_path):
    ca_set = pki.ensure_ca_set(tmp_path)
    assert set(ca_set) == {"users", "nodes", "control"}
    for kind in pki.CA_KINDS:
        active = tmp_path / "ca" / kind / "ca.crt"
        assert active.is_symlink()
        assert (tmp_path / "ca" / kind / "ca.key").is_symlink()
        roots = pki.list_ca_roots(tmp_path, kind)
        assert len(roots) == 1 and roots[0]["state"] == "active"
        assert roots[0]["algorithm"] == "rsa-3072"


def test_legacy_directory_migrates_without_reissuing(tmp_path):
    pki.ensure_ca_set(tmp_path)
    nodes = tmp_path / "ca" / "nodes"
    cert_bytes = (nodes / "ca.crt").read_bytes()
    key_bytes = (nodes / "ca.key").read_bytes()
    import shutil
    shutil.rmtree(nodes)
    nodes.mkdir(parents=True)
    (nodes / "ca.crt").write_bytes(cert_bytes)
    (nodes / "ca.key").write_bytes(key_bytes)
    (nodes / "ca.key").chmod(0o600)

    ca_set = pki.ensure_ca_set(tmp_path)
    assert ca_set["nodes"][0].public_bytes(serialization.Encoding.PEM) == cert_bytes
    assert (nodes / "ca.crt").is_symlink()
    assert pki.ca_trust_pem(tmp_path, "nodes") == cert_bytes
    assert yaml.safe_load((nodes / "roots.yml").read_text())["active"]


def test_rotate_routes_new_issuance_and_keeps_old_trusted(tmp_path):
    pki.ensure_ca_set(tmp_path)
    old = pki.list_ca_roots(tmp_path, "users")[0]["id"]
    before = _issue_user(tmp_path, "alice")

    result = pki.rotate_ca(tmp_path, "users")
    assert result["previous"] == old and result["active"] != old
    after = _issue_user(tmp_path, "bob")

    assert _entry(tmp_path, "alice", before["serial"])["issuer"] == old
    assert _entry(tmp_path, "bob", after["serial"])["issuer"] == result["active"]
    roots = pki.list_ca_roots(tmp_path, "users")
    assert {r["state"] for r in roots} == {"active", "retiring"}
    assert len(_cert_blocks(pki.ca_cert_pem(tmp_path, "users"))) == 2

    bundle = _cert_blocks(pki.ca_cert_pem(tmp_path, "users"))
    for cert_pem in (before["certificate"], after["certificate"]):
        leaf = x509.load_pem_x509_certificate(cert_pem.encode())
        assert any(_issued_by(leaf, ca) for ca in bundle)


def _issued_by(leaf, ca) -> bool:
    try:
        leaf.verify_directly_issued_by(ca)
        return True
    except Exception:
        return False


def test_revocation_routes_to_per_root_crls(tmp_path):
    pki.ensure_ca_set(tmp_path)
    old = pki.list_ca_roots(tmp_path, "users")[0]["id"]
    alice = _issue_user(tmp_path, "alice")
    rotated = pki.rotate_ca(tmp_path, "users")
    bob = _issue_user(tmp_path, "bob")

    pki.revoke_user_cert(tmp_path, "alice", serial=alice["serial"])
    pki.revoke_user_cert(tmp_path, "bob", serial=bob["serial"])

    crls = _crls((tmp_path / "nginx" / "users.crl").read_bytes())
    # 两根共用 CN、以 subject 内的唯一属性区分：旧根 CRL 只含 alice，新根只含 bob
    old_ca = next(c for c in _cert_blocks(pki.ca_trust_pem(tmp_path, "users"))
                  if _issued_by(x509.load_pem_x509_certificate(alice["certificate"].encode()), c))
    new_ca = next(c for c in _cert_blocks(pki.ca_trust_pem(tmp_path, "users"))
                  if _issued_by(x509.load_pem_x509_certificate(bob["certificate"].encode()), c))
    old_crl = next(crl for crl in crls if crl.is_signature_valid(old_ca.public_key()))
    new_crl = next(crl for crl in crls if crl.is_signature_valid(new_ca.public_key()))
    assert {e.serial_number for e in old_crl} == {int(alice["serial"], 16)}
    assert {e.serial_number for e in new_crl} == {int(bob["serial"], 16)}
    assert rotated["active"] != old


def test_activate_rolls_back_issuance_and_keeps_both_trusted(tmp_path):
    pki.ensure_ca_set(tmp_path)
    old = pki.list_ca_roots(tmp_path, "nodes")[0]["id"]
    old_cert = _issue_component(tmp_path, "111111111111")
    rotated = pki.rotate_ca(tmp_path, "nodes")
    new_cert = _issue_component(tmp_path, "222222222222")

    activated = pki.activate_ca(tmp_path, "nodes", old)
    assert activated["active"] == old
    third = _issue_component(tmp_path, "333333333333")

    entries = {e["agent_id"]: e for e in pki.list_component_certs(tmp_path)}
    assert entries["111111111111"]["issuer"] == old
    assert entries["222222222222"]["issuer"] == rotated["active"]
    assert entries["333333333333"]["issuer"] == old

    bundle = _cert_blocks(pki.ca_trust_pem(tmp_path, "nodes"))
    for pem in (old_cert["client.crt"], new_cert["client.crt"], third["client.crt"]):
        leaf = x509.load_pem_x509_certificate(pem)
        assert any(_issued_by(leaf, ca) for ca in bundle)


def _issue_component(pki_dir: Path, agent_id: str) -> dict[str, bytes]:
    ca_cert, ca_key = pki.ensure_ca_set(pki_dir)["nodes"]
    _, csr = _csr(f"agent-{agent_id}")
    return pki.sign_component_certs(
        ca_cert, ca_key, agent_id, "agent", csr, csr, [], pki_dir=pki_dir)


def test_unexpired_leaves_block_decommission_until_expiry(tmp_path):
    pki.ensure_ca_set(tmp_path)
    old = pki.list_ca_roots(tmp_path, "users")[0]["id"]
    alice = _issue_user(tmp_path, "alice")
    pki.rotate_ca(tmp_path, "users")

    blocking = pki.root_unexpired_leaves(tmp_path, "users", old)
    assert any(item["serial"] == alice["serial"] for item in blocking)

    with pki._CRL_LOCK:
        registry = registries._load_user_registry(tmp_path)
        past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).isoformat()
        for entry in registry.values():
            if isinstance(entry, dict) and entry.get("issuer") == old:
                entry["expires_at"] = past
        registries._save_user_registry(tmp_path, registry)

    assert pki.root_unexpired_leaves(tmp_path, "users", old) == []
    pki.remove_retiring_ca(tmp_path, "users", old)
    roots = pki.list_ca_roots(tmp_path, "users")
    assert [r["state"] for r in roots] == ["active"]
    assert len(_cert_blocks(pki.ca_cert_pem(tmp_path, "users"))) == 1


def test_decommission_checks_component_and_control_registries(tmp_path):
    pki.ensure_ca_set(tmp_path)
    nodes_old = pki.list_ca_roots(tmp_path, "nodes")[0]["id"]
    _issue_component(tmp_path, "444444444444")
    pki.rotate_ca(tmp_path, "nodes")
    nodes_blocking = pki.root_unexpired_leaves(tmp_path, "nodes", nodes_old)
    assert any(item["agent_id"] == "444444444444" for item in nodes_blocking)

    control_old = pki.list_ca_roots(tmp_path, "control")[0]["id"]
    pki.ensure_control_plane_client_cert(tmp_path, *pki.ensure_ca(tmp_path, "control"),
                                         component="control-plane")
    pki.rotate_ca(tmp_path, "control")
    control_blocking = pki.root_unexpired_leaves(tmp_path, "control", control_old)
    assert any(item["cn"] == "control-plane" for item in control_blocking)


def test_legacy_registry_issuer_is_backfilled(tmp_path):
    """迁移前的登记条目缺 issuer：同步时按证书文件回填，下线门禁不再误计到新根。"""
    pki.ensure_ca_set(tmp_path)
    original = pki.list_ca_roots(tmp_path, "users")[0]["id"]
    issued = _issue_user(tmp_path, "legacy-user")
    registry = registries._load_user_registry(tmp_path)
    registry[issued["serial"]]["issuer"] = ""
    registries._save_user_registry(tmp_path, registry)

    assert _entry(tmp_path, "legacy-user", issued["serial"])["issuer"] == original

    pki.rotate_ca(tmp_path, "users")
    new_id = next(r["id"] for r in pki.list_ca_roots(tmp_path, "users")
                  if r["state"] == "active")
    assert registries.root_unexpired_leaves(tmp_path, "users", new_id) == []
    assert registries.root_unexpired_leaves(tmp_path, "users", original)


def test_remove_active_root_rejected(tmp_path):
    pki.ensure_ca_set(tmp_path)
    active = pki.list_ca_roots(tmp_path, "control")[0]["id"]
    with pytest.raises(ValueError, match="active"):
        pki.remove_retiring_ca(tmp_path, "control", active)


def test_authority_api_rotate_activate_and_decommission(
        client, auth_headers, monkeypatch, tmp_path):
    from control_plane.app.core.config import settings
    from control_plane.app.pki import routes as pki_routes
    monkeypatch.setattr(settings, "pki_dir", tmp_path)
    monkeypatch.setattr(pki_routes, "reload_nginx", lambda: {"status": "ok"})
    pki.ensure_ca_set(tmp_path)
    pki.write_nginx_trust_bundle(tmp_path)
    pki.write_nginx_crl(tmp_path)

    initial = client.get("/pki/authorities").json()
    users = next(item for item in initial if item["kind"] == "users")
    old = users["active"]["id"]
    _issue_user(tmp_path, "alice")

    rotated = client.post("/pki/authorities/users/rotate")
    assert rotated.status_code == 200, rotated.text
    new = rotated.json()["active"]["id"]
    assert new != old
    assert [r["id"] for r in rotated.json()["retiring"]] == [old]

    rejected = client.delete(f"/pki/authorities/users/retiring/{old}")
    assert rejected.status_code == 409
    assert "unexpired" in rejected.json()["detail"]

    rolled_back = client.put(f"/pki/authorities/users/active/{old}")
    assert rolled_back.status_code == 200, rolled_back.text
    assert rolled_back.json()["active"]["id"] == old
    assert [r["id"] for r in rolled_back.json()["retiring"]] == [new]

    removed = client.delete(f"/pki/authorities/users/retiring/{new}")
    assert removed.status_code == 200, removed.text
    assert removed.json()["retiring"] == []
    assert removed.json()["active"]["id"] == old
