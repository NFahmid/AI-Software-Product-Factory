"""Rebuild the exact messages a stage's agent sent in a past workflow, without calling a model.

Each agent's own code builds its input from the workflow's stored artefacts, with a recording
provider in place of the model, so a replay sends the same thing the real run did (ported from the
earlier gym capture). Supported stages: ``pm`` and ``design``. Other stages return None and their
fixes are reported as "unmeasured".
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMUsage
from gtaf_factory.orchestrator.artefacts.service import ArtefactService

REPLAYABLE_STAGES = frozenset({"pm", "design"})


class RecordingLLM(LLMProvider):
    """Records what an agent would send and answers with nothing; no model is involved."""

    def __init__(self) -> None:
        self.messages: list[LLMMessage] = []

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        self.messages = list(messages)
        return LLMResponse("{}", "recording", "none", LLMUsage(0, 0))

    def supports_structured_output(self) -> bool:
        return False

    def after_system(self) -> list[LLMMessage]:
        return [m for m in self.messages if m.role.value != "system"]


def recorded_investigation(db: Session, workflow_id: uuid.UUID) -> str:
    """The investigation report the workflow's Design run was given ("" when there was none)."""
    from sqlalchemy import select

    events = db.scalars(
        select(AuditEvent)
        .where(AuditEvent.workflow_id == workflow_id)
        .order_by(AuditEvent.sequence)
    ).all()
    reports = [
        str((e.event_metadata or {}).get("report") or "")
        for e in events
        if (e.event_metadata or {}).get("event") == "investigation_done"
    ]
    return reports[-1] if reports else ""


def _pm(db: Session, workflow_id: uuid.UUID) -> list[LLMMessage] | None:
    from gtaf_factory.agents.pm.agent import PMAgent
    from gtaf_factory.agents.pm.input import (
        PMAgentInput,
        ProblemStatementInput,
        ResearchArtefactInput,
    )
    from gtaf_factory.orchestrator.attachments.service import request_attachments
    from gtaf_factory.orchestrator.repo_profile.context import pm_context
    from gtaf_factory.orchestrator.request_text import request_text
    from gtaf_factory.schemas.repo_profile import RepoProfileContent

    artefacts = ArtefactService(db)
    research = [
        a for a in artefacts.get_for_workflow(workflow_id) if a.type is ArtefactType.RESEARCH
    ]
    workflow = db.get(Workflow, workflow_id)
    title = workflow.name if workflow is not None else "request"
    content = artefacts.get_latest_version(research[0].artefact_id).content if research else {}
    data: PMAgentInput
    if content and "problem" not in content:
        description = str(content.get("description") or "")
        if not description.strip():
            return None
        data = ProblemStatementInput(
            title=title,
            description=description,
            attachments=request_attachments(db, workflow_id),
        )
    elif content:
        data = ResearchArtefactInput(
            research_id=str(content.get("research_id", "R-001")),
            problem=str(content.get("problem", "")),
            evidence=[str(x) for x in content.get("evidence") or []],
            affected_users=[str(x) for x in content.get("affected_users") or []],
            confidence=str(content.get("confidence", "")),
            opportunities=[str(x) for x in content.get("opportunities") or []],
        )
    else:
        text = request_text(db, workflow_id)
        if not text:
            return None
        data = ProblemStatementInput(title=title, description=text)
    profile = None
    if workflow is not None and workflow.repo_profile_id is not None:
        row = db.get(RepoProfile, workflow.repo_profile_id)
        if row is not None:
            ref = SimpleNamespace(
                content=RepoProfileContent.model_validate(row.content), run_metadata=lambda: {}
            )
            profile = pm_context(ref)  # type: ignore[arg-type]
    recorder = RecordingLLM()
    PMAgent(recorder).generate(data, repo_profile=profile)
    return recorder.after_system()


def _design(db: Session, workflow_id: uuid.UUID) -> list[LLMMessage] | None:
    from gtaf_factory.agents.design.agent import DesignAgent
    from gtaf_factory.agents.design.input import DesignAgentInput
    from gtaf_factory.orchestrator.attachments.service import request_attachments
    from gtaf_factory.orchestrator.design.service import DESIGN_REFERENCE_FILES_MAX_CHARS
    from gtaf_factory.orchestrator.repo_profile.context import pinned_context
    from gtaf_factory.orchestrator.repo_profile.references import references_for

    artefacts = ArtefactService(db)
    stories = [
        a for a in artefacts.get_for_workflow(workflow_id) if a.type is ArtefactType.USER_STORY
    ]
    if not stories:
        return None
    story = artefacts.get_latest_version(stories[-1].artefact_id)
    references = references_for(
        db, workflow_id, story.content, None, DESIGN_REFERENCE_FILES_MAX_CHARS
    )
    recorder = RecordingLLM()
    DesignAgent(recorder).generate(
        DesignAgentInput(
            story=story.content,
            source_story_id=story.artefact_id,
            source_story_version=story.version,
            project_context=pinned_context(db, workflow_id, "design"),
            reference_files=references.text,
            investigation=recorded_investigation(db, workflow_id),
            attachments=request_attachments(db, workflow_id),
        )
    )
    return recorder.after_system()


def capture_stage_messages(
    db: Session, workflow_id: uuid.UUID, stage: str
) -> list[LLMMessage] | None:
    """The non-system messages ``stage``'s agent sent in ``workflow_id`` (None: not replayable)."""
    builder = {"pm": _pm, "design": _design}.get(stage)
    return builder(db, workflow_id) if builder is not None else None
