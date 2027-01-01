#!/usr/bin/env python3
"""Export the control-plane OpenAPI schema offline with isolated temporary state."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _prepare_isolated_environment(state_dir: Path) -> None:
    config_file = state_dir / "hexchora.yaml"
    config_file.write_text(
        """apiVersion: hexchora.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: openapi-export
spec:
  networking:
    interface: eth-openapi
    ipv4:
      subnet: 192.168.80.0/24
      dhcpRange: 192.168.80.50,192.168.80.100
      gateway: 192.168.80.2
      dns: 223.5.5.5
""",
        encoding="utf-8",
    )
    os.environ["HEXCHORA_CONFIG_FILE"] = str(config_file)
    os.environ["HEXCHORA_CP_INSECURE"] = "1"
    os.environ["HEXCHORA_CP_CREDENTIAL_RECONCILE_INTERVAL"] = "0"
    os.environ["HEXCHORA_CP_CRL_REFRESH_INTERVAL"] = "0"

    sys.path.insert(0, str(PROJECT_ROOT))
    import control_plane.app.core.config as cp_cfg

    cp_cfg.DEFAULT_CERT_DIR = str(state_dir / "certs")
    cp_cfg.DEFAULT_DNSMASQ_HOSTS_FILE = str(state_dir / "dhcp-hosts.conf")
    cp_cfg.DEFAULT_DNSMASQ_CONF = str(state_dir / "dnsmasq.conf")
    cp_cfg.DEFAULT_TFTP_DIR = str(state_dir / "tftp")
    cp_cfg.DEFAULT_PKI_DIR = str(state_dir / "pki")
    cp_cfg.DEFAULT_DB_FILE = str(state_dir / "hexchora.db")
    cp_cfg.DEFAULT_AUDIT_DB_FILE = str(state_dir / "audit.db")
    cp_cfg.DEFAULT_ADMIN_CONF = str(state_dir / "admin.conf")
    cp_cfg.DEFAULT_BOOTSTRAP_DIR = str(state_dir / "bootstrap")
    cp_cfg.DEFAULT_SESSION_KEY_FILE = str(state_dir / "session.key")
    master_key_file = state_dir / "ca-master.key"
    master_key_file.write_bytes(os.urandom(32))
    master_key_file.chmod(0o400)
    cp_cfg.DEFAULT_CA_MASTER_KEY_FILE = str(master_key_file)


def _iter_api_routes(routes):
    from fastapi.routing import APIRoute

    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            yield from _iter_api_routes(route.original_router.routes)
        elif hasattr(route, "routes"):
            yield from _iter_api_routes(route.routes)


def _annotate_routes(schema: dict, app) -> None:
    for route in _iter_api_routes(app.routes):
        path_item = schema.get("paths", {}).get(route.path)
        if not isinstance(path_item, dict):
            continue
        principal = sorted(getattr(route, "principal", ()) or ())
        module = getattr(route.endpoint, "__module__", "")
        endpoint = getattr(route.endpoint, "__name__", "")
        for method in route.methods or ():
            operation = path_item.get(method.lower())
            if not isinstance(operation, dict):
                continue
            operation["x-hexchora-principal"] = principal
            operation["x-hexchora-module"] = module
            operation["x-hexchora-endpoint"] = endpoint


def build_schema() -> dict:
    with tempfile.TemporaryDirectory(prefix="hexchora-openapi-") as tmp:
        _prepare_isolated_environment(Path(tmp))
        from control_plane.app.main import app

        schema = app.openapi()
        _annotate_routes(schema, app)
        return schema


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", "-o", help="Write schema JSON to this file instead of stdout")
    args = parser.parse_args()

    schema = build_schema()
    rendered = json.dumps(schema, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
