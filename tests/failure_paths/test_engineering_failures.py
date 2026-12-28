"""FR-19 categories 5 (OpenCode), 6 (Docker), 7 (GitLab auth) and 8 (git conflict) in the
engineering step.

Real: the database, ``run_engineering``, the state machine, ``GitLabService`` and git against a
local bare "remote". Fakes: the coding harness and the sandbox (host-executing stand-ins). Faults
are injected with the test-only injector of ``tests/engineering/fault_injection.py`` (it refuses to
be built outside pytest). Each case is checked against the matrix: category and reason, retry
count and its bound, recommended action, the workflow's FAILED state and last valid state, the
audit trail, the preserved artefacts, cleanup, the remote (nothing pushed over, never forced) and
secrets. The last tests do one resume per human-intervention class, once the cause is fixed.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.models import CodingStatus, FailureCategory
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.integrations.gitlab.errors import (
    AuthenticationFailedError,
    GitCommandFailedError,
    PermissionDeniedError,
)
from gtaf_factory.orchestrator.engineer.resume import ResumeOverride, resume_engineering
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunOptions
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from tests.engineering.failure_support import (
    FAKE_GITLAB_TOKEN,
    FAKE_MODEL_KEY,
    artefacts_of,
    assert_failed_cleanly,
    audit_events,
    audit_names,
    checkpoints,
    executions,
    harness_failure,
    inject,
    run,
    run_artefact,
    state_of,
)
from tests.engineering.fault_injection import FaultInjector
from tests.engineering.run_support import BRANCH, RunEnv, git, make_run_env

HUMAN = ResumeOverride(by="Test Human", reason="the cause was fixed")


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    return make_run_env(tmp_path, db)


def daemon_down() -> SandboxError:
    return SandboxError(SandboxFailureCategory.DOCKER_UNAVAILABLE, "cannot connect to the daemon")


def diverge_remote(env: RunEnv) -> None:
    """Someone else pushes to the feature branch while the run works."""
    clone = env.tmp_path / "other-clone"
    subprocess.run(
        ["git", "clone", "-q", str(env.bare), str(clone)], check=True, capture_output=True
    )
    who = ["-c", "user.name=other", "-c", "user.email=other@example.invalid"]
    subprocess.run(["git", *who, "checkout", "-q", "-b", BRANCH], cwd=clone, check=True)
    (clone / "theirs.txt").write_text("someone else's work\n", encoding="utf-8")
    subprocess.run(["git", *who, "add", "-A"], cwd=clone, check=True)
    subprocess.run(["git", *who, "commit", "-q", "-m", "theirs"], cwd=clone, check=True)
    subprocess.run(
        ["git", "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}"],
        cwd=clone,
        check=True,
        capture_output=True,
    )


@dataclass
class Case:
    """One injected fault and what the matrix expects of it."""

    inject: Callable[[RunEnv, FaultInjector], None]
    category: str
    reason: str
    retryable: bool
    action: str
    retries: int = 0
    exhausted: bool = False
    started: bool = True
    needs_human: bool = True
    pushed_branch_expected: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


def no_image(env: RunEnv, _: FaultInjector) -> None:
    env.docker.image = None


def unlisted_project(env: RunEnv, _: FaultInjector) -> None:
    env.deps.allowed_projects = ["some/other-project"]


def own_branch(env: RunEnv) -> str:
    return f"{BRANCH}-{str(env.workflow_id)[:8]}"


def take_both_branches(env: RunEnv) -> None:
    git(env.bare, "branch", BRANCH, "main")
    git(env.bare, "branch", own_branch(env), "main")


CASES: dict[str, Case] = {
    # ----- 1: invalid input at the run (the repository is not one the factory may work on)
    "project not on the allowlist": Case(
        inject=unlisted_project,
        category="POLICY_VIOLATION",
        reason="SECURITY",
        retryable=False,
        action="ABORT",
        started=False,
    ),
    # ----- 5: OpenCode timeout
    "opencode timeout": Case(
        inject=lambda env, i: i.always(
            "harness",
            harness_failure(
                "OpenCode exceeded the 120s timeout and was killed",
                FailureCategory.TIMEOUT,
                status=CodingStatus.TIMEOUT,
                stdout="partial output before the kill",
            ),
        ),
        category="TIMEOUT",
        reason="HARNESS_TIMEOUT",
        retryable=True,
        action="HUMAN_INTERVENTION",
        retries=1,
        exhausted=True,
    ),
    # ----- 6: Docker
    "docker daemon unavailable": Case(
        inject=lambda env, i: i.always("docker.info", daemon_down()),
        category="DOCKER_FAILURE",
        reason="DAEMON_UNAVAILABLE",
        retryable=True,
        action="HUMAN_INTERVENTION",
        retries=1,
        exhausted=True,
        started=False,
    ),
    "docker image missing": Case(
        inject=no_image,
        category="DOCKER_FAILURE",
        reason="IMAGE_MISSING",
        retryable=False,
        action="FIX_CONFIG",
        started=False,
    ),
    "container keeps crashing": Case(
        inject=lambda env, i: i.always(
            "sandbox.baseline",
            SandboxError(SandboxFailureCategory.DOCKER_FAILURE, "container exited"),
        ),
        category="DOCKER_FAILURE",
        reason="CONTAINER_CRASHED",
        retryable=True,
        action="HUMAN_INTERVENTION",
        retries=1,
        exhausted=True,
    ),
    "container killed for memory": Case(
        inject=lambda env, i: i.always(
            "harness",
            harness_failure(
                "OpenCode exited 137",
                FailureCategory.COMMAND_FAILURE,
                exit_code=137,
                stderr="Killed\nsandbox status: OOM_KILLED",
            ),
        ),
        category="DOCKER_FAILURE",
        reason="OOM_KILLED",
        retryable=False,
        action="FIX_CONFIG",
    ),
    # ----- 7: GitLab authentication
    "invalid token": Case(
        inject=lambda env, i: i.always(
            "gitlab.verify_repository",
            AuthenticationFailedError(f"401 Unauthorized for token {FAKE_GITLAB_TOKEN}"),
        ),
        category="GITLAB_AUTH",
        reason="TOKEN_INVALID",
        retryable=False,
        action="FIX_CONFIG",
        started=False,
    ),
    "token rejected at clone": Case(
        inject=lambda env, i: i.always(
            "gitlab.clone_repository",
            AuthenticationFailedError(f"401 Unauthorized for token {FAKE_GITLAB_TOKEN}"),
        ),
        category="GITLAB_AUTH",
        reason="TOKEN_INVALID",
        retryable=False,
        action="FIX_CONFIG",
    ),
    "token without write scope at push": Case(
        inject=lambda env, i: i.always(
            "gitlab.push_branch", PermissionDeniedError(f"403 for {FAKE_GITLAB_TOKEN}: forbidden")
        ),
        category="GITLAB_AUTH",
        reason="PERMISSION_DENIED",
        retryable=False,
        action="FIX_CONFIG",
    ),
    # ----- 8: git conflict
    "push rejected": Case(
        inject=lambda env, i: i.fail("gitlab.push_branch", lambda: diverge_remote(env)),
        category="GIT_CONFLICT",
        reason="PUSH_REJECTED",
        retryable=False,
        action="HUMAN_INTERVENTION",
        pushed_branch_expected=True,  # the remote branch is someone else's commit, not ours
    ),
    "branch and fallback already exist": Case(
        inject=lambda env, i: take_both_branches(env),
        category="GIT_CONFLICT",
        reason="BRANCH_EXISTS",
        retryable=False,
        action="HUMAN_INTERVENTION",
        started=False,
        pushed_branch_expected=True,
    ),
    "clone fails for good": Case(
        inject=lambda env, i: i.always(
            "gitlab.clone_repository", GitCommandFailedError("fatal: clone failed")
        ),
        category="GIT_CONFLICT",
        reason="CLONE_FAILED",
        retryable=False,
        action="HUMAN_INTERVENTION",
    ),
}


def everything_stored(env: RunEnv, result: Any) -> str:
    """All text a run could have stored or returned, for the secret scan."""
    parts = [result.model_dump_json()]
    parts += [str(a.content) for a in artefacts_of_all(env)]
    parts += [str(e.event_metadata) for e in audit_events(env)]
    parts += [f"{c.error_message} {c.orchestrator_context}" for c in checkpoints(env)]
    parts += [str(x.error_message) for x in executions(env)]
    evidence = env.deps.evidence_dir
    if evidence is not None and evidence.exists():
        parts += [p.read_text(encoding="utf-8") for p in evidence.glob("*.json")]
    return "\n".join(parts)


def artefacts_of_all(env: RunEnv) -> list[Any]:
    from gtaf_factory.orchestrator.artefacts.service import ArtefactService

    return list(ArtefactService(env.db).get_for_workflow(env.workflow_id))


@pytest.mark.parametrize("name", sorted(CASES))
def test_each_failure_is_logged_categorised_preserved_and_bounded(env: RunEnv, name: str) -> None:
    case = CASES[name]
    injector, sleeps = inject(env, secrets=True)
    case.inject(env, injector)
    main_before = env.remote_heads()["main"]

    result = run(env)

    # logged, categorised, preserved, recoverable-or-escalated: the standard checklist
    assert_failed_cleanly(
        env,
        result,
        category=case.category,
        reason=case.reason,
        retryable=case.retryable,
        action=case.action,
        needs_human=case.needs_human,
        retries=case.retries,
        exhausted=case.exhausted,
        started=case.started,
    )
    # retry accounting: as many backoffs as retries, none for a category that must not retry
    assert len(sleeps) == case.retries
    if not case.retryable:
        assert sleeps == [] and result.retry_count == 0
    # the failure is in the audit trail with its category and the attempt it happened on
    assert ("run_failed" if case.started else "preflight_failed") in audit_names(env)
    if name == "project not on the allowlist":
        assert env.calls == []  # refused before any GitLab call, network or clone
    # nothing a failure may reach: no merge, approval or force-push call exists to be made
    assert not [c for c in env.calls if any(w in c for w in ("merge", "approve", "force"))]
    # nothing protected moved, nothing was forced, and no second branch name was tried
    heads = env.remote_heads()
    assert heads["main"] == main_before
    placed_by_the_test = {own_branch(env)} if name == "branch and fallback already exist" else set()
    assert set(heads) <= {"main", BRANCH} | placed_by_the_test
    if not case.pushed_branch_expected:
        assert set(heads) == {"main"}  # nothing of ours reached the remote
    elif name == "push rejected":
        assert heads[BRANCH] != result.commit_sha  # the remote still holds the other commit
    # no secret reached any record
    stored = everything_stored(env, result)
    assert FAKE_GITLAB_TOKEN not in stored and FAKE_MODEL_KEY not in stored
    # a run that got as far as the workspace left no workspace, container or patch-less evidence
    if case.started:
        assert artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)  # logs preserved
        assert run_artefact(env).content["status"] == "FAILED"
    # the story and design the run was given are untouched
    assert len(artefacts_of(env, ArtefactType.USER_STORY)) == 1
    assert len(artefacts_of(env, ArtefactType.DESIGN)) == 1


# ----- recovery once the cause is fixed -----


def resume(env: RunEnv) -> Any:
    return resume_engineering(
        env.workflow_id, deps=env.deps, options=EngineeringRunOptions(), override=HUMAN
    )


def test_after_the_image_is_built_the_refused_run_is_simply_run_again(env: RunEnv) -> None:
    image = env.docker.image
    injector, _ = inject(env)
    env.docker.image = None
    failed = run(env)
    assert failed.failure is not None and failed.failure["reason"] == "IMAGE_MISSING"
    # refused before it began: the workflow never left READY_FOR_IMPLEMENTATION, nothing to resume
    assert state_of(env).value == "READY_FOR_IMPLEMENTATION"

    env.docker.image = image  # a human builds the image
    result = run(env)

    assert result.status == "SUCCEEDED" and result.pushed is True
    assert state_of(env).value == "CI_RUNNING"
    assert BRANCH in env.remote_heads()


def test_resume_after_the_token_is_replaced(env: RunEnv) -> None:
    injector, _ = inject(env, secrets=True)
    injector.always("gitlab.clone_repository", AuthenticationFailedError("401 Unauthorized"))
    failed = run(env)
    assert failed.failure is not None and failed.failure["reason"] == "TOKEN_INVALID"
    assert set(env.remote_heads()) == {"main"}

    injector.faults.clear()  # a human issues a new token
    result = resume(env)

    assert result.status == "SUCCEEDED" and result.pushed is True
    assert state_of(env).value == "CI_RUNNING"
    # the failed run is kept as version 1; the new run is stored as the next version
    runs = sorted(artefacts_of(env, ArtefactType.ENGINEERING_RUN), key=lambda a: a.version)
    assert [(r.version, r.content["status"]) for r in runs] == [(1, "FAILED"), (2, "SUCCEEDED")]


def test_resume_after_the_daemon_is_started(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.always("sandbox.baseline", daemon_down())
    failed = run(env)
    assert failed.failure is not None and failed.failure["reason"] == "DAEMON_UNAVAILABLE"

    injector.faults.clear()  # Docker is started again
    result = resume(env)

    assert result.status == "SUCCEEDED" and state_of(env).value == "CI_RUNNING"


def test_after_the_conflicting_branches_are_removed_the_refused_run_is_simply_run_again(
    env: RunEnv,
) -> None:
    take_both_branches(env)  # somebody else's branches of the same names
    failed = run(env)
    assert failed.failure is not None and failed.failure["reason"] == "BRANCH_EXISTS"
    assert state_of(env).value == "READY_FOR_IMPLEMENTATION"

    git(env.bare, "branch", "-D", BRANCH, own_branch(env))  # a scratch remote
    result = run(env)

    assert result.status == "SUCCEEDED" and result.pushed is True
    assert env.remote_heads()[BRANCH] == result.commit_sha


def test_a_resume_without_a_named_human_is_refused_for_a_failure_that_needs_one(
    env: RunEnv,
) -> None:
    from gtaf_factory.orchestrator.engineer.resume import ResumeRefusedError

    injector, _ = inject(env)
    injector.always("gitlab.clone_repository", GitCommandFailedError("fatal: clone failed"))
    run(env)

    with pytest.raises(ResumeRefusedError):
        resume_engineering(env.workflow_id, deps=env.deps, options=EngineeringRunOptions())
    assert state_of(env).value == "FAILED"  # refused: nothing changed
