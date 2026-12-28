"""The CI step inside a LangGraph graph: fake engineering, mocked sandbox, real everything else.

    START -> engineering -> run_ci --passed-------------> review (stand-in) -> END
                 ^            |--blocked_correctable --> engineering
                 |            '--blocked_non_correctable -> END

This is a test graph. The shipped graph ends at READY_FOR_IMPLEMENTATION and has no engineering
node, so the loop below exists only here; it is what the correction loop will build.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from gtaf_factory.database.models import WorkflowState
from gtaf_factory.database.models.artefact import ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.ci.step import CiStepService, StaticWorkspaceProvider
from gtaf_factory.orchestrator.graph.build import run_config
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.graph.nodes import make_run_ci_node, route_after_ci
from gtaf_factory.orchestrator.graph.state import WorkflowGraphState
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine, make_audit_listener
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox.errors import docker_failure
from gtaf_factory.sandbox.models import SandboxStatus
from tests.test_engineer_context_assembler import World
from tests.validation_engine.support import FakeSandbox, make_config, sandbox_result

CHECKS = ("install: npm ci", "lint: npm run lint", "test: npm test", "build: npm run build")
LONG_FAILURE = (
    "\n".join(f"noise line {i}" for i in range(400)) + "\nFAIL src/a.test.js: expected 2, got 3"
)
FAILING_TEST = sandbox_result(SandboxStatus.FAILED, exit_code=1, stderr=LONG_FAILURE)


class Pipeline:
    """One workflow driven through fake engineering and the real CI step."""

    def __init__(self, db, tmp_path: Path, outcomes: dict[int, dict]) -> None:
        self.db = db
        self.world = World(db, WorkflowState.READY_FOR_IMPLEMENTATION)
        self.outcomes = outcomes  # iteration -> {command: SandboxResult | Exception}
        self.sandbox = FakeSandbox()
        self.visited: list[str] = []
        self.feedback: dict[int, list[str]] = {}
        self.instructions: dict[int, str] = {}
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("Demo repo.\n", encoding="utf-8")
        self.workflow_id = self.world.workflow_id
        self.service = CiStepService(
            db,
            runner=self.sandbox,
            workspaces=StaticWorkspaceProvider(self.repo),
            config_loader=lambda repository: make_config(*CHECKS),
        )

    @property
    def state(self) -> WorkflowState:
        self.db.refresh(self.world.workflow)
        return self.world.workflow.current_state

    # -- nodes --

    def engineering(self, state: WorkflowGraphState) -> WorkflowGraphState:
        iteration = (state.get("ci_iteration") or 0) + 1
        self.visited.append(f"engineering-{iteration}")
        assembled = self.world.assembler()(self.workflow_id, iteration, self.repo)
        self.feedback[iteration] = list(assembled.task.previous_review_feedback)
        self.instructions[iteration] = assembled.task.instructions
        machine = WorkflowStateMachine([make_audit_listener(self.db, actor_id="fake_engineering")])
        machine.transition(self.db, self.world.workflow, WorkflowState.ENGINEERING_RUNNING)
        ArtefactServiceLike(self.db).run(self.workflow_id, iteration)
        machine.transition(self.db, self.world.workflow, WorkflowState.CI_RUNNING)
        self.sandbox.outcomes.clear()
        self.sandbox.outcomes.update(self.outcomes.get(iteration, {}))
        self.db.commit()
        return {}

    def review(self, state: WorkflowGraphState) -> WorkflowGraphState:
        self.visited.append("review")
        return {}

    def graph(self):
        deps = GraphDeps(None, None, None, None, ci_step_service=self.service)  # type: ignore[arg-type]
        builder = StateGraph(WorkflowGraphState)
        builder.add_node("engineering", self.engineering)
        builder.add_node("run_ci", make_run_ci_node(deps))
        builder.add_node("review", self.review)
        builder.add_edge(START, "engineering")
        builder.add_edge("engineering", "run_ci")
        builder.add_conditional_edges(
            "run_ci",
            route_after_ci,
            {"review": "review", "engineering": "engineering", "__end__": END},
        )
        builder.add_edge("review", END)
        return builder.compile(checkpointer=InMemorySaver())

    def run(self, recursion_limit: int = 25) -> WorkflowGraphState:
        config = run_config(str(self.workflow_id))
        config["recursion_limit"] = recursion_limit
        return self.graph().invoke({"workflow_id": str(self.workflow_id)}, config)

    def events(self, event_type: AuditEventType):
        found = AuditService(self.db).list_for_workflow(self.workflow_id)
        return [e for e in found if e.event_type is event_type]


class ArtefactServiceLike:
    """Stands in for the engineering run's record: an ENGINEERING_RUN for the iteration."""

    def __init__(self, db) -> None:
        self._db = db

    def run(self, workflow_id: uuid.UUID, iteration: int) -> None:
        from gtaf_factory.orchestrator.artefacts import ArtefactService

        ArtefactService(self._db).create(
            workflow_id,
            ArtefactType.ENGINEERING_RUN,
            {
                "schema": "engineering-run/2",
                "run_id": f"eng-{iteration}",
                "iteration": iteration,
                "repository": {"name": "bookreader/bookreader-web"},
            },
            produced_by="engineering_run",
            status=ArtefactStatus.DRAFT,
        )


