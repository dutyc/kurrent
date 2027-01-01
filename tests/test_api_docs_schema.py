"""API reference contract: the committed OpenAPI snapshot must match the control-plane app."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "control_plane" / "openapi.json"
EXPORTER = ROOT / "tools" / "api-docs" / "export_openapi.py"


def test_openapi_snapshot_matches_exported_schema():
    result = subprocess.run(
        [sys.executable, str(EXPORTER)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    exported = json.loads(result.stdout)
    committed = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert exported == committed, (
        "control_plane/openapi.json is out of date; regenerate with "
        "python tools/api-docs/export_openapi.py --output control_plane/openapi.json"
    )


def test_every_exported_operation_has_principal_and_module_metadata():
    schema = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    methods = {"get", "post", "put", "patch", "delete"}
    count = 0
    for api_path, path_item in schema["paths"].items():
        for method, operation in path_item.items():
            if method not in methods:
                continue
            count += 1
            assert operation["x-hexchora-module"], f"{method} {api_path} missing module"
            principal = operation["x-hexchora-principal"]
            assert isinstance(principal, list) and principal, f"{method} {api_path} missing principal"
            assert principal == sorted(set(principal))
    assert count >= 100
