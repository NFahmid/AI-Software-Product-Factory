"""The correction loop with a real coding agent and a real Reviewer model. Opt-in; it costs money.

Skipped unless **both** ``RUN_REVIEW_LOOP_INTEGRATION=1`` and ``RUN_ENGINEERING_INTEGRATION=1``
are set and everything the engineering integration test needs is present (the same ones as
``tests/engineering/test_run_real.py``: Docker, the sandbox image, the egress proxy stack, an
OpenRouter key, ``OPENCODE_MODEL``), with a Reviewer model that differs from the Engineering one
(the independence policy refuses otherwise). The skip reason says what is missing. It never runs
as part of normal CI, and the loop logic is covered by the
fakes-only loop in ``test_loop.py``.

What is real: Docker and the OpenCode harness with the configured model (Engineering), the
configured Reviewer model, the GitLab integration service and git against the *local fixture
repository* (a local bare remote: nothing is pushed anywhere else), the
database and every orchestration service. What is stubbed: the CI checks (``FakeSandbox``), because
CI is not what this test is about. The assertions are deliberately about the loop's invariants
and not about what the models decide, which is not deterministic.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.reviewer import ReviewerAgent
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models import WorkflowState
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.engineering.local_remote import (
    create_fixture_remote,
    local_gitlab_service,
    local_gitlab_settings,
)
from gtaf_factory.engineering.seed import load_dataset, seed_workflow
from gtaf_factory.integrations.llm.factory import build_reviewer_llm_provider
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.ci.step import CiStepService, StaticWorkspaceProvider
from gtaf_factory.orchestrator.engineer.run import run_engineering
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunOptions
from gtaf_factory.orchestrator.engineer.step import EngineeringStepService
from gtaf_factory.orchestrator.graph.build import build_delivery_graph, run_config
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.review import GitLabDiffSource, ReviewService, ReviewStepService
from gtaf_factory.policy_engine import PolicyEngine
from tests.engineering.run_support import FIXTURE_REPO, git, heads
from tests.validation_engine.support import FakeSandbox, make_config

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker,
    pytest.mark.opencode,
    pytest.mark.live_llm,
]
POLICIES = Path(__file__).resolve().parents[2] / "gtaf_factory" / "policies"


def _missing() -> str | None:
    if os.environ.get("RUN_REVIEW_LOOP_INTEGRATION") != "1":
        return (
            "set RUN_REVIEW_LOOP_INTEGRATION=1 (and RUN_ENGINEERING_INTEGRATION=1) to run the "
            "loop with a real agent and a real Reviewer model (real Docker; spends model tokens)"
        )
    from tests.engineering.test_run_real import _prerequisites_missing

    reason = _prerequisites_missing()
    if reason:
        return reason
    settings = Settings()
    if not settings.reviewer_llm_model:
        return "REVIEWER_LLM_MODEL is not set"
    if settings.reviewer_llm_model.casefold() in settings.opencode_model.casefold():
        return "the Reviewer model must differ from OPENCODE_MODEL (the independence policy)"
    return None


_MISSING = _missing()
if _MISSING:
    pytestmark.append(pytest.mark.skip(reason=_MISSING))


def test_the_loop_with_a_real_agent_and_a_real_reviewer(db: Session, tmp_path: Path) -> None:
    from tests.engineering.test_run_real import _deps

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
    base_before = heads(bare)["main"]
    settings = Settings()

    def run(workflow_id: uuid.UUID, iteration: int):  # type: ignore[no-untyped-def]
        return run_engineering(workflow_id, iteration, deps=deps, options=EngineeringRunOptions())

    ci_workspace = tmp_path / "ci"
    ci_workspace.mkdir()
    ci = CiStepService(
        db,
        runner=FakeSandbox(),
        workspaces=StaticWorkspaceProvider(ci_workspace),
        config_loader=lambda repository: make_config("test: pytest -q"),
    )
    reviewer = ReviewService(
        db,
        ReviewerAgent(
            build_reviewer_llm_provider(settings), temperature=settings.reviewer_temperature
        ),
        GitLabDiffSource(gitlab, deps.workspaces, db),
        config=settings,
    )
    graph_deps = GraphDeps(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        ci_step_service=ci,
        engineering_step_service=EngineeringStepService(db, run),
        review_step_service=ReviewStepService(db, reviewer),
    )
    from langgraph.checkpoint.memory import InMemorySaver

    graph = build_delivery_graph(graph_deps, InMemorySaver())  # type: ignore[arg-type]
    config = run_config(str(seeded.workflow_id))
    config["recursion_limit"] = 40

    graph.invoke({"workflow_id": str(seeded.workflow_id)}, config)

    db.refresh(seeded.workflow)
    # the loop ended in one of its two bounded ends, whatever the models decided
    assert seeded.workflow.current_state in {WorkflowState.REVIEW_PASSED, WorkflowState.FAILED}
    artefacts = ArtefactService(db).get_for_workflow(seeded.workflow_id)
    runs = sorted(
        (a for a in artefacts if a.type is ArtefactType.ENGINEERING_RUN),
        key=lambda a: a.content["iteration"],
    )
    assert 1 <= len(runs) <= 3 and [r.content["iteration"] for r in runs] == list(
        range(1, len(runs) + 1)
    )
    reviews = [a for a in artefacts if a.type is ArtefactType.REVIEW_REPORT]
    assert reviews and all(r.content.get("schema_version") == "review/2" for r in reviews)
    # one branch, only ever grown; the protected branch untouched
    remote = heads(bare)
    assert remote["main"] == base_before
    assert set(remote) - {"main"} == {runs[0].content["branch"]}
    last_commit = runs[-1].content["commit_sha"]
    assert remote[runs[0].content["branch"]] == last_commit
    for earlier, later in zip(runs, runs[1:], strict=False):
        git(
            bare,
            "merge-base",
            "--is-ancestor",
            earlier.content["commit_sha"],
            later.content["commit_sha"],
        )
    # the cost of every Engineering and Reviewer call was recorded
    assert all(r.content["spent"]["input_tokens"] is not None for r in runs)
    if seeded.workflow.current_state is WorkflowState.REVIEW_PASSED:
        assert reviews[-1].content["decision"] == "passed"