@pytest.fixture()
def make_pipeline(db, tmp_path):
    def _make(outcomes: dict[int, dict] | None = None) -> Pipeline:
        return Pipeline(db, tmp_path, outcomes or {})

    return _make


# ----- the three routes -----------------------------------------------------------------------


def test_the_pass_path_reaches_review(make_pipeline):
    pipeline = make_pipeline()
    final = pipeline.run()

    assert pipeline.visited == ["engineering-1", "review"]
    assert pipeline.state is WorkflowState.REVIEW_RUNNING
    assert final["ci_gate_outcome"] == "passed" and final["ci_iteration"] == 1
    assert final["ci_result_artefact_id"]


def test_a_failing_test_returns_to_engineering_with_the_ci_feedback(make_pipeline):
    pipeline = make_pipeline({1: {"npm test": FAILING_TEST}})  # iteration 2 passes
    final = pipeline.run()

    assert pipeline.visited == ["engineering-1", "engineering-2", "review"]
    assert pipeline.state is WorkflowState.REVIEW_RUNNING
    assert final["ci_iteration"] == 2

    assert pipeline.feedback[1] == []  # nothing to address on the first iteration
    (entry,) = pipeline.feedback[2]  # exactly one entry reaches the second iteration
    assert entry.startswith("[ci_check] test [TEST_FAILURE] 'test' failed with exit code 1")
    assert "expected 2, got 3" in entry  # the tail of the output that explains the failure
    assert "noise line 0" not in entry and "noise line 100" not in entry  # not the full log
    assert len(entry) < 700
    assert "expected 2, got 3" in pipeline.instructions[2]  # and it is in the task text
    assert "noise line 0" not in pipeline.instructions[2]


def test_the_ci_result_history_is_kept_across_iterations(make_pipeline):
    from gtaf_factory.orchestrator.artefacts import ArtefactService

    pipeline = make_pipeline({1: {"npm test": FAILING_TEST}})
    final = pipeline.run()

    history = ArtefactService(pipeline.db).get_history(uuid.UUID(final["ci_result_artefact_id"]))
    assert [(v.version, v.content["iteration"], v.content["status"]) for v in history] == [
        (1, 1, "failed"),
        (2, 2, "passed"),
    ]
    transitions = [
        (e.event_metadata["from_state"], e.event_metadata["to_state"])
        for e in pipeline.events(AuditEventType.STATE_TRANSITIONED)
    ]
    assert ("CI_RUNNING", "CHANGES_REQUIRED") in transitions
    assert ("CI_RUNNING", "REVIEW_RUNNING") in transitions


