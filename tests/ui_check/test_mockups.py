"""Comparing the changed screens with the mockups attached to a request.

Real database; the sandbox and the vision model are fakes.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.visual_review.agent import Shot, VisualReviewAgent
from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.workflow_attachment import AttachmentKind, AttachmentPurpose
from gtaf_factory.integrations.llm.exceptions import LLMProviderError
from gtaf_factory.orchestrator.attachments.intake import PreparedAttachment
from gtaf_factory.orchestrator.costs.summary import CostSummaryService
from gtaf_factory.orchestrator.ui_check import preview as preview_module
from gtaf_factory.orchestrator.ui_check.preview import PreviewDeps, VisualCheck, _Target
from gtaf_factory.orchestrator.workflows.service import WorkflowService
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.validation_engine.config import PreviewConfig
from tests.failure_paths.conftest import db as db  # noqa: F401
from tests.fakes.llm_provider import FakeLLMProvider
from tests.ui_check.test_flutter_preview import (
    DRAWS,
    WIDGETS,
    FakeFlutter,
    committed_change,
    page,
)
from tests.validation_engine.support import sandbox_result

ROUTE = "shows the card"


def image(
    name: str,
    purpose: AttachmentPurpose = AttachmentPurpose.MOCKUP,
    media_type: str = "image/png",
) -> PreparedAttachment:
    return PreparedAttachment(name, AttachmentKind.IMAGE, purpose, media_type, name.encode())


NOTE = PreparedAttachment(
    "layout.md",
    AttachmentKind.TEXT,
    AttachmentPurpose.MOCKUP,
    "text/markdown",
    b"Card on top.",
)
FILES = (
    image("home.jpg", media_type="image/jpeg"),
    image("bug.png", AttachmentPurpose.BUG),
    image("other.png", AttachmentPurpose.REFERENCE),
    NOTE,
)


def answer(*, blocking: bool, route: str = ROUTE) -> str:
    return json.dumps(
        {
            "verdict": "inconsistent",
            "issues": [
                {
                    "route": route,
                    "viewport": "mobile",
                    "element": "the card title",
                    "observation": "grey",
                    "reference": "brown",
                    "suggested_fix": "use the brown style",
                    "blocking": blocking,
                }
            ],
            "summary": "One difference.",
        }
    )


CLEAN = json.dumps({"verdict": "consistent", "issues": [], "summary": "Sound."})


def workflow_with(db: Session, *files: PreparedAttachment) -> uuid.UUID:  # noqa: F811
    return (
        WorkflowService(db)
        .create_workflow(title="Card", description="Add a card.", attachments=files)
        .workflow_id
    )


def run_flutter_check(db: Session, tmp_path: Path, workflow_id, llm: FakeLLMProvider):  # noqa: F811
    repo, base = committed_change(
        tmp_path, {"widget/card.dart": WIDGETS}, {"card_test.dart": DRAWS}
    )
    runner = FakeFlutter([page(route=ROUTE)])
    deps = PreviewDeps(
        runner=runner,
        image="unused",
        report_dir=tmp_path / "report",
        agent=VisualReviewAgent(llm),
        model="vision/model",
        stack_runner=runner,
    )
    config = PreviewConfig(kind="flutter", image="ai-factory-flutter:0.2.0", vision=True)
    run = SimpleNamespace(content={"iteration": 2, "base_commit": base})
    check = VisualCheck(db, deps).host_check(workflow_id, run, config)  # type: ignore[arg-type]
    assert check is not None
    outcome = check(repo)
    assert outcome is not None
    return outcome


def executions(db: Session, workflow_id) -> list[AgentExecution]:  # noqa: F811
    return list(
        db.scalars(
            select(AgentExecution)
            .where(AgentExecution.workflow_id == workflow_id)
            .order_by(AgentExecution.started_at)
        )
    )


def test_mockups_are_compared_in_a_call_of_their_own_that_never_blocks(
    db: Session,  # noqa: F811
    tmp_path: Path,
) -> None:
    workflow_id = workflow_with(db, *FILES)
    llm = FakeLLMProvider(responses=[CLEAN, answer(blocking=True)], estimated_cost_usd=0.01)

    result, found = run_flutter_check(db, tmp_path, workflow_id, llm)

    assert result.status.value == "passed"
    assert [(f["rule"], f["blocking"]) for f in found] == [("VIS-11", False)]
    assert "Mockup: brown" in found[0]["message"]
    assert "compared with the mockups (home.jpg), advisory" in result.stdout
    usual, compared = llm.calls
    # Only the mockup picture goes along: not the bug shot, the reference or the text file.
    assert len(usual[1].images) == 1 and "MOCKUP" not in usual[1].content
    assert "Image 1: MOCKUP home.jpg\nImage 2: CHANGED" in compared[1].content
    assert compared[1].images[0].startswith("data:image/jpeg;base64,")
    assert compared[1].images[1] == usual[1].images[0]
    assert "they never block" in compared[0].content
    rows = executions(db, workflow_id)
    assert [r.run_metadata["purpose"] for r in rows] == ["visual_check", "mockup_check"]
    assert rows[1].run_metadata == {
        "purpose": "mockup_check",
        "iteration": 2,
        "mockups": ["home.jpg"],
    }
    (agent,) = CostSummaryService(db).for_workflow(workflow_id).agents
    assert [r.label for r in agent.runs] == ["run 1", "mockup comparison, iteration 2"]


def test_the_usual_comparison_is_the_same_with_or_without_mockups(
    db: Session,  # noqa: F811
    tmp_path: Path,
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    plain = FakeLLMProvider(responses=[CLEAN])
    run_flutter_check(
        db, tmp_path / "a", workflow_with(db, image("b.png", AttachmentPurpose.BUG)), plain
    )
    mocked = FakeLLMProvider(responses=[CLEAN, CLEAN])
    run_flutter_check(db, tmp_path / "b", workflow_with(db, image("m.png")), mocked)

    assert len(plain.calls) == 1 and len(mocked.calls) == 2
    assert plain.calls[0] == mocked.calls[0]


@pytest.mark.parametrize(
    "second",
    [[LLMProviderError("the image is too large")], ["not an answer", "still not"]],
)
def test_a_failed_mockup_comparison_costs_the_check_nothing(
    db: Session,  # noqa: F811
    tmp_path: Path,
    second: list[Any],
) -> None:
    workflow_id = workflow_with(db, image("home.png"))
    llm = FakeLLMProvider(responses=[answer(blocking=True), *second])

    result, found = run_flutter_check(db, tmp_path, workflow_id, llm)

    assert result.status.value == "failed"  # the usual comparison's blocking finding stands
    assert [f["rule"] for f in found] == ["VIS-10"]
    assert "mockup comparison failed" in result.stdout
    assert [r.status for r in executions(db, workflow_id)] == [
        AgentExecutionStatus.SUCCEEDED,
        AgentExecutionStatus.FAILED,
    ]


def test_the_mockups_share_the_image_limit_and_what_is_left_out_is_said(
    db: Session,  # noqa: F811
) -> None:
    workflow_id = workflow_with(db, *(image(f"m{n}.png") for n in range(1, 5)))
    llm = FakeLLMProvider(responses=[CLEAN])
    visual = VisualCheck(
        db,
        PreviewDeps(runner=None, image="x", report_dir=Path("r"), agent=VisualReviewAgent(llm)),  # type: ignore[arg-type]
    )
    screens = [Shot(f"CHANGED /p{n} mobile", b"png") for n in range(1, 7)]
    reference = Shot("REFERENCE /about mobile", b"png")
    outcome = preview_module._Outcome()

    visual._compare_mockups(outcome, [reference, *screens], None, {}, "page", workflow_id, 1)

    labels = llm.calls[0][1].content
    assert len(llm.calls[0][1].images) == 8 and "REFERENCE" not in labels
    assert "m3.png" in labels and "m4.png" not in labels and "/p5" in labels
    lines = "\n".join(outcome.lines)
    assert "over the 3 mockup limit): m4.png" in lines
    assert "(image limit): CHANGED /p6 mobile" in lines


def test_a_web_page_is_compared_with_the_mockups_too(
    db: Session,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeWeb:
        def run(self, spec: SandboxSpec, *, context: str = "validation"):
            out = spec.workspace_path / preview_module.PREVIEW_DIR / "out"
            pages = []
            for pid, route in (("c0", "/404"), ("r0", "/about")):
                (out / f"{pid}.png").write_bytes(pid.encode())
                pages.append(
                    {
                        "id": pid,
                        "route": route,
                        "viewport": [375, 800],
                        "status": 200,
                        "overflow_x": False,
                        "text_chars": 40,
                        "elements": [],
                        "console_errors": [],
                        "screenshot": f"{pid}.png",
                    }
                )
            (out / "manifest.json").write_text(json.dumps({"pages": pages}), encoding="utf-8")
            return sandbox_result()

    repo, base = committed_change(tmp_path, {"a.dart": "int x = 1;\n"}, {})
    (repo / "node_modules" / "next").mkdir(parents=True)  # nothing to install
    target = _Target("/404", "pages/404.jsx", "/about", "pages/about.jsx")
    monkeypatch.setattr(preview_module, "pinned_style", lambda db, wf: {})
    monkeypatch.setattr(preview_module, "pick_targets", lambda *a: [target])
    llm = FakeLLMProvider(responses=[CLEAN, answer(blocking=True, route="/404")])
    deps = PreviewDeps(
        runner=FakeWeb(),
        image="preview",
        report_dir=tmp_path / "report",
        agent=VisualReviewAgent(llm),
    )
    config = PreviewConfig(start="npm run start", vision=True)
    run = SimpleNamespace(content={"iteration": 1, "base_commit": base})
    workflow_id = workflow_with(db, image("home.png"))

    check = VisualCheck(db, deps).host_check(workflow_id, run, config)  # type: ignore[arg-type]
    result, found = check(repo)

    assert result.status.value == "passed", result.failure_reason
    assert [(f["rule"], f["path"], f["blocking"]) for f in found] == [
        ("VIS-11", "pages/404.jsx", False)
    ]
    compared = llm.calls[1][1].content
    assert "MOCKUP home.png" in compared and "CHANGED /404 mobile" in compared
    assert "REFERENCE" not in compared
