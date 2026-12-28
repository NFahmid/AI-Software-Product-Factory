"""``GitLabDiffSource`` against the real GitLab integration service and real git (a local bare
remote), and ``FakeDiffSource`` against the same contract.

The contract: a diff of exactly the commit the engineering run recorded, within the byte budget
with its incompleteness stated, and every failure a categorised ``DiffUnavailableError``. Read-only:
nothing is pushed, committed or created, and the workspace is gone afterwards.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.integrations.gitlab.errors import (
    AuthenticationFailedError,
    GitLabTimeoutError,
    NetworkError,
    PermissionDeniedError,
    RateLimitedError,
    RepositoryNotFoundError,
)
from gtaf_factory.integrations.gitlab.models import DiffResult
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.review import (
    DiffFailureReason,
    DiffUnavailableError,
    GitLabDiffSource,
)
from tests.engineering.conftest import Recorder
from tests.engineering.run_support import BRANCH, RunEnv, git, heads, make_run_env
from tests.fakes.diff_source import FakeDiffSource

ROOT = Path(__file__).resolve().parents[2]
IDENTITY = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")


def push_feature_commit(bare: Path, tmp: Path, files: dict[str, str], tag: str) -> str:
    """A commit on the feature branch of the bare remote (made outside the system under test)."""
    work = tmp / f"work-{tag}"
    git(tmp, "clone", "--quiet", str(bare), str(work))
    remote = heads(bare)
    if BRANCH in remote:
        git(work, "checkout", "--quiet", "-B", BRANCH, f"origin/{BRANCH}")
    else:
        git(work, "checkout", "--quiet", "-b", BRANCH)
    for name, text in files.items():
        (work / name).write_text(text, encoding="utf-8")
    git(work, "add", "-A")
    git(work, *IDENTITY, "commit", "--quiet", "-m", f"change {tag}")
    git(work, "push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}")
    return git(work, "rev-parse", "HEAD")


def engineering_run(env: RunEnv, **overrides: Any) -> Artefact:
    content: dict[str, Any] = {
        "schema": "engineering-run/2",
        "iteration": 1,
        "status": "SUCCEEDED",
        "story_id": "US-001",
        "branch": BRANCH,
        "traceability": {"story_artefact_id": str(env.seeded.story.artefact_id)},
    }
    content.update(overrides)
    return ArtefactService(env.db).create(
        env.workflow_id,
        ArtefactType.ENGINEERING_RUN,
        content,
        produced_by="engineering_run",
    )


class Contract:
    """What the two implementations share, so one suite runs against both."""

    def diff(self, run: Artefact, max_bytes: int = 200_000) -> DiffResult:
        raise NotImplementedError


@dataclass
class RealWorld(Contract):
    env: RunEnv
    source: GitLabDiffSource
    calls: list[str]
    tmp: Path
    head: str  # the commit on the feature branch

    def run(self, **overrides: Any) -> Artefact:
        return engineering_run(self.env, commit_sha=self.head, **overrides)

    def diff(self, run: Artefact, max_bytes: int = 200_000) -> DiffResult:
        return self.source.get_diff(self.env.workflow_id, run, max_bytes)

    def stale_run(self) -> Artefact:
        """A run whose recorded commit is no longer the branch head."""
        old = self.head
        self.head = push_feature_commit(self.env.bare, self.tmp, {"extra.py": "x = 1\n"}, "later")
        return engineering_run(self.env, commit_sha=old)

    def big_change(self) -> Artefact:
        text = "".join(f"value_{i} = {i}\n" for i in range(4000))
        self.head = push_feature_commit(self.env.bare, self.tmp, {"big.py": text}, "big")
        return engineering_run(self.env, commit_sha=self.head)


@dataclass
class FakeWorld(Contract):
    env: RunEnv
    source: FakeDiffSource
    head: str = "c" * 40

    def run(self, **overrides: Any) -> Artefact:
        return engineering_run(self.env, commit_sha=self.head, **overrides)

    def diff(self, run: Artefact, max_bytes: int = 200_000) -> DiffResult:
        return self.source.get_diff(self.env.workflow_id, run, max_bytes)

    def stale_run(self) -> Artefact:
        self.source = FakeDiffSource(head_sha="d" * 40)
        return engineering_run(self.env, commit_sha=self.head)

    def big_change(self) -> Artefact:
        from gtaf_factory.integrations.gitlab.models import DiffStatus, FileDiff

        patch = "".join(f"+value_{i} = {i}\n" for i in range(4000))
        big = FileDiff(
            path="big.py", status=DiffStatus.ADDED, additions=4000, deletions=0, patch=patch
        )
        self.source = FakeDiffSource([*self.source._files, big])
        return engineering_run(self.env, commit_sha=self.head)


@pytest.fixture(params=["real", "fake"])
def world(request: pytest.FixtureRequest, tmp_path: Path, db: Session):
    env = make_run_env(tmp_path, db)
    if request.param == "fake":
        return FakeWorld(env, FakeDiffSource())
    calls: list[str] = []
    source = GitLabDiffSource(Recorder(env.deps.gitlab, calls, "gitlab"), env.deps.workspaces, db)  # type: ignore[arg-type]
    head = push_feature_commit(
        env.bare,
        tmp_path,
        # the seed checkout is removed once it is pushed: read the base file from the remote
        {"app.py": git(env.bare, "show", "HEAD:app.py") + "\n\n# x\n"},
        "one",
    )
    return RealWorld(env, source, calls, tmp_path, head)


# ----- the shared contract ---------------------------------------------------------------------


def test_the_diff_is_of_exactly_the_commit_the_run_recorded(world) -> None:
    run = world.run()

    diff = world.diff(run)

    assert diff.head_sha == run.content["commit_sha"]
    assert diff.files and diff.files_changed == len(diff.files)
    assert not diff.truncated and diff.omitted_files == []
    assert all(f.patch for f in diff.files)  # complete patches
    assert diff.max_bytes == 200_000


def test_a_branch_head_that_is_not_the_runs_commit_is_refused(world) -> None:
    run = world.stale_run()

    with pytest.raises(DiffUnavailableError) as raised:
        world.diff(run)

    assert raised.value.reason is DiffFailureReason.HEAD_MISMATCH
    assert not raised.value.retryable  # retrying cannot change where the branch is
    assert "refusing a diff of code that CI did not check" in str(raised.value) or (
        "not the run's commit" in str(raised.value)
    )


def test_the_byte_budget_is_respected_and_an_incomplete_diff_says_so(world) -> None:
    run = world.big_change()

    full = world.diff(run, max_bytes=500_000)
    cut = world.diff(run, max_bytes=2_000)

    assert not full.truncated and full.omitted_files == []
    patch_bytes = sum(len(f.patch.encode("utf-8")) for f in cut.files)
    assert patch_bytes <= 2_000
    assert cut.truncated and cut.max_bytes == 2_000
    big = next(f for f in cut.files if f.path == "big.py")
    assert big.patch_truncated  # the large file is the one that did not fit
    assert {f.path for f in cut.files} == {f.path for f in full.files}  # the list stays complete
    assert cut.head_sha == full.head_sha


def test_a_run_that_recorded_no_commit_has_no_diff(world) -> None:
    run = engineering_run(world.env)  # no commit_sha at all

    with pytest.raises(DiffUnavailableError) as raised:
        world.diff(run)

    assert raised.value.reason is DiffFailureReason.RUN_RECORD_INCOMPLETE


# ----- the failure categories (both implementations raise the same type) --------------------------

ERRORS: list[tuple[Exception, DiffFailureReason, bool]] = [
    (PermissionDeniedError("403 forbidden"), DiffFailureReason.PERMISSION_DENIED, False),
    (AuthenticationFailedError("401"), DiffFailureReason.PERMISSION_DENIED, False),
    (RepositoryNotFoundError("404"), DiffFailureReason.REPOSITORY_NOT_FOUND, False),
    (RateLimitedError("429"), DiffFailureReason.TRANSIENT, True),
    (GitLabTimeoutError("timed out"), DiffFailureReason.TRANSIENT, True),
    (NetworkError("connection reset"), DiffFailureReason.TRANSIENT, True),
]


@pytest.mark.parametrize(("error", "reason", "retryable"), ERRORS, ids=lambda v: type(v).__name__)
def test_gitlab_errors_are_categorised(
    tmp_path: Path, db: Session, error: Exception, reason: DiffFailureReason, retryable: bool
) -> None:
    env = make_run_env(tmp_path, db)
    head = push_feature_commit(env.bare, tmp_path, {"app.py": "x = 1\n"}, "one")
    # The clone fails and so does the API fallback a temporary clone failure tries
    # (the fallback itself is covered in test_gitlab_diff_api_fallback.py).
    failing = _Failing(env.deps.gitlab, ("clone_repository", "get_diff_via_api"), error)
    source = GitLabDiffSource(failing, env.deps.workspaces, db)  # type: ignore[arg-type]
    run = engineering_run(env, commit_sha=head)

    with pytest.raises(DiffUnavailableError) as raised:
        source.get_diff(env.workflow_id, run, 100_000)

    assert raised.value.reason is reason and raised.value.retryable is retryable
    assert raised.value.__cause__ is error
    # no workspace is left behind, whatever went wrong
    assert env.run_dirs() == []


@pytest.mark.parametrize(("error", "reason", "retryable"), ERRORS, ids=lambda v: type(v).__name__)
def test_the_fake_raises_the_same_kind_of_failure(
    tmp_path: Path, db: Session, error: Exception, reason: DiffFailureReason, retryable: bool
) -> None:
    env = make_run_env(tmp_path, db)
    wrapped = DiffUnavailableError(reason, str(error), retryable=retryable)
    fake = FakeDiffSource(failures=[wrapped])

    with pytest.raises(DiffUnavailableError) as raised:
        fake.get_diff(env.workflow_id, engineering_run(env, commit_sha="c" * 40), 1000)

    assert (raised.value.reason, raised.value.retryable) == (reason, retryable)


# ----- the real adapter only ----------------------------------------------------------------------


def test_a_branch_that_is_not_on_the_remote_is_reported_as_such(
    tmp_path: Path, db: Session
) -> None:
    env = make_run_env(tmp_path, db)
    source = GitLabDiffSource(env.deps.gitlab, env.deps.workspaces, db)  # type: ignore[arg-type]
    run = engineering_run(env, commit_sha="a" * 40)  # nothing was ever pushed

    with pytest.raises(DiffUnavailableError) as raised:
        source.get_diff(env.workflow_id, run, 100_000)

    assert raised.value.reason is DiffFailureReason.BRANCH_NOT_FOUND
    assert env.run_dirs() == []  # refused before anything was cloned


def test_the_adapter_only_reads(tmp_path: Path, db: Session) -> None:
    env = make_run_env(tmp_path, db)
    calls: list[str] = []
    source = GitLabDiffSource(Recorder(env.deps.gitlab, calls, "gitlab"), env.deps.workspaces, db)  # type: ignore[arg-type]
    head = push_feature_commit(env.bare, tmp_path, {"app.py": "x = 1\n"}, "one")
    before = heads(env.bare)

    source.get_diff(env.workflow_id, engineering_run(env, commit_sha=head), 100_000)

    assert heads(env.bare) == before  # nothing pushed, nothing created, nothing moved
    assert calls == [
        "gitlab.verify_repository",
        "gitlab.get_remote_ref_sha",
        "gitlab.clone_repository",
        "gitlab.checkout_base_branch",
        "gitlab.create_feature_branch",
        "gitlab.get_diff",
    ]
    assert env.run_dirs() == []  # the disposable workspace was removed


def test_a_run_on_its_own_branch_is_diffed_from_that_branch(tmp_path: Path, db: Session) -> None:
    """The usual name is someone else's branch here, so the Reviewer must not read it."""
    env = make_run_env(tmp_path, db)
    head = push_feature_commit(env.bare, tmp_path, {"feature.txt": "mine"}, "mine")
    own = f"{BRANCH}-{str(env.workflow_id)[:8]}"
    git(env.bare, "branch", own, head)
    push_feature_commit(env.bare, tmp_path, {"theirs.txt": "other work"}, "theirs")
    source = GitLabDiffSource(env.deps.gitlab, env.deps.workspaces, db)  # type: ignore[arg-type]

    run = engineering_run(env, commit_sha=head, branch=own)
    diff = source.get_diff(env.workflow_id, run, 100_000)

    assert diff.head_sha == head
    assert {f.path for f in diff.files} == {"feature.txt"}