def test_an_infrastructure_failure_ends_the_run_in_failed(make_pipeline):
    pipeline = make_pipeline({1: {"npm ci": docker_failure("daemon is not running")}})
    final = pipeline.run()

    assert pipeline.visited == ["engineering-1"]  # never back to engineering, never to review
    assert pipeline.state is WorkflowState.FAILED
    assert final["ci_gate_outcome"] == "blocked_non_correctable"
    (gate,) = pipeline.events(AuditEventType.CI_GATE_EVALUATED)
    assert gate.event_metadata["failure_category"] == "DOCKER_FAILURE"


def test_a_stale_review_is_not_fed_back_when_ci_was_what_stopped_the_iteration(make_pipeline):
    pipeline = make_pipeline({1: {"npm test": FAILING_TEST}})
    pipeline.world.add_review(blocking_issues=["STALE-REVIEW-ISSUE from an earlier cycle"])
    pipeline.run()

    assert all("STALE-REVIEW-ISSUE" not in line for line in pipeline.feedback[2])
    assert "STALE-REVIEW-ISSUE" not in pipeline.instructions[2]


def test_a_run_the_sandbox_could_not_execute_gives_no_feedback(db, tmp_path):
    from gtaf_factory.validation_engine.review import ci_feedback_lines, get_ci_result_for_review

    pipeline = Pipeline(db, tmp_path, {1: {"npm test": docker_failure("down")}})
    pipeline.run()
    view = get_ci_result_for_review(db, pipeline.workflow_id)
    assert view.status.value == "error" and ci_feedback_lines(view) == []


# ----- re-entry and loops --------------------------------------------------------------------


def test_reentering_the_ci_node_for_an_iteration_with_a_result_runs_nothing_again(make_pipeline):
    pipeline = make_pipeline()
    pipeline.run()
    runs = len(pipeline.sandbox.specs)

    node = make_run_ci_node(GraphDeps(None, None, None, None, ci_step_service=pipeline.service))  # type: ignore[arg-type]
    out = node({"workflow_id": str(pipeline.workflow_id)})

    assert out["ci_gate_outcome"] == "passed"
    assert len(pipeline.sandbox.specs) == runs
    assert pipeline.state is WorkflowState.REVIEW_RUNNING


def test_the_correction_loop_is_capped_by_the_state_machine(make_pipeline):
    """If every iteration fails the CI gate, the state machine refuses the run after the last allowed.

    The CI step itself limits nothing; the cap is the transition-layer rule of the correction loop
    (``review_loop.max_engineering_iterations`` in the shipped policy), which holds even for this fake
    engineering node that calls the state machine directly. LangGraph's recursion limit is only a
    second, independent stop.
    """
    always_failing = {i: {"npm test": FAILING_TEST} for i in range(1, 30)}
    pipeline = make_pipeline(always_failing)
    shipped = Path(__file__).resolve().parents[2] / "gtaf_factory" / "policies"
    engine = PolicyEngine.from_directory(shipped, workspace_root=Path("/tmp/ai-factory-test-root"))
    limit = engine.review_loop().max_engineering_iterations
    with pytest.raises(
        InvalidWorkflowTransitionError, match=f"iteration_count is {limit} of {limit}"
    ):
        pipeline.run(recursion_limit=60)
    # the node was entered once more than the limit and refused; only `limit` runs were recorded
    assert pipeline.visited.count(f"engineering-{limit + 1}") == 1
    runs = ArtefactService(pipeline.db).get_for_workflow(pipeline.workflow_id)
    # (sorted: rows of one transaction share a created_at, so their order is not meaningful)
    assert sorted(
        a.content["iteration"] for a in runs if a.type is ArtefactType.ENGINEERING_RUN
    ) == list(range(1, limit + 1))
    assert pipeline.state is WorkflowState.CHANGES_REQUIRED
