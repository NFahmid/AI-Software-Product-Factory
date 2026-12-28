"""run_validation through the real Docker sandbox. Skipped without a daemon and the image.

Commands are ``python <script>`` rather than ``echo``: ``echo`` is not on the
``validation`` allowlist (the policy rightly refuses it), and a config cannot use
shell syntax such as ``python -c "print('ok')"``.
"""

from __future__ import annotations

import shutil
import stat
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.sandbox.config import SandboxSettings
from gtaf_factory.sandbox.policies import CONTAINER_LABEL, DEFAULT_IMAGE
from gtaf_factory.validation_engine import (
    CheckStatus,
    RunStatus,
    parse_validation_config,
    run_validation,
)
from gtaf_factory.validation_engine.runner import build_default_runner

pytestmark = pytest.mark.docker


def _docker_problem() -> str | None:
    try:
        info = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=30,
        )
        if info.returncode != 0:
            return "docker daemon not reachable"
        image = subprocess.run(
            ["docker", "image", "inspect", DEFAULT_IMAGE], capture_output=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return "docker CLI not available"
    if image.returncode != 0:
        return f"sandbox image {DEFAULT_IMAGE} not built (run sandbox/build_image.sh)"
    return None


def _force_rmtree(path: Path) -> None:
    def onerror(func: Any, p: str, _exc: Any) -> None:
        Path(p).chmod(stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        func(p)

    shutil.rmtree(path, onerror=onerror)


def _labelled_containers() -> list[str]:
    done = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label={CONTAINER_LABEL}=true",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return [line for line in done.stdout.splitlines() if line.strip()]


@pytest.fixture
def repo() -> Iterator[Path]:
    problem = _docker_problem()
    if problem:
        pytest.skip(problem)
    root = Path(SandboxSettings().factory_workspace_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    wf_dir = root / f"val-it-{uuid.uuid4().hex[:10]}"
    repo = wf_dir / "run" / "repo"
    (repo / "sub").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "ok.py").write_text("print('ok')\n")
    (repo / "fail.py").write_text("import sys\nprint('boom', file=sys.stderr)\nsys.exit(3)\n")
    (repo / "sleep.py").write_text("import time\ntime.sleep(60)\n")
    (repo / "sub" / "where.py").write_text("import os\nprint(os.getcwd())\n")
    yield repo
    _force_rmtree(wf_dir)
    assert _labelled_containers() == [], "sandbox containers left behind"


def test_passing_and_failing_checks_through_the_real_sandbox(repo):
    config = parse_validation_config(
        """
checks:
  - {name: ok, command: python ok.py}
  - {name: fail, command: python fail.py}
  - {name: ok-again, command: python ok.py}
"""
    )
    result = run_validation(repo, config, build_default_runner())

    ok, fail, again = result.checks
    assert (ok.status, ok.exit_code, ok.stdout.strip()) == (CheckStatus.PASSED, 0, "ok")
    assert (fail.status, fail.exit_code) == (CheckStatus.FAILED, 3)
    assert "boom" in fail.stderr
    assert again.status is CheckStatus.PASSED  # no stop_on_failure: the rest still ran
    assert result.status is RunStatus.FAILED and result.required_failures == ["fail"]
    assert all(c.started_at and c.ended_at and c.duration_seconds > 0 for c in result.checks)


def test_stop_on_failure_skips_the_rest_in_the_real_sandbox(repo):
    config = parse_validation_config(
        "checks:\n"
        "  - {name: fail, command: python fail.py, stop_on_failure: true}\n"
        "  - {name: ok, command: python ok.py}\n"
    )
    result = run_validation(repo, config, build_default_runner())
    assert [c.status for c in result.checks] == [CheckStatus.FAILED, CheckStatus.SKIPPED]


def test_a_disallowed_command_is_rejected_by_the_real_policy(repo):
    config = parse_validation_config(
        "checks:\n  - {name: net, command: curl http://example.com}\n"
        "  - {name: ok, command: python ok.py}\n"
    )
    result = run_validation(repo, config, build_default_runner())
    assert [c.status for c in result.checks] == [CheckStatus.REJECTED, CheckStatus.PASSED]
    assert result.checks[0].exit_code is None


def test_working_directory_sets_the_container_cwd(repo):
    config = parse_validation_config(
        "checks:\n  - {name: where, command: python where.py, working_directory: sub}\n"
    )
    result = run_validation(repo, config, build_default_runner())
    assert result.checks[0].status is CheckStatus.PASSED, result.checks[0]
    assert result.checks[0].stdout.strip() == "/workspace/sub"


def test_a_hanging_check_is_killed_at_its_timeout(repo):
    config = parse_validation_config(
        "checks:\n  - {name: hang, command: python sleep.py, timeout_seconds: 3}\n"
    )
    result = run_validation(repo, config, build_default_runner())
    check = result.checks[0]
    assert check.status is CheckStatus.TIMED_OUT
    assert check.duration_seconds < 30
    assert result.status is RunStatus.FAILED


# ----- recorded as CI_RESULT artefacts (real Docker + real database) -----------------------


def test_a_failing_check_is_stored_as_a_ci_result_with_the_right_category(
    repo, db, workflow, engineering_run
):
    from gtaf_factory.database.models.artefact import ArtefactType
    from gtaf_factory.database.models.audit_event import AuditEventType
    from gtaf_factory.orchestrator.audit import AuditService
    from gtaf_factory.schemas.ci_result import CiResultArtefact
    from gtaf_factory.validation_engine.recording import run_and_record_validation
    from gtaf_factory.validation_engine.review import get_ci_result_for_review

    config = parse_validation_config(
        "checks:\n"
        "  - {name: lint, command: python ok.py}\n"
        "  - {name: test, command: python fail.py}\n"
        "  - {name: fetch, command: curl http://example.com, required: false}\n"
    )
    recorded = run_and_record_validation(
        db, workflow.workflow_id, repo, config, 1, engineering_run.artefact_id
    )

    ci = recorded.ci_result
    assert ci.type is ArtefactType.CI_RESULT and ci.version == 1
    assert ci.parent_ids == [str(engineering_run.artefact_id)]
    content = CiResultArtefact.model_validate(ci.content)
    lint, test, fetch = content.checks
    assert lint.status.value == "passed" and lint.stdout.text.strip() == "ok"
    assert (test.status.value, test.exit_code) == ("failed", 3)
    assert test.failure_category.value == "TEST_FAILURE"
    assert "boom" in test.stderr.text
    assert (fetch.status.value, fetch.failure_category.value) == ("rejected", "POLICY_VIOLATION")
    assert content.status.value == "failed" and content.failed_required_checks == ["test"]

    review = get_ci_result_for_review(db, workflow.workflow_id)
    assert review.artefact_id == ci.artefact_id
    assert "TEST_FAILURE" in review.text and "boom" in review.text

    kinds = [e.event_type for e in AuditService(db).list_for_workflow(workflow.workflow_id)]
    assert kinds.count(AuditEventType.VALIDATION_CHECK_COMPLETED) == 3
    assert AuditEventType.FAILURE in kinds and kinds[-1] is AuditEventType.VALIDATION_COMPLETED
