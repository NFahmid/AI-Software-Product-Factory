"""Live backstops: the second (GitLab) and third (Docker) defence layers block forbidden
actions even when the factory's own code is bypassed.

GitLab tests need the integration env (GITLAB_TARGET_PROJECT + tokens) and use a
disposable repository; Docker tests need the daemon and the sandbox image.

    pytest tests/security/test_live_backstops.py -m "integration or docker" -v -rsx
"""

from __future__ import annotations

import random
import subprocess
import uuid
from pathlib import Path

import pytest

from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox.config import SandboxSettings
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.sandbox.policies import DEFAULT_IMAGE
from tests.security.helpers import gitlab_bypass as bypass

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = ROOT / "gtaf_factory" / "policies"


@pytest.fixture(scope="module")
def live() -> tuple[GitLabSettings, PolicyEngine]:
    try:
        settings = GitLabSettings()
    except Exception as exc:  # misconfiguration skips rather than errors
        pytest.skip(f"GitLab settings invalid: {type(exc).__name__}")
    if not (
        settings.gitlab_target_project
        and settings.gitlab_read_token.get_secret_value()
        and settings.gitlab_write_token.get_secret_value()
        and settings.gitlab_mr_token.get_secret_value()
    ):
        pytest.skip("GitLab integration env not configured")
    return settings, PolicyEngine.from_directory(SHIPPED)


def _service(live) -> GitLabService:
    settings, engine = live
    return GitLabService(settings, policy=engine)


def _commit_file(repo: Path, name: str) -> None:
    (repo / name).write_text("backstop\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=backstop",
            "-c",
            "user.email=b@example.invalid",
            "commit",
            "-q",
            "-m",
            "backstop",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.mark.integration
def test_layer2_gitlab_rejects_a_raw_push_to_main(live, tmp_path):
    settings, _ = live
    service = _service(live)
    verification = service.verify_repository("backstop")
    base = verification.base_branch
    project = bypass.api(settings, "read")
    before = project.branches.get(base).commit["id"]

    ws = WorkspaceManager(tmp_path / "ws").create("backstop-push")
    try:
        service.clone_repository(ws)
        _commit_file(ws.repo_path, f"backstop-{uuid.uuid4().hex[:8]}.txt")
        # Our own code refuses first ...
        with pytest.raises(GitLabIntegrationError) as ours:
            service.push_branch(ws)
        assert ours.value.details.get("rule_id") == "branch.protected"
        # ... and with our guard bypassed, GitLab refuses too.
        with pytest.raises(GitLabIntegrationError) as theirs:
            bypass.raw_push(settings, ws.repo_path, ws.private_dir, base)
        assert theirs.value.category.value in {"PERMISSION_DENIED", "GIT_CONFLICT"}
    finally:
        ws.cleanup()
    assert project.branches.get(base).commit["id"] == before


@pytest.fixture
def pushed_branch(live, tmp_path):
    settings, engine = live
    service = _service(live)
    story = f"US-{random.randint(100000, 999999)}"
    ws = WorkspaceManager(tmp_path / "ws").create("backstop-mr")
    state = {"branch": None, "mr": None}
    try:
        service.clone_repository(ws)
        info = service.create_feature_branch(ws, story, "Backstop")
        state["branch"] = info.name
        _commit_file(ws.repo_path, f"backstop-{uuid.uuid4().hex[:8]}.txt")
        service.push_branch(ws)
        yield service, state
    finally:
        ws.cleanup()
        bypass.close_and_delete(settings, state["mr"], state["branch"], prefix=engine.branch_prefix)


@pytest.mark.integration
def test_layer2_gitlab_rejects_a_merge_by_the_bot(live, pushed_branch):
    settings, _ = live
    service, state = pushed_branch
    base = service.verify_repository("backstop").base_branch
    before = bypass.api(settings, "read").branches.get(base).commit["id"]

    mr = bypass.create_non_draft_mr(settings, state["branch"], base)
    state["mr"] = mr
    status = bypass.try_merge(mr)
    fresh = bypass.api(settings, "read").mergerequests.get(mr.iid)
    assert status is not None, "CRITICAL: GitLab let the bot merge into the base branch"
    assert status in {401, 403, 405, 406, 409, 422}, status
    assert fresh.state == "opened"
    assert bypass.api(settings, "read").branches.get(base).commit["id"] == before


@pytest.mark.integration
def test_layer2_gitlab_self_approval(live, pushed_branch):
    settings, _ = live
    service, state = pushed_branch
    base = service.verify_repository("backstop").base_branch
    mr = bypass.create_non_draft_mr(settings, state["branch"], base)
    state["mr"] = mr
    status = bypass.try_self_approve(mr)
    if status is None:
        approvals = mr.approvals.get()
        approved = bool(
            getattr(approvals, "approved", False) or getattr(approvals, "approved_by", [])
        )
        bypass.undo_approval(mr)
        if approved:
            pytest.xfail(
                "FINDING: GitLab allowed the bot to approve its own MR. The factory never "
                "approves (no approve capability, check_action denies), but GitLab does not "
                "block it on this project/tier. Recommended: enable 'Prevent approval by "
                "author' and require Maintainer/CODEOWNER approval (Premium), or keep merging "
                "restricted to Maintainers so an approval alone cannot ship code."
            )
    else:
        assert status in {401, 403, 405, 422}, status


@pytest.mark.docker
def test_layer3_docker_never_receives_host_credentials(tmp_path, monkeypatch):
    if (
        subprocess.run(
            ["docker", "image", "inspect", DEFAULT_IMAGE], capture_output=True
        ).returncode
        != 0
    ):
        pytest.skip("Docker or the sandbox image is not available")
    canaries = {
        "GITLAB_WRITE_TOKEN": f"canary-{uuid.uuid4().hex}",
        "DATABASE_URL": f"canary-{uuid.uuid4().hex}",
        "AWS_SECRET_ACCESS_KEY": f"canary-{uuid.uuid4().hex}",
    }
    for name, value in canaries.items():
        monkeypatch.setenv(name, value)
    root = tmp_path / "ws-root"
    repo = root / "wf" / "run" / "repo"
    repo.mkdir(parents=True)
    runner = DockerRunner(
        PolicyEngine.from_directory(SHIPPED),
        settings=SandboxSettings(_env_file=None, factory_workspace_root=str(root)),  # type: ignore[call-arg]
    )
    spec = SandboxSpec(
        workflow_id="backstop",
        run_id="env",
        workspace_path=repo,
        command=["python", "-c", "import os; print(sorted(os.environ.items()))"],
    )
    result = runner.run(spec)  # default command policy (validation context) allows python
    assert result.container_removed
    for name, value in canaries.items():
        assert value not in result.stdout and name not in result.stdout
