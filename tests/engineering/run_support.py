"""Shared setup for the ``run_engineering`` tests: a seeded workflow, the real GitLabService and
real git against a local bare "remote", a host-executing stand-in for the sandbox, and a
scripted coding harness. No Docker, no network, no model."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.harness import CodingHarness
from gtaf_factory.agents.engineer.models import (
    CodingResult,
    CodingStatus,
    CodingTask,
    FailureCategory,
    failed_result,
)
from gtaf_factory.engineering.local_remote import (
    LOCAL_PROJECT,
    create_fixture_remote,
    local_gitlab_service,
    local_gitlab_settings,
)
from gtaf_factory.engineering.seed import SeededWorkflow, load_dataset, seed_workflow
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.orchestrator.engineer.run import EngineeringDeps
from gtaf_factory.orchestrator.engineer.run_models import RepositoryConfig
from tests.engineering.conftest import FakeDockerCli, LocalSandbox, Recorder
from tests.policy_support import make_engine

FIXTURE_REPO = (
    Path(__file__).resolve().parents[2] / "gtaf_factory" / "evals" / "fixtures" / "reading_schedule"
)
BRANCH = "ai-factory/US-001-reschedule-a-missed-session"
RESCHEDULE = """

    def reschedule(self, session: ReadingSession, new_date: date, today: date) -> ReadingSession:
        if session.completed:
            raise ValueError("a completed session cannot be rescheduled")
        if new_date < today:
            raise ValueError("the new date must not be before today")
        session.scheduled_for = new_date
        return session
"""
RESCHEDULE_TESTS = """

def test_reschedule_moves_a_missed_session():
    schedule = ReadingSchedule()
    session = schedule.add_session("Missed", date(2026, 10, 1), 10)

    schedule.reschedule(session, date(2026, 10, 12), today=date(2026, 10, 10))

    assert schedule.list_sessions()[0].scheduled_for == date(2026, 10, 12)


def test_reschedule_rejects_past_dates_and_completed_sessions():
    schedule = ReadingSchedule()
    session = schedule.add_session("Missed", date(2026, 10, 1), 10)

    with pytest.raises(ValueError):
        schedule.reschedule(session, date(2026, 10, 9), today=date(2026, 10, 10))
    schedule.mark_completed(session)
    with pytest.raises(ValueError):
        schedule.reschedule(session, date(2026, 10, 12), today=date(2026, 10, 10))
