"""The whole run with real Docker and real OpenCode (it spends model tokens).

Both tests are skipped unless explicitly enabled and fully configured; the skip reason says
what is missing. They never run as part of normal CI.

* ``RUN_ENGINEERING_INTEGRATION=1``: the run against the local fixture repository (a local
  bare remote), with the proxy-restricted container and the configured model.
* ``RUN_ENGINEERING_REAL_GITLAB=1``: additionally pushes one ``ai-factory/...`` branch to the
  configured GitLab project (it must be on ``ENGINEERING_ALLOWED_PROJECTS``). No merge request
  is created, nothing is merged, and the branch is left for you to inspect and delete.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.factory import get_harness
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.engineering.local_remote import (
    create_fixture_remote,
    local_gitlab_service,
    local_gitlab_settings,
)
from gtaf_factory.engineering.seed import load_dataset, seed_workflow
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.engineer.run import EngineeringDeps, run_engineering
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunOptions, EngineeringSettings
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox import DockerCli, DockerRunner, SandboxSettings
from tests.engineering.run_support import FIXTURE_REPO, git, heads

pytestmark = [pytest.mark.integration, pytest.mark.docker, pytest.mark.opencode]
POLICIES = Path(__file__).resolve().parents[2] / "gtaf_factory" / "policies"


def _prerequisites_missing() -> str | None:
    if os.environ.get("RUN_ENGINEERING_INTEGRATION") != "1":
        return (
            "set RUN_ENGINEERING_INTEGRATION=1 to run the real engineering run "
            "(real Docker, real OpenCode; spends model tokens)"
        )
    settings = Settings()
    if not settings.openrouter_api_key:
        return "OPENROUTER_API_KEY is not set (.env or environment)"
    if "/" not in settings.opencode_model:
        return "OPENCODE_MODEL must be '<provider>/<model>'"
    try:
        info = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "the docker CLI is not available"
    if info.returncode != 0:
        return "the docker daemon is not reachable"
    image = EngineeringSettings().engineering_sandbox_image
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode != 0:
        return f"the sandbox image {image} is not built (run sandbox/build_image.sh)"
    cli = DockerCli()
    proxy = cli.inspect_container("ai-factory-egress-proxy")
    if cli.inspect_network("ai-factory-sandbox-net") is None or not (
        (proxy or {}).get("State") or {}
    ).get("Running"):
        return (
            "the egress proxy stack is not running (docker compose -f "
            "sandbox/proxy/docker-compose.sandbox-proxy.yml up -d --build)"
        )
    return None


_MISSING = _prerequisites_missing()
if _MISSING:
    pytestmark.append(pytest.mark.skip(reason=_MISSING))


def _deps(db: Session, gitlab: GitLabService, root: str, repository, allowed) -> EngineeringDeps:  # type: ignore[no-untyped-def]
    settings = Settings()
    eng = EngineeringSettings()
    engine = PolicyEngine.from_directory(POLICIES, workspace_root=root)
    cli = DockerCli()
    runner = DockerRunner(engine, cli=cli, settings=SandboxSettings(factory_workspace_root=root))
    return EngineeringDeps(
        db=db,
        gitlab=gitlab,
        runner=runner,
        policy=engine,
        workspaces=WorkspaceManager(root),
        harness=get_harness(settings, runner=runner, sandbox_image=eng.engineering_sandbox_image),
        repository=repository,
        allowed_projects=allowed,
        model=settings.opencode_model,
        task_timeout_seconds=min(settings.opencode_timeout_seconds, 900),
        sandbox_image=eng.engineering_sandbox_image,
        docker_cli=cli,
        known_secrets=[settings.openrouter_api_key.get_secret_value()],
    )


def test_real_run_against_the_local_fixture_repository(db: Session, tmp_path: Path) -> None:
    dataset = load_dataset()
    root = str(tmp_path / "ws")
    bare = create_fixture_remote(FIXTURE_REPO, tmp_path / "remote-root")
    engine = PolicyEngine.from_directory(POLICIES, workspace_root=root)
    gitlab = local_gitlab_service(
        bare, local_gitlab_settings(root, dataset.repository["local_name"]), engine
    )
    deps = _deps(
        db,
        gitlab,
        root,
        dataset.repository_config(local=True),
        [dataset.repository["local_name"]],
    )
    seeded = seed_workflow(db, dataset)
    before = heads(bare)

    result = run_engineering(seeded.workflow_id, deps=deps, options=EngineeringRunOptions())
    print(result.model_dump_json(indent=2))  # the evidence for the run report

    assert result.succeeded, (result.failed_phase, result.error_category, result.error_message)
    assert result.baseline is not None and result.baseline.passed
    assert result.post_run_tests is not None and result.post_run_tests.passed
    after = heads(bare)
    assert result.branch and after[result.branch] == result.commit_sha
    assert after["main"] == before["main"]  # nothing pushed to the protected branch
    assert git(bare, "log", "-1", "--format=%s", result.branch).startswith(
        "US-001: Reschedule a missed session"
    )
    assert "app.py" in result.changed_files and "test_app.py" in result.changed_files
    assert not any(
        path in result.changed_files for path in (".gitlab-ci.yml", ".env", "pyproject.toml")
    )
    assert result.cleanup == {"workspace_removed": True, "containers_removed": True}
    assert seeded.workflow.current_state is WorkflowState.CI_RUNNING
    runs = [
        a
        for a in ArtefactService(db).get_for_workflow(seeded.workflow_id)
        if a.type == ArtefactType.ENGINEERING_RUN
    ]
    assert len(runs) == 1 and runs[0].content["harness"]["runtime"]["network_mode"] == "proxy"
    assert runs[0].content["harness"]["runtime"]["container_removed"] is True
    assert result.input_tokens is not None  # cost tracking reached the record


@pytest.mark.skipif(
    os.environ.get("RUN_ENGINEERING_REAL_GITLAB") != "1",
    reason="set RUN_ENGINEERING_REAL_GITLAB=1 to push one ai-factory/ branch to the real GitLab "
    "project (never runs automatically)",
)
def test_real_run_against_the_configured_gitlab_project(db: Session) -> None:
    dataset = load_dataset()
    gl = GitLabSettings()
    eng = EngineeringSettings()
    target = gl.require_target_project()
    if target.casefold() not in eng.allowed_projects:
        pytest.skip("GITLAB_TARGET_PROJECT is not on ENGINEERING_ALLOWED_PROJECTS")
    engine = PolicyEngine.from_directory(POLICIES, workspace_root=gl.factory_workspace_root)
    deps = _deps(
        db,
        GitLabService(gl, policy=engine),
        gl.factory_workspace_root,
        dataset.repository_config().model_copy(update={"name": target}),
        eng.allowed_projects,
    )
    deps.known_secrets = [
        *deps.known_secrets,
        *(
            t.get_secret_value()
            for t in (gl.gitlab_read_token, gl.gitlab_write_token, gl.gitlab_mr_token)
        ),
    ]
    seeded = seed_workflow(db, dataset)

    result = run_engineering(seeded.workflow_id, deps=deps, options=EngineeringRunOptions())
    print(result.model_dump_json(indent=2))

    assert result.succeeded, (result.failed_phase, result.error_category, result.error_message)
    assert result.branch and result.branch.startswith("ai-factory/")
    assert result.remote_branch_sha == result.commit_sha
