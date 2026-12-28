"""The stack gate: a repository needs a tech stack the sandbox lacks, and a person decides.

Real: the detector, the registry (a throwaway copy of ``sandbox/``), the proposal files and their
checks, the database. Fake: the model, GitLab (a local folder stands in for the clone) and the
Docker sandbox. Nothing here builds an image or touches the real ``sandbox/`` folder.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session

import gtaf_factory.cli.stack_gate as gate
from gtaf_factory.agents.stack.agent import StackAgent
from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.cli.stack_gate import StackOutcome, stack_gate
from gtaf_factory.database.models.stack_proposal import StackProposalStatus
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.repo_profile.service import StackOnboardingRequired
from gtaf_factory.orchestrator.stacks.onboarding import StackOnboardingService
from gtaf_factory.orchestrator.stacks.service import StackProposalService
from gtaf_factory.prompts.stack.v1 import EXAMPLE_TOOLCHAIN
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.stacks import get_registry, reset_registry_cache
from tests.cli.support import ENTER
from tests.fakes.llm_provider import FakeLLMProvider
from tests.validation_engine.support import FakeSandbox, sandbox_result

REQUIRED = StackOnboardingRequired("group/app", ["Go"])
PYPROJECT = "[project]" + chr(10) + 'name = "a"' + chr(10)


class FakeGitLab:
    def __init__(self, repo: Path) -> None:
        self._repo = repo

    def verify_repository(self, workflow_id: str, *, force_refresh: bool = False) -> Any:
        return SimpleNamespace(path_with_namespace="group/app", base_branch="main")

    def get_remote_ref_sha(self, workflow_id: str, ref: str) -> str:
        return "abc123"

    def clone_repository(self, workspace: Any, *, depth: int | None = None) -> Any:
        return SimpleNamespace(repo_path=self._repo, base_commit_sha="abc123")


class FakeWorkspaces:
    @contextmanager
    def create(self, workflow_id: str, name: str) -> Iterator[object]:
        yield object()


class FakeDocker:
    def __init__(self, present: bool) -> None:
        self.present = present

    def inspect_image(self, image: str) -> dict[str, str] | None:
        return {"Id": "sha256:abc"} if self.present else None


@pytest.fixture()
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The registry's data folder, copied, and the registry pointed at the copy."""
    import gtaf_factory.stacks.registry as registry_module

    root = tmp_path / "sandbox"
    real = get_registry().root
    shutil.copytree(real / "toolchains", root / "toolchains")
    shutil.copytree(real / "bundles", root / "bundles")
    shutil.copytree(real / "flutter", root / "flutter")
    for name in ("Dockerfile", "build_image.sh"):
        shutil.copy(real / name, root / name)
    monkeypatch.setattr(registry_module, "SANDBOX_DIR", root)
    reset_registry_cache()
    yield root
    monkeypatch.undo()
    reset_registry_cache()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / "repo" / "api").mkdir(parents=True)
    (tmp_path / "repo" / "api" / "go.mod").write_text(
        "module example.com/api\n\ngo 1.23\n", encoding="utf-8"
    )
    return tmp_path / "repo"


@pytest.fixture()
def workflow(db: Session) -> Workflow:
    row = Workflow(name="needs a stack", created_by="t")
    db.add(row)
    db.flush()
    db.commit()
    return row


@pytest.fixture()
def wired(
    monkeypatch: pytest.MonkeyPatch, repo: Path, db: Session, sandbox: Path
) -> dict[str, Any]:
    """The gate's two builders replaced by fakes; ``state`` lets a test change what they return."""
    state: dict[str, Any] = {
        "llm": FakeLLMProvider(responses=[json.dumps({"toolchains": [EXAMPLE_TOOLCHAIN]})]),
        "image": True,
        "main": FakeSandbox(),
        "install": FakeSandbox(),
    }

    def onboarding(ctx: Any, session: Session, workflow_id: Any) -> StackOnboardingService:
        return StackOnboardingService(
            FakeGitLab(repo),  # type: ignore[arg-type]
            FakeWorkspaces(),  # type: ignore[arg-type]
            StackProposalService(session, sandbox_root=sandbox),
            StackAgent(state["llm"]),
        )

    def sandbox_for(ctx: Any, session: Session, workflow_id: Any) -> tuple[Any, Any, Any]:
        return FakeDocker(state["image"]), state["main"], state["install"]

    monkeypatch.setattr(gate, "build_stack_onboarding", onboarding)
    monkeypatch.setattr(gate, "build_stack_sandbox", sandbox_for)
    monkeypatch.setattr(
        gate,
        "StackProposalService",
        lambda session: StackProposalService(session, sandbox_root=sandbox),
    )
    return state


