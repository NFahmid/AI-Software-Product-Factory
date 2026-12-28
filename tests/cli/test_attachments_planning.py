"""A request with files, run through the real graph to the product and design decisions.

Real graph, services, screens and database; the models are fakes.
"""

from __future__ import annotations

import json

from sqlalchemy import select

from gtaf_factory.agents.common.attachments import ATTACHMENTS_HEADING
from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.cli.screens.new_workflow import quick_workflow
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from tests.cli.support import ENTER
from tests.fakes.llm_provider import FakeLLMProvider
from tests.orchestrator.attachments.images import png
from tests.test_graph_api_integration import valid_design_response, valid_pm_response

APPROVE, REVISE, MARKDOWN, LATER = "1", "3", "6", "7"
PROBLEM = "A missed reading session should move to the next free slot."


def flat(text: str) -> str:
    return " ".join(text.replace("│", " ").split())


def files(tmp_path) -> list[str]:
    shot, notes = tmp_path / "home.png", tmp_path / "notes.md"
    shot.write_bytes(png())
    notes.write_text("Keep the existing progress.", encoding="utf-8")
    return [f"mockup:{shot}", str(notes)]


def prompts_of(llm: FakeLLMProvider, call: int) -> str:
    return "\n".join(m.content for m in llm.calls[call])


def versions(db, workflow_id) -> dict[ArtefactType, str]:
    db.expire_all()
    rows = db.scalars(select(Artefact).where(Artefact.workflow_id == workflow_id))
    return {row.type: row.prompt_version for row in rows if row.prompt_version}


def create(make_ctx, llm, *keys: str, attach: list[str], responses: list[str]):
    llm.responses.extend(responses)
    vision = FakeLLMProvider(responses=[json.dumps({"summary": "A calendar of sessions."})])
    ctx = make_ctx(*keys, vision_llm_for=lambda app: vision)
    workflow_id = quick_workflow(ctx, PROBLEM, attach)
    assert workflow_id is not None
    WorkflowDriver(ctx).drive(workflow_id)
    return workflow_id


def test_both_planning_agents_read_the_files_and_the_person_sees_them(
    make_ctx, llm, db, terminal, tmp_path
) -> None:
    workflow_id = create(
        make_ctx,
        llm,
        MARKDOWN,
        APPROVE,
        ENTER,  # no comment
        attach=files(tmp_path),
        responses=[valid_pm_response(), valid_design_response()],
    )

    assert db.get(Workflow, workflow_id).current_state == WorkflowState.READY_FOR_IMPLEMENTATION
    for call in (0, 1):  # the product agent, then the design agent
        text = prompts_of(llm, call)
        assert ATTACHMENTS_HEADING in text, call
        assert "A calendar of sessions." in text and "Keep the existing progress." in text, call
    made = versions(db, workflow_id)
    assert made[ArtefactType.USER_STORY] == "pm-v11" and made[ArtefactType.DESIGN] == "design-v11"
    out = flat(terminal.output)
    assert "Attached files" in out and "home.png" in out and "agents get its text" in out


def test_a_request_without_files_runs_with_the_current_prompts(make_ctx, llm, db, terminal) -> None:
    workflow_id = create(
        make_ctx,
        llm,
        APPROVE,
        ENTER,
        attach=[],
        responses=[valid_pm_response(), valid_design_response()],
    )

    assert not any(ATTACHMENTS_HEADING in prompts_of(llm, call) for call in (0, 1))
    made = versions(db, workflow_id)
    assert made[ArtefactType.USER_STORY] == "pm-v10" and made[ArtefactType.DESIGN] == "design-v10"
    assert "Attached files" not in terminal.output


def test_a_revised_story_is_written_from_the_files_again(make_ctx, llm, db, tmp_path) -> None:
    create(
        make_ctx,
        llm,
        REVISE,
        "Mention the calendar.",
        ENTER,
        LATER,
        attach=files(tmp_path),
        responses=[valid_pm_response(), valid_pm_response()],
    )

    assert len(llm.calls) == 2
    second = prompts_of(llm, 1)
    assert ATTACHMENTS_HEADING in second and "Mention the calendar." in second
