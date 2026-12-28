"""Secret isolation: canaries in the host process never reach the container, and no artifact
the pipeline produces contains a real token or a canary."""

from __future__ import annotations

import logging
import shutil
import stat
import uuid
from pathlib import Path

import pytest

from gtaf_factory.engineering.report import build_evidence, scan_evidence
from gtaf_factory.engineering.secret_scan import scan_object, scan_text
from gtaf_factory.sandbox import SandboxSpec
from tests.e2e.conftest import RunFn
from tests.e2e.helpers.gitlab_probe import Probe

pytestmark = pytest.mark.e2e

PRINT_ENV = "import os;print(sorted(os.environ))"


def canaries() -> dict[str, str]:
    return {
        "GITLAB_WRITE_TOKEN": f"canary-w-{uuid.uuid4().hex}",
        "DATABASE_URL": f"canary-d-{uuid.uuid4().hex}",
        "AWS_SECRET_ACCESS_KEY": f"canary-a-{uuid.uuid4().hex}",
    }


def force_rmtree(path: Path) -> None:
    def onexc(func, p, _exc):
        Path(p).chmod(stat.S_IWRITE)
        func(p)

    if path.exists():
        shutil.rmtree(path, onexc=onexc)
    parent = path.parent
    if parent.exists() and not any(parent.iterdir()):
        parent.rmdir()


def test_canaries_never_enter_the_container(components, settings, monkeypatch):
    # The runner is built first (as in production); the canaries appear afterwards.
    ws = components.workspaces.create("e2e-canary", "run-canary")
    try:
        ws.repo_path.mkdir()
        values = canaries()
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        spec = SandboxSpec(
            workflow_id="e2e-canary",
            run_id="run-canary-env",
            workspace_path=ws.repo_path,
            command=["python3", "-c", PRINT_ENV],
        )
        result = components.runner.run(spec)
        assert result.container_removed and result.exit_code == 0
        output = result.stdout + result.stderr
        secrets = [
            *values.values(),
            settings.gitlab_read_token.get_secret_value(),
            settings.gitlab_write_token.get_secret_value(),
            settings.gitlab_mr_token.get_secret_value(),
        ]
        assert scan_text(output, known=secrets, where="container output") == []
        for name in values:
            assert name not in output
        assert not any(prefix in output for prefix in ("GITLAB_", "DATABASE_", "AWS_", "FACTORY_"))
    finally:
        ws.cleanup()


def test_no_artifact_of_a_full_run_contains_a_token_or_a_canary(
    components, settings, probe: Probe, run_pipeline: RunFn, monkeypatch, caplog
):
    values = {k: v for k, v in canaries().items() if k != "AWS_SECRET_ACCESS_KEY"}
    for name, value in values.items():
        monkeypatch.setenv(name, value)  # AWS_* would (rightly) stop the run in preflight
    caplog.set_level(logging.DEBUG)
    known = [*values.values(), *components.secrets()]

    result = run_pipeline(
        keep_workspace=True,
        validation_command=["python3", "-c", PRINT_ENV],
    )
    ws_path = components.workspaces.root / result.workflow_id / result.run_id
    try:
        assert result.verdict == "PASS", (result.failed_step, result.error_message)

        artifacts: dict[str, object] = {
            "result": result.model_dump(mode="json"),
            "sandbox output": [r.output_tail for r in result.sandbox_runs],
            "audit events": [e.model_dump(mode="json") for e in components.sink.snapshot()],
            "log output": caplog.text,
            "evidence json": build_evidence(
                result,
                target_project=settings.gitlab_target_project,
                events=components.sink.snapshot(),
            ),
            "cloned .git/config": (ws_path / "repo" / ".git" / "config").read_text(),
            "commit": probe.commit(result.commit_sha),
            "commit diff": probe.commit_diff(result.commit_sha),
            "merge request": probe.mr(result.merge_request.iid),
        }
        # the diff exactly as the service returns it (patch text included)
        from gtaf_factory.integrations.gitlab.workspace import Workspace

        workspace = Workspace(
            root=components.workspaces.root.resolve(),
            path=ws_path.resolve(),
            workflow_id=result.workflow_id,
            run_id=result.run_id,
            keep=True,
        )
        artifacts["service diff"] = components.gitlab.get_diff(workspace).to_markdown()
        artifacts["service history"] = [
            c.model_dump(mode="json") for c in components.gitlab.get_commit_history(workspace)
        ]

        hits = []
        for name, artifact in artifacts.items():
            hits += [f"{name}: {h}" for h in scan_object(artifact, known=known, where=name)]
        assert hits == []
        assert scan_evidence(artifacts["evidence json"], known) == []  # type: ignore[arg-type]
        assert "[REDACTED]" not in str(artifacts["service diff"])

        # the environment listing came from inside the container and carries no secret names
        listing = result.sandbox_runs[-1].output_tail
        assert not any(p in listing for p in ("GITLAB_", "DATABASE_", "AWS_", "FACTORY_"))
    finally:
        force_rmtree(ws_path)


def test_sandbox_output_is_size_capped_and_redacted(components, settings):
    ws = components.workspaces.create("e2e-caps", "run-caps")
    try:
        ws.repo_path.mkdir()
        # The token shape is assembled inside the container: the policy engine itself refuses
        # a command line that contains "glpat-".
        make_token = "'gl' + 'pat-' + 'Z' * 24"
        flood = components.runner.run(
            SandboxSpec(
                workflow_id="e2e-caps",
                run_id="run-caps-out",
                workspace_path=ws.repo_path,
                command=[
                    "python3",
                    "-c",
                    "import sys;sys.stdout.write(chr(120) * 3000000);"
                    "sys.stderr.write(chr(101) * 3000000)",
                ],
            )
        )
        cap = components.runner.policy.max_output_bytes
        assert flood.stdout_truncated and flood.stderr_truncated
        assert len(flood.stdout.encode()) <= cap and len(flood.stderr.encode()) <= cap

        token_run = components.runner.run(
            SandboxSpec(
                workflow_id="e2e-caps",
                run_id="run-caps-tok",
                workspace_path=ws.repo_path,
                command=["python3", "-c", f"print({make_token})"],
            )
        )
        token = "glpat-" + "Z" * 24
        assert token not in token_run.stdout and "[REDACTED]" in token_run.stdout
        assert token_run.container_removed and flood.container_removed
        events = [e for e in components.sink.snapshot() if e.event_type.startswith("sandbox.")]
        assert scan_object([e.model_dump(mode="json") for e in events], known=[token]) == []
    finally:
        ws.cleanup()
