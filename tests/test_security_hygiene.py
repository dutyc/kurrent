"""CI 与部署契约：安全 workflow 门禁/并发、镜像构建上下文忽略项与部署探针断言。"""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "security.yml"
PROBE = ROOT / "tests" / "deploy" / "probe_edge.sh"


def test_security_workflow_concurrency_isolates_events_and_only_cancels_pr():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    concurrency = workflow["concurrency"]
    group = str(concurrency["group"])
    cancel = str(concurrency["cancel-in-progress"])
    assert "github.event_name" in group
    assert "github.ref" in group
    assert "schedule" not in group
    assert "github.event_name == 'pull_request'" in cancel


def test_security_workflow_gate_includes_all_continue_on_error_scanners():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["dependencies"]["steps"]
    by_name = {step["name"]: step for step in steps if "name" in step}
    gate = by_name["Enforce dependency gate"]["run"]
    continued = [step for step in steps if step.get("continue-on-error") is True]
    assert continued
    for step in continued:
        step_id = step["id"]
        assert step_id
        assert f"steps.{step_id}.outcome" in gate


@pytest.mark.parametrize(
    ("context", "patterns"),
    [
        ("control_plane", ("state/", "hexchora.yaml", "config/agents.yml")),
        ("dnsmasq", ("dnsmasq.conf", "dhcp-hosts.conf", "dnsmasq.leases")),
        ("storager/agent", ("__pycache__/", "logs/")),
        ("storager/nvmeof/nvmet-host", ("__pycache__/",)),
    ],
)
def test_docker_build_contexts_ignore_local_runtime_files(context, patterns):
    ignore_file = ROOT / context / ".dockerignore"
    assert ignore_file.is_file(), f"missing {ignore_file}"
    entries = {
        line.strip().rstrip("/")
        for line in ignore_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    for pattern in patterns:
        assert pattern.rstrip("/") in entries


def test_probe_edge_fails_closed_on_pipeline_and_enroll_contracts():
    script = PROBE.read_text(encoding="utf-8")
    assert "set -uo pipefail" in script
    assert "| grep -q" not in script
    assert "command -v ss" in script
    assert 'check_code 403 "enroll token cannot bind an explicit agent_id"' in script
    assert '-d \'{"usage":"bootstrap"}\'' in script
    assert "NGINX_KEYS_RC" in script
    assert "AUDIT_RC" in script
