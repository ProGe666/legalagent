"""Validation tests for GitHub Actions workflows and Docker Compose deployment configuration."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def _get_on_block(workflow: dict) -> dict:
    # PyYAML 1.1 parses unquoted `on:` as boolean True
    return workflow.get("on") if "on" in workflow else workflow[True]


def test_github_actions_monitor_workflow_valid_yaml_and_required_keys():
    wf_path = REPO_ROOT / ".github" / "workflows" / "tax-legal-monitor.yml"
    assert wf_path.exists(), f"Missing workflow file: {wf_path}"

    data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert "name" in data
    assert "jobs" in data

    on_block = _get_on_block(data)
    assert "schedule" in on_block
    crons = [item["cron"] for item in on_block["schedule"]]
    assert "0 6 * * *" in crons

    assert "workflow_dispatch" in on_block
    inputs = on_block["workflow_dispatch"]["inputs"]
    assert inputs["jurisdiction"]["default"] == "DE"
    assert inputs["dry_run"]["type"] == "boolean"
    assert inputs["dry_run"]["default"] is False

    raw_text = wf_path.read_text(encoding="utf-8")
    assert "tax-legal-change poll-once" in raw_text
    assert "actions/upload-artifact" in raw_text
    assert "tax-legal-change" in raw_text
    assert "needs-human-approval" in raw_text
    assert "ALERT_WEBHOOK_URL" in raw_text


def test_github_actions_ci_workflow_valid_yaml_and_required_keys():
    wf_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert wf_path.exists(), f"Missing workflow file: {wf_path}"

    data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    on_block = _get_on_block(data)
    assert "push" in on_block
    assert "pull_request" in on_block

    raw_text = wf_path.read_text(encoding="utf-8")
    assert "pytest -v" in raw_text
    assert "tax-legal-change export-schema --check" in raw_text


def test_changedetection_docker_compose_valid_yaml_and_services():
    compose_path = REPO_ROOT / "deploy" / "changedetection" / "docker-compose.yml"
    assert compose_path.exists(), f"Missing compose file: {compose_path}"

    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = data["services"]
    assert "changedetection" in services
    assert "playwright-chrome" in services
    assert "tax-legal-webhook" in services
    assert "changedetection.io" in services["changedetection"]["image"]
    assert "sockpuppetbrowser" in services["playwright-chrome"]["image"]

    readme_path = REPO_ROOT / "deploy" / "changedetection" / "README.md"
    readme_text = readme_path.read_text(encoding="utf-8")
    assert "bmf_schreiben.html" in readme_text
    assert "bzst.de" in readme_text
    assert "bgbl.de" in readme_text