def proposal(db: Session, sandbox: Path):  # type: ignore[no-untyped-def]
    return StackProposalService(db, sandbox_root=sandbox).latest("group/app")


# ----- the questions ---------------------------------------------------------------------------


def test_the_person_sees_what_is_missing_and_the_files_before_anything_is_written(
    make_ctx, terminal, db: Session, workflow: Workflow, wired, sandbox: Path
) -> None:
    ctx = make_ctx(ENTER)  # "Decide later" is the default

    outcome = stack_gate(ctx, workflow.workflow_id, REQUIRED)

    assert outcome is StackOutcome.LATER
    shown = terminal.output
    assert "needs Go, which the sandbox cannot build or test yet" in shown
    assert "What the repository needs" in shown and "missing" in shown
    assert "New tech stack: proposed sandbox files" in shown
    assert "ai-factory-go:0.1.0" in shown and "proxy.golang.org" in shown
    assert "+++ b/sandbox/toolchains/go.yaml" in shown
    assert not (sandbox / "toolchains" / "go.yaml").exists()
    row = proposal(db, sandbox)
    assert row is not None and row.status is StackProposalStatus.DRAFT


def test_rejecting_writes_nothing(
    make_ctx, terminal, db: Session, workflow: Workflow, wired, sandbox: Path
) -> None:
    outcome = stack_gate(make_ctx("2"), workflow.workflow_id, REQUIRED)

    assert outcome is StackOutcome.REJECTED
    assert "Rejected. Nothing was written." in terminal.output
    assert not (sandbox / "bundles" / "go").exists()
    assert proposal(db, sandbox).status is StackProposalStatus.REJECTED  # type: ignore[union-attr]


def test_approving_writes_the_files_and_says_what_to_do_next(
    make_ctx, terminal, db: Session, workflow: Workflow, wired, sandbox: Path
) -> None:
    ctx = make_ctx("1", "3")  # approve; "Later" at "Has the image been built?"

    outcome = stack_gate(ctx, workflow.workflow_id, REQUIRED)

    assert outcome is StackOutcome.LATER
    for written in ("toolchains/go.yaml", "bundles/go/Dockerfile", "bundles/go/build_image.sh"):
        assert (sandbox / written).is_file(), written
    shown = terminal.output
    assert "A new tech stack was encountered (go)" in shown
    assert "bash sandbox/bundles/go/build_image.sh" in shown
    assert "PREVIEW_EGRESS_ALLOWLIST" in shown and "git switch -c stack/go" in shown
    assert "does not commit or push for you" in shown
    row = proposal(db, sandbox)
    assert row.status is StackProposalStatus.APPLIED  # type: ignore[union-attr]
    assert row.decided_by == ctx.actor.actor_id  # type: ignore[union-attr]


