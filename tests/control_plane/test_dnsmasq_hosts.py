"""dnsmasq hosts 台账：绑定、吊销封禁与解除。"""

import threading

from control_plane.app.boot.dnsmasq import IGNORE, DnsmasqHosts, HostBinding

MAC_A = "00:11:22:33:44:55"
MAC_B = "00:11:22:33:44:66"


def _hosts(tmp_path):
    return DnsmasqHosts(tmp_path / "dhcp-hosts.conf")


def test_block_removes_binding_and_writes_ignore(tmp_path):
    hosts = _hosts(tmp_path)
    hosts.add_binding(MAC_A, "worker-01")

    hosts.block(MAC_A)

    text = hosts.hosts_file.read_text(encoding="utf-8")
    assert f"{MAC_A},{IGNORE}" in text
    assert "worker-01" not in text
    assert hosts.list_bindings() == []


def test_add_binding_clears_stale_block(tmp_path):
    hosts = _hosts(tmp_path)
    hosts.block(MAC_A)

    hosts.add_binding(MAC_A, "worker-01")

    text = hosts.hosts_file.read_text(encoding="utf-8")
    assert f"{MAC_A},{IGNORE}" not in text
    assert hosts.list_bindings() == [HostBinding(mac=MAC_A, hostname="worker-01")]


def test_unblock_removes_only_ignore_and_is_idempotent(tmp_path):
    hosts = _hosts(tmp_path)
    hosts.add_binding(MAC_A, "worker-01")
    hosts.block(MAC_B)

    assert hosts.unblock(MAC_B) is True
    assert hosts.unblock(MAC_B) is False
    assert hosts.list_bindings() == [HostBinding(mac=MAC_A, hostname="worker-01")]


def test_set_binding_creates_when_absent(tmp_path):
    hosts = _hosts(tmp_path)

    old = hosts.set_binding(MAC_A, "worker-01")

    assert old is None
    assert hosts.list_bindings() == [HostBinding(mac=MAC_A, hostname="worker-01")]


def test_set_binding_replaces_existing(tmp_path):
    hosts = _hosts(tmp_path)
    hosts.add_binding(MAC_A, "worker-01")

    old = hosts.set_binding(MAC_B, "worker-01")

    assert old == MAC_A
    assert hosts.list_bindings() == [HostBinding(mac=MAC_B, hostname="worker-01")]


def test_set_binding_clears_stale_block_for_new_mac(tmp_path):
    hosts = _hosts(tmp_path)
    hosts.add_binding(MAC_A, "worker-01")
    hosts.block(MAC_B)

    old = hosts.set_binding(MAC_B, "worker-01")

    assert old == MAC_A
    assert hosts.list_bindings() == [HostBinding(mac=MAC_B, hostname="worker-01")]
    assert f"{MAC_B},{IGNORE}" not in hosts.hosts_file.read_text(encoding="utf-8")


def test_set_binding_rejects_mac_bound_elsewhere(tmp_path):
    hosts = _hosts(tmp_path)
    hosts.add_binding(MAC_A, "worker-01")

    try:
        hosts.set_binding(MAC_A, "worker-02")
    except ValueError as exc:
        assert "already bound" in str(exc)
    else:
        raise AssertionError("expected ValueError")
    assert hosts.list_bindings() == [HostBinding(mac=MAC_A, hostname="worker-01")]


def test_add_binding_writes_and_parses_tag(tmp_path):
    hosts = _hosts(tmp_path)

    hosts.add_binding(MAC_A, "worker-01", tag="full")

    assert f"{MAC_A},set:full,worker-01" in hosts.hosts_file.read_text(encoding="utf-8")
    assert hosts.list_bindings() == [HostBinding(mac=MAC_A, hostname="worker-01", tag="full")]


def test_set_binding_writes_tag_then_clears_it(tmp_path):
    hosts = _hosts(tmp_path)

    hosts.set_binding(MAC_A, "worker-01", tag="full")
    assert hosts.list_bindings() == [HostBinding(mac=MAC_A, hostname="worker-01", tag="full")]

    hosts.set_binding(MAC_A, "worker-01")
    assert hosts.list_bindings() == [HostBinding(mac=MAC_A, hostname="worker-01")]
    assert "set:full" not in hosts.hosts_file.read_text(encoding="utf-8")


def test_concurrent_writes_from_multiple_instances_do_not_lose_updates(tmp_path):
    """多个 DnsmasqHosts 实例并发读改写：模块锁保证更新不丢、文件保持完整。"""
    path = tmp_path / "dhcp-hosts.conf"
    DnsmasqHosts(path).add_binding(MAC_A, "seed")
    errors: list[Exception] = []
    start = threading.Barrier(16)

    def worker(index: int) -> None:
        hosts = DnsmasqHosts(path) if index % 2 else DnsmasqHosts(path)
        mac = f"00:11:22:33:44:{index + 16:02x}"
        try:
            start.wait()
            hosts.add_binding(mac, f"worker-{index:02d}")
        except Exception as exc:  # pragma: no cover - failure evidence
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    bindings = DnsmasqHosts(path).list_bindings()
    assert {b.hostname for b in bindings} == {"seed"} | {f"worker-{i:02d}" for i in range(16)}
    assert path.read_text(encoding="utf-8").endswith("\n")
