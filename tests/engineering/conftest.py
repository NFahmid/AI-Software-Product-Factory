"""Fixtures for the pipeline unit tests: the real ``GitLabService`` and real git against a
local bare "remote", a fake GitLab API, and a host-executing stand-in for ``DockerRunner``.

Nothing here needs Docker or the network. The stand-in runner applies the same policy
check as the real runner and executes the argv on the host, so the pipeline's real
behaviour (git, commit guard, integrity checks, path checks) is exercised end to end.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.session import engine as db_engine
from gtaf_factory.engineering.controlled_change import ControlledChangePipeline
from gtaf_factory.engineering.models import ChangeSpec, ControlledChangeRequest
from gtaf_factory.engineering.modifiers import Modifier, ModifierPlan, builtin_modifier
from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.integrations.gitlab.api_client import BranchApiInfo, GitLabClients
from gtaf_factory.integrations.gitlab.errors import RepositoryNotFoundError
from gtaf_factory.integrations.gitlab.git_runner import GitRunner
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.policy_engine import PolicyViolationError as EnginePolicyViolation
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.sandbox.models import AppliedLimits, SandboxResult, SandboxSpec, SandboxStatus
from gtaf_factory.sandbox.policies import NetworkMode, SandboxPolicy
from tests.integrations.gitlab.unit.conftest import (
    FakeApi,
    FakeGitLab,
    RecordingSink,
    git,
    make_project,
    make_settings,
)
from tests.policy_support import RecordingSink as PolicySink
from tests.policy_support import make_engine

PROJECT = "group/proj"

APP_PY = '''"""A tiny reading schedule tracker used as a demo target for the AI Product Factory."""

from dataclasses import dataclass
from datetime import date


@dataclass
class ReadingSession:
    title: str
    scheduled_for: date
    pages: int
    completed: bool = False


class ReadingSchedule:
    def __init__(self) -> None:
        self._sessions: list[ReadingSession] = []

    def add_session(self, title: str, scheduled_for: date, pages: int) -> ReadingSession:
        if not title.strip():
            raise ValueError("title must not be empty")
        if pages <= 0:
            raise ValueError("pages must be positive")
        session = ReadingSession(title=title.strip(), scheduled_for=scheduled_for, pages=pages)
        self._sessions.append(session)
        return session

    def list_sessions(self) -> list[ReadingSession]:
        return sorted(self._sessions, key=lambda s: s.scheduled_for)

    def mark_completed(self, session: ReadingSession) -> None:
        session.completed = True

    def missed_sessions(self, today: date) -> list[ReadingSession]:
        return [s for s in self.list_sessions() if not s.completed and s.scheduled_for < today]
'''

TEST_APP_PY = """from datetime import date

import pytest

from app import ReadingSchedule


def test_add_and_list_sessions_ordered_by_date():
    schedule = ReadingSchedule()
    schedule.add_session("Book B", date(2026, 10, 10), 20)
    schedule.add_session("Book A", date(2026, 10, 5), 30)

    assert [s.title for s in schedule.list_sessions()] == ["Book A", "Book B"]


def test_add_session_rejects_invalid_input():
    schedule = ReadingSchedule()

    with pytest.raises(ValueError):
        schedule.add_session("  ", date(2026, 10, 1), 10)
