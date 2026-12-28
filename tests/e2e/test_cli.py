"""The smoke CLI as a user runs it: a subprocess, an exit code and an evidence file."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gtaf_factory.engineering.report import scan_evidence
from tests.e2e.helpers.cleanup import E2ECleanup

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]


def run_cli(args: list[str], tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, "PYTHONPATH": str(ROOT), **env}
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "gtaf_factory.engineering.smoke_check",
            "--report-dir",
            str(tmp_path),
            *args,
        ],
        cwd=ROOT,
        env=full_env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )


def only_evidence(tmp_path: Path) -> dict:
    files = list(tmp_path.glob("evidence-*.json"))
    assert len(files) == 1, files
    return json.loads(files[0].read_text(encoding="utf-8"))


def test_cli_pass_run_prints_the_table_and_writes_evidence(
    tmp_path, probe, cleanup: E2ECleanup, components
):
    done = run_cli([], tmp_path)
    evidence = only_evidence(tmp_path)
    result = evidence["result"]
    if result.get("branch"):
        cleanup.track_branch(result["branch"])
    if result.get("merge_request"):
        cleanup.track_mr(result["merge_request"]["iid"])
    assert done.returncode == 0, done.stdout + done.stderr
    assert "verdict         : PASS" in done.stdout
    for step in ("preflight", "sandbox_modify", "commit", "push", "draft_mr", "cleanup"):
        assert step in done.stdout
    assert evidence["verdict"] == "PASS"
    assert result["base_sha_before"] == result["base_sha_after"]
    assert probe.branch_sha(result["branch"]) == result["commit_sha"]
    assert scan_evidence(evidence, components.secrets()) == []


def test_cli_json_mode_prints_the_evidence(tmp_path, cleanup: E2ECleanup):
    done = run_cli(["--json", "--no-mr"], tmp_path)
    evidence = only_evidence(tmp_path)
    if evidence["result"].get("branch"):
        cleanup.track_branch(evidence["result"]["branch"])
    assert done.returncode == 0, done.stdout + done.stderr
    printed = json.loads(done.stdout)
    assert printed["verdict"] == "PASS" and printed["result"]["merge_request"] is None


def test_cli_exits_non_zero_and_reports_when_docker_is_unreachable(tmp_path):
    done = run_cli([], tmp_path, DOCKER_HOST="tcp://127.0.0.1:9")
    evidence = only_evidence(tmp_path)
    assert done.returncode == 1
    assert evidence["verdict"] == "FAIL"
    assert evidence["result"]["error_category"] == "DOCKER_UNAVAILABLE"
    assert evidence["result"]["pushed"] is False
    assert "DOCKER_UNAVAILABLE" in done.stdout


def test_cli_refuses_an_unlisted_project_before_touching_the_network(tmp_path):
    done = run_cli([], tmp_path, E2E_ALLOWED_PROJECTS="some-group/other-project")
    evidence = only_evidence(tmp_path)
    assert done.returncode == 1
    assert evidence["result"]["failed_step"] == "preflight"
    assert evidence["result"]["error_rule_id"] == "e2e.project_not_allowlisted"
    assert not [e for e in evidence["audit_events"] if e["event_type"].startswith("gitlab.")]