"""


def feature_files(repo: Path) -> dict[str, str]:
    """What a well-behaved agent would write for the seeded story."""
    return {
        "app.py": (repo / "app.py").read_text(encoding="utf-8") + RESCHEDULE,
        "test_app.py": (repo / "test_app.py").read_text(encoding="utf-8") + RESCHEDULE_TESTS,
    }


class ScriptedHarness(CodingHarness):
    """Stands in for the coding agent: writes the given files (or runs ``act``) in the repo."""

    name = "scripted"

    def __init__(
        self,
        files: dict[str, str] | Callable[[Path], dict[str, str]] | None = feature_files,
        *,
        act: Callable[[Path], None] | None = None,
        status: CodingStatus = CodingStatus.SUCCESS,
        category: FailureCategory | None = None,
        reported: list[str] | None = None,
        input_tokens: int = 1200,
        output_tokens: int = 80,
        cost: float | None = 0.0123,
    ) -> None:
        self._files = files
        self._act = act
        self._status = status
        self._category = category
        self._reported = reported
        self._tokens = (input_tokens, output_tokens)
        self._cost = cost
        self.calls: list[tuple[CodingTask, Path]] = []
        self.environ_names: list[str] = []
        self.git_config: str = ""

    def run(self, task: CodingTask, workspace: Path) -> CodingResult:
        self.calls.append((task, workspace))
        self.environ_names = sorted(os.environ)
        self.git_config = (workspace / ".git" / "config").read_text(encoding="utf-8")
        if self._status is not CodingStatus.SUCCESS:
            return failed_result(
                task,
                harness_name=self.name,
                status=self._status,
                category=self._category or FailureCategory.UNKNOWN,
                reason="scripted failure",
            )
        files = self._files(workspace) if callable(self._files) else dict(self._files or {})
        for rel, text in files.items():
            target = workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        if self._act is not None:
            self._act(workspace)
        ended = datetime.now(UTC)
        return CodingResult(
            status=CodingStatus.SUCCESS,
            exit_code=0,
            stdout="scripted agent output",
            started_at=ended - timedelta(seconds=2),
            ended_at=ended,
            duration_seconds=2.0,
            changed_files=list(self._reported if self._reported is not None else files),
            model=task.model,
            provider=task.provider,
            input_tokens=self._tokens[0],
            output_tokens=self._tokens[1],
            estimated_cost_usd=self._cost,
            harness_name=self.name,
        )


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def heads(bare: Path) -> dict[str, str]:
    out = git(bare, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
    return {line.split()[0]: line.split()[1] for line in out.splitlines() if line.strip()}


@dataclass
class RunEnv:
    tmp_path: Path
    db: Session
    bare: Path
    seeded: SeededWorkflow
    deps: EngineeringDeps
    sandbox: LocalSandbox
    docker: FakeDockerCli
    harness: ScriptedHarness
    calls: list[str] = field(default_factory=list)

    @property
    def workflow_id(self) -> uuid.UUID:
        return self.seeded.workflow_id

    def remote_heads(self) -> dict[str, str]:
        return heads(self.bare)

    def run_dirs(self) -> list[Path]:
        root = self.deps.workspaces.root
        return [p for p in root.glob("*/*")] if root.exists() else []


@dataclass(frozen=True)
class Attach:
    """Attach to what an earlier process left (a recovery test): the bare remote, and the
    workflow it was working on. The workspace root is ``tmp_path / "ws"`` as always."""

    bare: Path
    workflow_id: uuid.UUID


def _seeded_from_database(db: Session, workflow_id: uuid.UUID) -> SeededWorkflow:
    from sqlalchemy import select

    from gtaf_factory.database.models.artefact import Artefact, ArtefactType
    from gtaf_factory.database.models.workflow import Workflow

    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    rows = list(db.scalars(select(Artefact).where(Artefact.workflow_id == workflow_id)))

    def latest(kind: ArtefactType) -> Artefact:
        return max((a for a in rows if a.type == kind), key=lambda a: a.version)

    return SeededWorkflow(workflow, latest(ArtefactType.USER_STORY), latest(ArtefactType.DESIGN))


def make_run_env(
    tmp_path: Path,
    db: Session,
    *,
    harness: ScriptedHarness | None = None,
    repo_overrides: dict[str, str] | None = None,
    allowed: Collection[str] | None = None,
    repository: RepositoryConfig | None = None,
    attach: Attach | None = None,
) -> RunEnv:
    if attach is None:
        source = tmp_path / "source"
        shutil.copytree(FIXTURE_REPO, source)
        for rel, text in (repo_overrides or {}).items():
            (source / rel).write_text(text, encoding="utf-8")
        bare = create_fixture_remote(source, tmp_path / "remote-root")
    else:
        bare = attach.bare
    workspaces = WorkspaceManager(tmp_path / "ws")
    policy = make_engine()
    settings = local_gitlab_settings(str(workspaces.root))
    gitlab = local_gitlab_service(bare, settings, policy)
    sandbox = LocalSandbox(policy, workspaces.root)
    docker = FakeDockerCli()
    calls: list[str] = []
    harness = harness or ScriptedHarness(lambda ws: feature_files(ws))
    if attach is None:
        seeded = seed_workflow(db, load_dataset())
    else:
        seeded = _seeded_from_database(db, attach.workflow_id)
    deps = EngineeringDeps(
        db=db,
        gitlab=Recorder(gitlab, calls, "gitlab"),  # type: ignore[arg-type]
        runner=sandbox,
        policy=policy,
        workspaces=workspaces,
        harness=harness,
        repository=repository
        or RepositoryConfig(
            name=LOCAL_PROJECT,
            base_branch="main",
            test_command=["pytest", "-q", "-rA", "-p", "no:cacheprovider"],
        ),
        allowed_projects=[LOCAL_PROJECT] if allowed is None else allowed,
        model="openrouter/test-model",
        task_timeout_seconds=120,
        docker_cli=docker,
        known_secrets=[
            settings.gitlab_read_token.get_secret_value(),
            settings.gitlab_write_token.get_secret_value(),
            settings.gitlab_mr_token.get_secret_value(),
        ],
    )
    return RunEnv(tmp_path, db, bare, seeded, deps, sandbox, docker, harness, calls)