def test_a_repository_the_sandbox_already_supports_is_not_asked_about(
    make_ctx, terminal, workflow: Workflow, wired, repo: Path
) -> None:
    (repo / "api" / "go.mod").unlink()
    (repo / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")

    outcome = stack_gate(
        make_ctx(), workflow.workflow_id, StackOnboardingRequired("group/app", ["Python"])
    )

    assert outcome is StackOutcome.READY
    assert "The sandbox has everything it needs" in terminal.output
    assert wired["llm"].calls == []  # no model was asked


def test_a_covered_stack_with_a_language_no_toolchain_lists_is_blocked_not_declared_fine(
    make_ctx, terminal, workflow: Workflow, wired, repo: Path
) -> None:
    """The profile step would send the workflow straight back here and then fail it, so the gate
    says what is missing instead of "everything is fine"."""
    (repo / "api" / "go.mod").unlink()
    (repo / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")

    outcome = stack_gate(make_ctx(), workflow.workflow_id, REQUIRED)  # the profile found Go

    assert outcome is StackOutcome.BLOCKED
    out = " ".join(terminal.output.split())
    assert "no toolchain lists Go" in out and "everything it needs" not in out


def test_an_npm_project_is_covered_by_the_npm_image_and_the_gate_offers_to_build_it(
    make_ctx, terminal, workflow: Workflow, wired, repo: Path, monkeypatch
) -> None:
    (repo / "api" / "go.mod").unlink()
    (repo / "package.json").write_text(
        '{"name": "web", "devDependencies": {"typescript": "5.0.0"}}', encoding="utf-8"
    )
    (repo / "package-lock.json").write_text("{}", encoding="utf-8")
    (repo / "tsconfig.json").write_text("{}", encoding="utf-8")
    asked: list[str] = []

    def fake_gate(ctx, image, cli, run_ids=None) -> bool:  # noqa: ANN001
        asked.append(image)
        return True

    monkeypatch.setattr("gtaf_factory.cli.stack_gate.image_gate", fake_gate)

    outcome = stack_gate(
        make_ctx(), workflow.workflow_id, StackOnboardingRequired("group/app", ["TypeScript"])
    )

    assert outcome is StackOutcome.READY
    assert asked == ["ai-factory-node-npm:0.3.0"]
    assert wired["llm"].calls == []


def test_declining_to_build_the_image_leaves_the_workflow_waiting(
    make_ctx, workflow: Workflow, wired, repo: Path, monkeypatch
) -> None:
    (repo / "api" / "go.mod").unlink()
    (repo / "package.json").write_text('{"name": "web"}', encoding="utf-8")
    (repo / "package-lock.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("gtaf_factory.cli.stack_gate.image_gate", lambda *a, **k: False)

    outcome = stack_gate(
        make_ctx(), workflow.workflow_id, StackOnboardingRequired("group/app", ["JavaScript"])
    )

    assert outcome is StackOutcome.LATER


# ----- coming back and proving it works --------------------------------------------------------


def test_the_next_visit_resumes_at_the_build_and_verifies_the_stack(
    make_ctx, terminal, db: Session, workflow: Workflow, wired, sandbox: Path
) -> None:
    stack_gate(make_ctx("1", "3"), workflow.workflow_id, REQUIRED)  # approved, written, "later"
    wired["llm"].calls.clear()

    outcome = stack_gate(make_ctx("2"), workflow.workflow_id, REQUIRED)  # "Verify now"

    assert outcome is StackOutcome.READY
    assert wired["llm"].calls == []  # resumed: nothing is drafted again
    shown = terminal.output
    assert "Verification of ai-factory-go:0.1.0" in shown and "The stack works" in shown
    assert "push the sandbox files or open a PR/MR" in shown
    row = proposal(db, sandbox)
    assert row.status is StackProposalStatus.VERIFIED and row.verification["ok"] is True  # type: ignore[union-attr,index]


def test_an_image_that_was_not_built_is_not_verified_and_can_be_retried(
    make_ctx, terminal, db: Session, workflow: Workflow, wired, sandbox: Path
) -> None:
    stack_gate(make_ctx("1", "3"), workflow.workflow_id, REQUIRED)
    wired["image"] = False

    outcome = stack_gate(make_ctx("2", "4"), workflow.workflow_id, REQUIRED)  # verify, then later

    assert outcome is StackOutcome.LATER
    assert "does not exist yet" in terminal.output
    assert "bash sandbox/bundles/go/build_image.sh" in terminal.output
    row = proposal(db, sandbox)
    assert row.status is StackProposalStatus.FAILED  # type: ignore[union-attr]
    # it stays open: the registry has the stack now, and nothing proved it works
    assert StackProposalService(db, sandbox_root=sandbox).open_for("group/app") is not None

    wired["image"] = True
    again = stack_gate(make_ctx("2"), workflow.workflow_id, REQUIRED)
    assert again is StackOutcome.READY


def test_a_toolchain_that_does_not_work_is_revised_with_the_failure_as_feedback(
    make_ctx, terminal, db: Session, workflow: Workflow, wired, sandbox: Path
) -> None:
    stack_gate(make_ctx("1", "3"), workflow.workflow_id, REQUIRED)  # approved and written
    wired["main"] = FakeSandbox(
        {
            "go version": sandbox_result(
                SandboxStatus.FAILED, exit_code=127, stderr="sh: go: command not found"
            )
        }
    )
    revised = json.loads(json.dumps(EXAMPLE_TOOLCHAIN))
    revised["description"] = "Go toolchain with the compiler on PATH"
    wired["llm"] = FakeLLMProvider(responses=[json.dumps({"toolchains": [revised]})])

    # verify (fails) -> revise -> approve the revision -> "later" at the build question
    outcome = stack_gate(make_ctx("2", "3", "1", "3"), workflow.workflow_id, REQUIRED)

    assert outcome is StackOutcome.LATER
    shown = terminal.output
    assert "the toolchain does not answer in the image" in shown and "command not found" in shown
    # the model was told why it failed, and what it had drafted
    sent = wired["llm"].calls[0]
    assert [m.role.value for m in sent] == ["system", "user", "assistant", "user"]
    assert "command not found" in sent[-1].content
    assert "Go toolchain, with" not in sent[2].content and "go version" in sent[2].content
    # the revision replaced the files the first proposal wrote, and nothing else
    assert "with the compiler on PATH" in (sandbox / "toolchains" / "go.yaml").read_text("utf-8")
    service = StackProposalService(db, sandbox_root=sandbox)
    rows = [r for r in service.recent() if r.project_path == "group/app"]
    assert [r.status.value for r in rows] == ["APPLIED", "FAILED"]


# ----- the workflow driver ---------------------------------------------------------------------


def test_the_driver_waits_instead_of_failing_when_the_stack_is_not_ready(
    make_ctx, terminal, workflow: Workflow, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gtaf_factory.cli.stack_gate as driver_module  # the CliDecider calls it from there

    calls: list[str] = []

    def pm(self: WorkflowDriver, workflow_id: Any) -> None:
        calls.append("pm")
        if len(calls) == 1:
            raise REQUIRED

    monkeypatch.setattr(WorkflowDriver, "_run_pm", pm)
    monkeypatch.setattr(driver_module, "stack_gate", lambda ctx, wf, required: StackOutcome.LATER)

    proceed = WorkflowDriver(make_ctx())._run_pm_or_stack(workflow.workflow_id)

    assert proceed is False and calls == ["pm"]
    assert "waiting for its tech stack to be set up" in terminal.output


def test_the_driver_runs_the_stage_again_once_the_stack_works(
    make_ctx, workflow: Workflow, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gtaf_factory.cli.stack_gate as driver_module  # the CliDecider calls it from there

    calls: list[str] = []

    def pm(self: WorkflowDriver, workflow_id: Any) -> None:
        calls.append("pm")
        if len(calls) == 1:
            raise REQUIRED

    monkeypatch.setattr(WorkflowDriver, "_run_pm", pm)
    monkeypatch.setattr(driver_module, "stack_gate", lambda ctx, wf, required: StackOutcome.READY)

    proceed = WorkflowDriver(make_ctx())._run_pm_or_stack(workflow.workflow_id)

    assert proceed is True and calls == ["pm", "pm"]


# ----- ENVIRONMENT_AUTO_SETUP: nothing is asked ------------------------------------------------


def _auto_settings() -> Any:
    from gtaf_factory.database.config import settings as app_settings

    return app_settings.model_copy(update={"environment_auto_setup": True})


def test_with_automatic_setup_the_stack_is_approved_built_opened_and_verified_unasked(
    make_ctx, terminal, db: Session, workflow: Workflow, wired, sandbox: Path, monkeypatch
) -> None:
    from gtaf_factory.orchestrator.environment.install_proxy import ProxyUpdate

    built: list[str] = []
    opened: list[list[str]] = []
    monkeypatch.setattr(gate, "build_now", lambda ctx, image, cli: built.append(image) or True)
    monkeypatch.setattr(
        gate,
        "ensure_registries",
        lambda hosts: opened.append(sorted(hosts)) or ProxyUpdate(tuple(hosts), added=("x",)),
    )

    outcome = stack_gate(make_ctx(settings=_auto_settings()), workflow.workflow_id, REQUIRED)

    assert outcome is StackOutcome.READY
    assert built == ["ai-factory-go:0.1.0"]
    assert opened == [["proxy.golang.org", "sum.golang.org"]]
    row = proposal(db, sandbox)
    assert row.status is StackProposalStatus.VERIFIED  # type: ignore[union-attr]
    assert row.decided_by == "auto:environment-setup (for Test Human)"  # type: ignore[union-attr]
    assert "Approved automatically" in terminal.output


def test_with_automatic_setup_a_stack_that_keeps_failing_is_revised_then_stops(
    make_ctx, terminal, db: Session, workflow: Workflow, wired, sandbox: Path, monkeypatch
) -> None:
    from gtaf_factory.orchestrator.environment.install_proxy import ProxyUpdate
    from tests.validation_engine.support import sandbox_result

    monkeypatch.setattr(gate, "build_now", lambda ctx, image, cli: True)
    monkeypatch.setattr(gate, "ensure_registries", lambda hosts: ProxyUpdate(tuple(hosts)))
    # The toolchain never answers in the image; every revision is the same valid draft.
    wired["main"].outcomes["go version"] = sandbox_result(
        SandboxStatus.FAILED, exit_code=127, stderr="sh: go: command not found"
    )
    wired["llm"].responses.extend([json.dumps({"toolchains": [EXAMPLE_TOOLCHAIN]})] * 4)

    outcome = stack_gate(make_ctx(settings=_auto_settings()), workflow.workflow_id, REQUIRED)

    assert outcome is StackOutcome.BLOCKED
    out = " ".join(terminal.output.split())
    assert "Revising the stack automatically (1/3)" in out
    assert "Revising the stack automatically (2/3)" in out
    assert "Revising the stack automatically (3/3)" in out
    assert "still fails in the sandbox after 3 automatic revision(s)" in out
