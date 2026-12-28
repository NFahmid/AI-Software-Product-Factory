"""The whole correction loop with fakes only: no Docker, no network, no model.

Real: the database, the artefact store, the state machine, the CI gate and CI step, the review
step and service, the engineering run (``run_engineering``), the GitLab integration service and git
itself (against a local bare "remote"), and ``GitLabDiffSource``. Fake: the coding harness
(scripted files per iteration), the Reviewer model (scripted answers), the sandbox the CI checks
run in. Nothing here can cost money or reach a real repository.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy.orm import Session

from gtaf_factory.agents.reviewer import ReviewerAgent
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.ci.step import CiStepService, StaticWorkspaceProvider
from gtaf_factory.orchestrator.engineer.run import run_engineering
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunOptions
from gtaf_factory.orchestrator.engineer.step import EngineeringStepService
from gtaf_factory.orchestrator.escalation import EscalationService
from gtaf_factory.orchestrator.graph.build import build_delivery_graph, run_config
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.review import GitLabDiffSource, ReviewService, ReviewStepService
from gtaf_factory.policy_engine import PolicyEngine
from tests.engineering.conftest import Recorder
from tests.engineering.run_support import (
    FIXTURE_REPO,
    RESCHEDULE,
    RESCHEDULE_TESTS,
    Attach,
    RunEnv,
    ScriptedHarness,
    make_run_env,
)
from tests.fakes.llm_provider import FakeLLMProvider
from tests.policy_support import make_engine, mutated_engine
from tests.review.support import changes_required_findings, dumps, findings, issue, met, not_met
from tests.validation_engine.support import FakeSandbox, make_config

CI_CHECKS = ("lint: ruff check .", "test: pytest -q")

DEFECT = (
    "AC2: reschedule() accepts a date before today: nothing compares new_date with today, "
    "so the session is moved into the past."
)
FIX = "In reschedule(), raise ValueError when new_date < today, before changing the session."
NON_BLOCKING = "The helper name is unclear."


def fixed_files(repo: Path) -> dict[str, str]:
    """The finished feature, always built from the original fixture (never from the checkout,
    which in a correction already holds the earlier attempt)."""
    return {
        "app.py": (FIXTURE_REPO / "app.py").read_text(encoding="utf-8") + RESCHEDULE,
        "test_app.py": (FIXTURE_REPO / "test_app.py").read_text(encoding="utf-8")
        + RESCHEDULE_TESTS,
    }


def defective_files(repo: Path) -> dict[str, str]:
    """What the agent writes at first: it forgot the past-date rule (criterion 2)."""
    files = fixed_files(repo)
    past_check = (
        "        if new_date < today:\n"
        '            raise ValueError("the new date must not be before today")\n'
    )
    assert past_check in files["app.py"]
    files["app.py"] = files["app.py"].replace(past_check, "")
    # ... and so it also wrote no test for it, which is why its own tests pass.
    marker = "\n\ndef test_reschedule_rejects_past_dates"
    assert marker in files["test_app.py"]
    files["test_app.py"] = files["test_app.py"].split(marker)[0] + "\n"
    return files


def attempt_files(n: int) -> Callable[[Path], dict[str, str]]:
    """A different, valid change per attempt (every correction must change something).

    Attempt 1 writes the feature and its tests; later attempts touch only ``app.py`` (a file the
    harness reports as changed must really differ from the branch it started on).
    """

    def files(repo: Path) -> dict[str, str]:
        out = fixed_files(repo)
        out["app.py"] += f"\n\n# attempt {n}\n"
        return out if n == 1 else {"app.py": out["app.py"]}

    return files


class SequencedHarness(ScriptedHarness):
    """A scripted harness whose n-th call writes the n-th entry (the last repeats)."""

    def __init__(self, scripts: Sequence[Callable[[Path], dict[str, str]]]) -> None:
        super().__init__(scripts[0])
        self._scripts = list(scripts)

    def run(self, task: Any, workspace: Path):  # type: ignore[no-untyped-def]
        self._files = self._scripts[min(len(self.calls), len(self._scripts) - 1)]
        return super().run(task, workspace)


def first_attempt_defective_then_fixed() -> SequencedHarness:
    return SequencedHarness([defective_files, fixed_files])


def review_changes_required(**overrides: Any) -> str:
    """The Reviewer finds the missing past-date rule (criterion 2) in iteration 1."""
    return dumps(
        findings(
            "changes_required",
            criteria_results=[met(1), not_met(2), met(3)],
            blocking_issues=[first_issue()],
            non_blocking_issues=[
                issue("N1", category="maintainability", severity="low", description=NON_BLOCKING)
            ],
            summary="AC2 is not met: past dates are accepted. SECRET-REASONING-OF-THE-REVIEWER.",
            **overrides,
        )
    )


def first_issue() -> dict[str, Any]:
    return issue("B1", description=DEFECT, suggested_fix=FIX, location="app.py:12")


def review_passed() -> str:
    return dumps(
        findings(
            "passed",
            summary=(
                "PREV B1: RESOLVED - reschedule() now raises ValueError for a past date. "
                "AC1-AC3 met; CI passed."
            ),
        )
    )


def review_changes_required_again(n: int) -> str:
    return dumps(
        changes_required_findings(
            blocking_issues=[issue(f"B{n}", description=f"AC3: attempt {n} is still wrong.")],
        )
    )


@dataclass
class LoopEnv:
    run_env: RunEnv
    db: Session
    llm: FakeLLMProvider
    harness: ScriptedHarness
    ci_sandbox: FakeSandbox
    diff_source: GitLabDiffSource
    engineering: EngineeringStepService
    ci: CiStepService
    review: ReviewStepService
    review_service: ReviewService
    sleeps: list[float]
    # What the Reviewer's diff source called on GitLab (``gitlab.<method>``), in order.
    diff_calls: list[str]

    @property
    def workflow_id(self) -> uuid.UUID:
        return self.run_env.workflow_id

    @property
    def workflow(self) -> Workflow:
        self.db.refresh(self.run_env.seeded.workflow)
        return self.run_env.seeded.workflow

    def deps(self) -> GraphDeps:
        return GraphDeps(
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            ci_step_service=self.ci,
            engineering_step_service=self.engineering,
            review_step_service=self.review,
        )

    def run_graph(self, start: str = "engineering", recursion_limit: int = 40) -> dict[str, Any]:
        graph = build_delivery_graph(self.deps(), InMemorySaver(), start=start)  # type: ignore[arg-type]
        config = run_config(str(self.workflow_id))
        config["recursion_limit"] = recursion_limit
        return graph.invoke({"workflow_id": str(self.workflow_id)}, config)  # type: ignore[no-any-return]

    # -- what was stored -----------------------------------------------------------------

    def artefacts(self, kind: ArtefactType) -> list[Artefact]:
        rows = ArtefactService(self.db).get_for_workflow(self.workflow_id)
        return [a for a in rows if a.type is kind]

    def history(self, kind: ArtefactType) -> list[Artefact]:
        """Every version of every lineage of ``kind``, oldest first."""
        service = ArtefactService(self.db)
        out: list[Artefact] = []
        for lineage in {a.artefact_id for a in self.artefacts(kind)}:
            out.extend(service.get_history(lineage))
        return sorted(out, key=lambda a: (a.content.get("iteration", 0), a.version))

    def transitions(self) -> list[tuple[str, str]]:
        events = AuditService(self.db).list_for_workflow(self.workflow_id)
        return [
            (str(e.event_metadata["from_state"]), str(e.event_metadata["to_state"]))
            for e in events
            if e.event_type is AuditEventType.STATE_TRANSITIONED and e.event_metadata
        ]

    def events(self, event_type: AuditEventType, name: str | None = None) -> list[AuditEvent]:
        found = [
            e
            for e in AuditService(self.db).list_for_workflow(self.workflow_id)
            if e.event_type is event_type
        ]
        if name is None:
            return found
        return [e for e in found if (e.event_metadata or {}).get("event") == name]


#: The loop tests exercise what happens at the limit, and were written around three runs. The
#: shipped limit (policies/retry_policy.yaml) is five; a test of the shipped value passes it
#: explicitly (``test_loop.py``), every other test gets this one.
LOOP_TEST_LIMIT = 3


def make_loop_env(
    tmp_path: Path,
    db: Session,
    *,
    review_answers: Sequence[str | Exception],
    harness: ScriptedHarness | None = None,
    max_engineering_iterations: int | None = LOOP_TEST_LIMIT,
    on_exhaustion: str | None = None,
    diff_failures: Sequence[Exception] = (),
    ci_sandbox: FakeSandbox | None = None,
    attach: Attach | None = None,
) -> LoopEnv:
    run_env = make_run_env(
        tmp_path, db, harness=harness or first_attempt_defective_then_fixed(), attach=attach
    )
    policy = loop_policy(tmp_path, max_engineering_iterations, on_exhaustion)
    run_env.deps.policy = policy  # the engineering run's state machine reads the limit from it
    sleeps: list[float] = []

    def run(workflow_id: uuid.UUID, iteration: int):  # type: ignore[no-untyped-def]
        return run_engineering(
            workflow_id, iteration, deps=run_env.deps, options=EngineeringRunOptions()
        )

    ci_workspace = tmp_path / "ci-workspace"
    ci_workspace.mkdir(exist_ok=True)
    ci_sandbox = ci_sandbox or FakeSandbox()
    ci = CiStepService(
        db,
        runner=ci_sandbox,
        workspaces=StaticWorkspaceProvider(ci_workspace),
        config_loader=lambda repository: make_config(*CI_CHECKS),
    )

    diff_calls: list[str] = []
    diff_source = GitLabDiffSource(
        Recorder(run_env.deps.gitlab, diff_calls, "gitlab"),  # type: ignore[arg-type]
        run_env.deps.workspaces,
        db,
    )
    source: Any = diff_source
    if diff_failures:
        source = _FailingFirst(diff_source, list(diff_failures))

    llm = FakeLLMProvider(
        responses=list(review_answers), model_name="fake/reviewer-model", estimated_cost_usd=0.002
    )
    config = Settings(
        _env_file=None,  # type: ignore[call-arg]
        reviewer_llm_model="fake/reviewer-model",
        reviewer_llm_provider="fake",
        reviewer_independence_policy="require_different",
    )
    review_service = ReviewService(
        db, ReviewerAgent(llm, temperature=config.reviewer_temperature), source, config=config
    )
    review = ReviewStepService(
        db, review_service, sleep=sleeps.append, escalation=EscalationService(db, policy=policy)
    )
    engineering = EngineeringStepService(db, run, policy=policy)
    return LoopEnv(
        run_env=run_env,
        db=db,
        llm=llm,
        harness=run_env.harness,
        ci_sandbox=ci_sandbox,
        diff_source=diff_source,
        engineering=engineering,
        ci=ci,
        review=review,
        review_service=review_service,
        sleeps=sleeps,
        diff_calls=diff_calls,
    )


def loop_policy(
    tmp_path: Path, max_engineering_iterations: int | None = None, on_exhaustion: str | None = None
) -> PolicyEngine:
    """The valid fixture policy, with the loop's limit (``review_loop``) changed if asked."""
    if max_engineering_iterations is None and on_exhaustion is None:
        return make_engine()

    def mutate(trees: dict[str, dict[str, Any]]) -> None:
        spec = trees["retry_policy.yaml"]["review_loop"]
        if max_engineering_iterations is not None:
            spec["max_engineering_iterations"] = max_engineering_iterations
        if on_exhaustion is not None:
            spec["on_exhaustion"] = on_exhaustion

    return mutated_engine(tmp_path, mutate)


class _FailingFirst:
    """A diff source that raises the given errors first, then behaves like the real one."""

    def __init__(self, inner: GitLabDiffSource, failures: list[Exception]) -> None:
        self._inner = inner
        self._failures = failures
        self.calls = 0

    def get_diff(self, workflow_id: uuid.UUID, run: Artefact, max_bytes: int):  # type: ignore[no-untyped-def]
        self.calls += 1
        if self._failures:
            raise self._failures.pop(0)
        return self._inner.get_diff(workflow_id, run, max_bytes)


__all__ = [
    "CI_CHECKS",
    "DEFECT",
    "FIX",
    "NON_BLOCKING",
    "RESCHEDULE",
    "LoopEnv",
    "SequencedHarness",
    "attempt_files",
    "defective_files",
    "first_attempt_defective_then_fixed",
    "loop_policy",
    "make_loop_env",
    "review_changes_required",
    "review_changes_required_again",
    "review_passed",
]