def test_a_failure_inside_the_workspace_still_removes_it(tmp_path: Path, db: Session) -> None:
    env = make_run_env(tmp_path, db)
    head = push_feature_commit(env.bare, tmp_path, {"app.py": "x = 1\n"}, "one")
    source = GitLabDiffSource(
        _Failing(env.deps.gitlab, "get_diff", RuntimeError("boom")),  # type: ignore[arg-type]
        env.deps.workspaces,
        db,
    )

    with pytest.raises(RuntimeError):
        source.get_diff(env.workflow_id, engineering_run(env, commit_sha=head), 100_000)

    assert env.run_dirs() == []


def test_the_adapter_has_no_write_credential_or_write_operation() -> None:
    """The module may mention only read operations: no commit, push, branch deletion, merge
    request or approval, and no token or credential of any kind."""
    source = (ROOT / "gtaf_factory" / "orchestrator" / "review" / "gitlab_diff.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
    }
    used_methods = {n for n in names if isinstance(n, str)}
    forbidden = {
        "commit_changes",
        "push_branch",
        "create_draft_merge_request",
        "approve",
        "merge",
        "delete_branch",
        "get_token_scopes",
        "token_scopes",
    }
    assert not used_methods & forbidden
    code = "\n".join(
        line for line in source.splitlines() if not line.strip().startswith(("#", '"""'))
    )
    for word in ("gitlab_token", "write_token", "mr_token", "read_token", "password"):
        assert word not in code
    imports = {a.module for a in ast.walk(tree) if isinstance(a, ast.ImportFrom) and a.module}
    assert not {m for m in imports if m.startswith(("gtaf_factory.integrations.gitlab.config",))}


def test_the_reviewer_agent_package_cannot_reach_gitlab() -> None:
    for path in (ROOT / "gtaf_factory" / "agents" / "reviewer").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "gtaf_factory.integrations.gitlab" not in text and "GitLabDiffSource" not in text


class _Failing:
    """Delegates to the real service, except that the named operation(s) raise."""

    def __init__(self, target: Any, operation: str | tuple[str, ...], error: Exception) -> None:
        self._target = target
        self._operations = (operation,) if isinstance(operation, str) else operation
        self._error = error

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name in self._operations:

            def boom(*args: Any, **kwargs: Any) -> Any:
                raise self._error

            return boom
        return getattr(self._target, name)
