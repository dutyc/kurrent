"""dnsmasq 镜像构建配方：不钉死 Alpine 包 revision，保持安全重建可用。"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "dnsmasq" / "Dockerfile"


def test_dnsmasq_package_is_not_pinned_to_a_revision():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "FROM alpine:3.25@" in text
    assert "apk add --no-cache dnsmasq " in text
    assert "dnsmasq=" not in text