"""

SEED_FILES = {
    "README.md": "# demo\n",
    "AGENTS.md": "rules\n",
    "app.py": APP_PY,
    "test_app.py": TEST_APP_PY,
}


@pytest.fixture(autouse=True)
def _reset_redactor() -> Iterator[None]:
    default_redactor.clear()
    yield
    default_redactor.clear()


def heads(bare: Path) -> dict[str, str]:
    """branch -> sha for every ref in the bare "remote"."""
    out = git(bare, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
    return {line.split()[0]: line.split()[1] for line in out.splitlines() if line.strip()}


def seed_remote(tmp_path: Path, files: dict[str, bytes | str] | None = None) -> Path:
    bare = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    bare.mkdir()
    seed.mkdir()
    git(bare, "init", "--bare", "-b", "main")
    git(seed, "init", "-b", "main")
    for name, content in (files or SEED_FILES).items():
        data = content.encode() if isinstance(content, str) else content
        target = seed / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    git(seed, "add", "-A")
    git(seed, "commit", "-m", "initial")
    git(seed, "push", str(bare), "main")
    return bare


class BareBackedApi(FakeApi):
    """``FakeApi`` whose ``get_branch`` reports the real SHA from the local bare repo."""

    def __init__(self, role: str, state: FakeGitLab, bare: Path) -> None:
        super().__init__(role, state)
        self.bare = bare

    def get_branch(self, project_id: int, branch: str) -> BranchApiInfo:
        self.state.calls.append(f"{self.role}.get_branch")
        try:
            sha = git(self.bare, "rev-parse", "--verify", f"refs/heads/{branch}")
        except subprocess.CalledProcessError:
            raise RepositoryNotFoundError("branch 404") from None
        return BranchApiInfo(name=branch, protected=branch == "main", commit_sha=sha)


class Recorder:
    """Records the name of every public method called on the wrapped object."""

    def __init__(self, target: Any, log: list[str], prefix: str) -> None:
        self._target = target
        self._log = log
        self._prefix = prefix

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._target, name)
        if name.startswith("_") or not callable(attr):
            return attr

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self._log.append(f"{self._prefix}.{name}")
            return attr(*args, **kwargs)

        return wrapper


class LocalSandbox:
    """Stand-in for ``DockerRunner``: policy-checked, but the argv runs on the host.

    ``python3`` and ``pytest`` are mapped to the test interpreter. Mirrors the real
    runner's contract: a policy denial raises ``SandboxError(POLICY_VIOLATION)``;
    outcomes of the command (exit code, timeout) come back as ``SandboxResult``.
    """

    def __init__(self, engine: PolicyEngine, root: Path) -> None:
        self.engine = engine
        self.policy = SandboxPolicy(workspace_root=root, timeout_seconds=600)
        self.specs: list[SandboxSpec] = []
        self.contexts: list[str] = []
        self.hook: Callable[[SandboxSpec], None] | None = None
        self.removed_containers: list[str] = []

    @staticmethod
    def _argv(command: list[str]) -> list[str]:
        exe = command[0]
        if exe in {"python3", "python"}:
            return [sys.executable, *command[1:]]
        if exe == "pytest":
            return [sys.executable, "-m", "pytest", *command[1:]]
        return command

    def run(self, spec: SandboxSpec, *, context: Any = "validation") -> SandboxResult:
        try:
            self.engine.check_command(
                list(spec.command), context=context, workflow_id=spec.workflow_id
            )
        except EnginePolicyViolation as exc:
            raise SandboxError(
                SandboxFailureCategory.POLICY_VIOLATION,
                exc.message,
                details={**exc.details, "rule_id": exc.rule_id},
            ) from None
        self.specs.append(spec)
        self.contexts.append(context)
        if self.hook is not None:
            self.hook(spec)
        started = datetime.now(UTC)
        timed_out = False
        try:
            done = subprocess.run(
                self._argv(spec.command),
                cwd=spec.workspace_path,
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                    **spec.env,
                },
                capture_output=True,
                text=True,
                timeout=spec.timeout_seconds or 120,
                check=False,
            )
            code, out, err = done.returncode, done.stdout, done.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out, code = True, 137
            out = (exc.stdout or b"").decode() if isinstance(exc.stdout, bytes) else ""
            err = ""
        status = (
            SandboxStatus.TIMED_OUT
            if timed_out
            else SandboxStatus.COMPLETED
            if code == 0
            else SandboxStatus.FAILED
        )
        name = f"ai-factory-{spec.workflow_id}-{spec.run_id}-{uuid.uuid4().hex[:8]}"
        self.removed_containers.append(name)
        return SandboxResult(
            workflow_id=spec.workflow_id,
            run_id=spec.run_id,
            status=status,
            exit_code=code,
            timed_out=timed_out,
            oom_killed=False,
            stdout=out,
            stderr=err,
            stdout_truncated=False,
            stderr_truncated=False,
            started_at=started,
            completed_at=datetime.now(UTC),
            duration_seconds=0.01,
            container_name=name,
            container_id="0123456789ab",
            image=self.policy.image,
            image_id="sha256:" + "ab" * 32,
            network_mode=spec.network_mode or NetworkMode.NONE,
            applied_limits=AppliedLimits(
                memory="2g",
                memory_bytes=2 * 1024**3,
                cpus=2.0,
                pids=256,
                timeout_seconds=spec.timeout_seconds or 600,
                nofile=1024,
                fsize_bytes=512 * 1024**2,
                tmpfs_size="256m",
                max_workspace_bytes=1024**3,
            ),
            git_read_only=bool(spec.git_read_only),
            container_removed=True,
        )


class FakeDockerCli:
    """Just enough docker CLI for preflight and cleanup checks."""

    def __init__(self) -> None:
        self.info_error: SandboxError | None = None
        self.image: dict[str, Any] | None = {
            "Config": {"Labels": {"ai-factory.sandbox.image": "true"}}
        }
        self.rows: list[dict[str, str]] = []
        self.calls: list[str] = []

    def run(self, args: Any, **_: Any) -> Any:
        self.calls.append(f"run:{args[0]}")
        if self.info_error is not None:
            raise self.info_error
        return None

    def inspect_image(self, image: str) -> dict[str, Any] | None:
        self.calls.append("inspect_image")
        return self.image

    def list_labelled(self, label: str) -> list[dict[str, str]]:
        self.calls.append(f"list_labelled:{label}")
        return list(self.rows)

    def remove(self, name: str) -> None:
        self.calls.append(f"remove:{name}")


@dataclass
class Env:
    tmp_path: Path
    bare: Path
    state: FakeGitLab
    engine: PolicyEngine
    gitlab: Any
    runner: LocalSandbox
    cli: FakeDockerCli
    sink: RecordingSink
    workspaces: WorkspaceManager
    engine_sink: PolicySink
    calls: list[str] = field(default_factory=list)
    counter: int = 0

    def request(self, **overrides: Any) -> ControlledChangeRequest:
        self.counter += 1
        values: dict[str, Any] = {
            "workflow_id": f"wf-{self.counter}",
            "story_id": f"US-9{self.counter:05d}",
            "title": "smoke-check",
            "change": ChangeSpec(),
            "validation_command": ["pytest", "-q", "-rA", "-p", "no:cacheprovider"],
        }
        values.update(overrides)
        return ControlledChangeRequest(**values)

    def pipeline(self, **overrides: Any) -> ControlledChangePipeline:
        kwargs: dict[str, Any] = {
            "target_project": PROJECT,
            "allowed_projects": [PROJECT],
            "docker_cli": self.cli,
            "selfcheck_env": {},
            "bot_name": "ai-factory-bot",
        }
        kwargs.update(overrides)
        return ControlledChangePipeline(
            Recorder(self.gitlab, self.calls, "gitlab"),  # type: ignore[arg-type]
            self.runner,
            self.engine,
            self.workspaces,
            self.sink,
            **kwargs,
        )

    def run(
        self,
        *,
        modifier: Modifier = builtin_modifier,
        pipeline: dict[str, Any] | None = None,
        **overrides: Any,
    ) -> Any:
        built = self.pipeline(modifier=modifier, **(pipeline or {}))
        return built.run(self.request(**overrides))

    def engine_events(self):
        return self.engine_sink.events

    def remote_heads(self) -> dict[str, str]:
        return heads(self.bare)

    def workspace_dirs(self) -> list[Path]:
        root = self.workspaces.root
        return [p for p in root.glob("*/*")] if root.exists() else []


def make_env(tmp_path: Path, files: dict[str, bytes | str] | None = None) -> Env:
    bare = seed_remote(tmp_path, files)
    state = FakeGitLab(project=make_project(bare.as_uri()))
    settings = make_settings(tmp_path)
    engine_sink = PolicySink()
    engine = make_engine(audit_sink=engine_sink)
    sink = RecordingSink()
    clients = GitLabClients(
        read=BareBackedApi("read", state, bare),
        write=BareBackedApi("write", state, bare),
        mr=BareBackedApi("mr", state, bare),
    )
    gitlab = GitLabService(
        settings,
        policy=engine,
        audit_sink=sink,
        clients=clients,
        git_runner=GitRunner(timeout_seconds=60, allow_local_transport=True),
    )
    workspaces = WorkspaceManager(tmp_path / "ws")
    return Env(
        tmp_path=tmp_path,
        bare=bare,
        state=state,
        engine=engine,
        gitlab=gitlab,
        runner=LocalSandbox(engine, workspaces.root),
        cli=FakeDockerCli(),
        sink=sink,
        workspaces=workspaces,
        engine_sink=engine_sink,
    )


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


def scripted(code: str, *, paths: set[str] | None = None, additions: int | None = None) -> Modifier:
    """A modifier running ``python3 -c <code>`` (the stand-in for a misbehaving agent)."""

    def modifier(request: ControlledChangeRequest, repo_path: Path) -> ModifierPlan:
        return ModifierPlan(
            argv=["python3", "-c", code],
            paths=frozenset(paths) if paths is not None else None,
            additions=additions,
        )

    return modifier


def argv_modifier(argv: list[str]) -> Modifier:
    def modifier(request: ControlledChangeRequest, repo_path: Path) -> ModifierPlan:
        return ModifierPlan(argv=list(argv))

    return modifier


@pytest.fixture()
def db() -> Iterator[Session]:
    """A database session whose work (including commits) is rolled back after the test."""
    connection = db_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()
