"""What a workflow looks like in ClickUp: a task name, a status and a Markdown description.

Everything is read from the factory's own database (never from ClickUp), so the same workflow
always renders the same text and "send it again" is harmless. All text passes through the same
secret scrubber as the rest of the factory before it leaves the machine.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.approval import Approval, ApprovalType
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.repo_connection import RepoConnection
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.local_copies.readmodel import workflow_summary
from gtaf_factory.orchestrator.traceability.ids import DEFAULT_PROJECT_KEY, project_key_for

MAX_DESCRIPTION_CHARS = 14_000
MAX_NAME_CHARS = 200
MAX_TRANSITIONS_SHOWN = 40
MAX_REQUEST_CHARS = 700
MAX_TITLE_CHARS = 90

# What a person sees as the status. The first name that exists in the ClickUp list is used (case
# does not matter); when none exists the status is left alone and the description still says it.
# See docs/CLICKUP_SETUP.md for the statuses worth adding to the folder.
G_INTAKE = "intake"
G_APPROVAL = "approval"
G_DESIGN = "design"
G_ENGINEERING = "engineering"
G_REVIEW = "review"
G_READY = "ready"
G_ATTENTION = "attention"
G_FAILED = "failed"
G_CANCELLED = "cancelled"

STATUS_CHOICES: dict[str, tuple[str, ...]] = {
    G_INTAKE: ("backlog", "to do", "open"),
    G_APPROVAL: ("awaiting approval", "pending approval", "to do", "open"),
    G_DESIGN: ("design", "in design", "in progress"),
    G_ENGINEERING: ("in engineering", "engineering", "in progress"),
    G_REVIEW: ("in review", "review", "in progress"),
    G_READY: ("ready for review", "in review", "review", "in progress"),
    G_ATTENTION: ("needs attention", "blocked", "on hold", "in progress"),
    G_FAILED: ("failed", "needs attention", "blocked", "in progress"),
    G_CANCELLED: ("cancelled", "canceled", "rejected", "closed"),
}

STATE_GROUP: dict[WorkflowState, str] = {
    WorkflowState.NEW: G_INTAKE,
    WorkflowState.PM_RUNNING: G_INTAKE,
    WorkflowState.AWAITING_PRODUCT_APPROVAL: G_APPROVAL,
    WorkflowState.PRODUCT_REJECTED: G_CANCELLED,
    WorkflowState.APPROVED_FOR_DESIGN: G_DESIGN,
    WorkflowState.DESIGN_RUNNING: G_DESIGN,
    WorkflowState.DESIGN_COMPLETE: G_DESIGN,
    WorkflowState.READY_FOR_IMPLEMENTATION: G_DESIGN,
    WorkflowState.ENGINEERING_RUNNING: G_ENGINEERING,
    WorkflowState.CHANGES_REQUIRED: G_ENGINEERING,
    WorkflowState.CI_RUNNING: G_REVIEW,
    WorkflowState.REVIEW_RUNNING: G_REVIEW,
    WorkflowState.REVIEW_PASSED: G_REVIEW,
    WorkflowState.DRAFT_MR_CREATED: G_READY,
    WorkflowState.AWAITING_HUMAN_REVIEW: G_READY,
    WorkflowState.HUMAN_INTERVENTION_REQUIRED: G_ATTENTION,
    WorkflowState.MR_MERGED: G_READY,
    WorkflowState.MR_CLOSED: G_CANCELLED,
    WorkflowState.FAILED: G_FAILED,
    WorkflowState.CANCELLED: G_CANCELLED,
}

#: Plain words for the state, shown next to the exact state name.
STATE_WORDS: dict[WorkflowState, str] = {
    WorkflowState.NEW: "Created, not started",
    WorkflowState.PM_RUNNING: "The Product Manager agent is writing the user story",
    WorkflowState.AWAITING_PRODUCT_APPROVAL: "Waiting for a person to approve the user story",
    WorkflowState.PRODUCT_REJECTED: "The user story was rejected",
    WorkflowState.APPROVED_FOR_DESIGN: "User story approved",
    WorkflowState.DESIGN_RUNNING: "The Design agent is working",
    WorkflowState.DESIGN_COMPLETE: "Design written",
    WorkflowState.READY_FOR_IMPLEMENTATION: "Design ready, waiting to be built",
    WorkflowState.ENGINEERING_RUNNING: "The coding agent is building it",
    WorkflowState.CI_RUNNING: "The automatic checks are running",
    WorkflowState.REVIEW_RUNNING: "The Reviewer agent is reviewing",
    WorkflowState.CHANGES_REQUIRED: "Checks or review asked for changes; the coding agent will retry",
    WorkflowState.REVIEW_PASSED: "Checks and review passed",
    WorkflowState.DRAFT_MR_CREATED: "Draft merge request opened",
    WorkflowState.AWAITING_HUMAN_REVIEW: "Waiting for a person to review the merge request",
    WorkflowState.HUMAN_INTERVENTION_REQUIRED: "Stopped: a person has to decide what happens next",
    WorkflowState.MR_MERGED: "The merge request was merged",
    WorkflowState.MR_CLOSED: "The merge request was closed without merging",
    WorkflowState.FAILED: "Failed (it may be resumed)",
    WorkflowState.CANCELLED: "Cancelled",
}

APPROVAL_LABELS: dict[ApprovalType, str] = {
    ApprovalType.PRODUCT_APPROVAL: "User story (product) decision",
    ApprovalType.DESIGN_APPROVAL: "Design decision",
    ApprovalType.FINAL_MR_REVIEW: "Final merge request review",
    ApprovalType.INTERVENTION_RESOLUTION: "Decision after the factory stopped",
    ApprovalType.MR_REVISION_REQUEST: "Request to address the merge request comments",
    ApprovalType.MR_COMMIT_ADOPTION: "Approval to build on commits people pushed",
}

#: States from which a design decision should already exist if the design gate was on.
_PAST_DESIGN = {
    WorkflowState.READY_FOR_IMPLEMENTATION,
    WorkflowState.ENGINEERING_RUNNING,
    WorkflowState.CI_RUNNING,
    WorkflowState.REVIEW_RUNNING,
    WorkflowState.CHANGES_REQUIRED,
    WorkflowState.REVIEW_PASSED,
    WorkflowState.DRAFT_MR_CREATED,
    WorkflowState.AWAITING_HUMAN_REVIEW,
    WorkflowState.MR_MERGED,
    WorkflowState.MR_CLOSED,
}


@dataclass(frozen=True)
class Snapshot:
    workflow_id: uuid.UUID
    repo_key: str
    repo_name: str
    task_name: str
    group: str
    state: WorkflowState
    description: str
    content_hash: str

    def status_for(self, available: list[str]) -> str | None:
        """The ClickUp status to set, or None when the list has none of the wanted names."""
        by_lower = {name.lower(): name for name in available}
        for wanted in STATUS_CHOICES[self.group]:
            if wanted in by_lower:
                return by_lower[wanted]
        return None


def repo_identity(db: Session, workflow: Workflow) -> tuple[str, str]:
    """``(key, display name)`` of the repository a workflow works on.

    The key is ``<gitlab host>/<project path>`` so it never changes with a label; the display name
    is the last path segment, which is what the ClickUp list is called.
    """
    project = project_key_for(db, workflow)
    gitlab_url = ""
    if workflow.repo_connection_id is not None:
        connection = db.get(RepoConnection, workflow.repo_connection_id)
        if connection is not None:
            gitlab_url = connection.gitlab_url
    defaults = GitLabSettings()
    if project == DEFAULT_PROJECT_KEY:
        project = defaults.gitlab_target_project.strip().strip("/") or "unknown-repository"
    host = urlsplit(gitlab_url or defaults.gitlab_url).netloc.lower() or "gitlab"
    project = project.strip().strip("/")
    name = project.rsplit("/", 1)[-1] or project
    return f"{host}/{project}", name


def build_snapshot(
    db: Session, workflow_id: uuid.UUID, *, review_url_template: str = ""
) -> Snapshot | None:
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        return None
    repo_key, repo_name = repo_identity(db, workflow)
    try:
        summary = workflow_summary(db, workflow_id, host="")
    except Exception:  # noqa: BLE001 - a half-written workflow still gets a task
        summary = {"story": {}, "iterations": [], "mr": None}
    state = workflow.current_state
    group = STATE_GROUP[state]
    raw_story = summary.get("story")
    story: dict[str, Any] = raw_story if isinstance(raw_story, dict) else {}
    request = _request_text(db, workflow_id)
    approvals = list(
        db.scalars(
            select(Approval)
            .where(Approval.workflow_id == workflow_id)
            .order_by(Approval.timestamp, Approval.approval_id)
        )
    )
    transitions = list(
        db.scalars(
            select(AuditEvent)
            .where(
                AuditEvent.workflow_id == workflow_id,
                AuditEvent.event_type == AuditEventType.STATE_TRANSITIONED,
            )
            .order_by(AuditEvent.sequence)
        )
    )
    mr = summary.get("mr") if isinstance(summary.get("mr"), dict) else None
    rounds = _rounds(db, workflow_id, summary.get("iterations") or [])
    lines: list[str] = []
    lines += _overview(workflow, state, mr, rounds, approvals)
    lines += _links(workflow, mr, review_url_template)
    lines += _audit(workflow, approvals, state)
    lines += _request(story, request)
    lines += _progress(rounds)
    lines += _history(transitions)
    lines += _details(workflow, state, repo_key)
    text = scrub("\n".join(lines))
    if len(text) > MAX_DESCRIPTION_CHARS:
        text = text[: MAX_DESCRIPTION_CHARS - 40].rstrip() + "\n\n_(shortened)_"
    title = str(story.get("title") or "").strip() or _short(workflow.name, MAX_TITLE_CHARS)
    task_name = scrub(f"{title} [wf-{str(workflow_id)[:8]}]")[:MAX_NAME_CHARS]
    digest = hashlib.sha256(f"{task_name}\n{group}\n{text}".encode()).hexdigest()
    return Snapshot(workflow_id, repo_key, repo_name, task_name, group, state, text, digest)


# ----- the results of every attempt -------------------------------------------------------------


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _results(db: Session, workflow_id: uuid.UUID) -> tuple[dict[int, Any], dict[int, Any]]:
    """The check result and the review of every attempt, by attempt number.

    The shared read model keeps only the newest version of each record, so the earlier attempts
    would look as if nothing had run; every stored version is read here instead.
    """
    service = ArtefactService(db)
    best: dict[ArtefactType, dict[int, tuple[Any, dict[str, Any]]]] = {
        ArtefactType.CI_RESULT: {},
        ArtefactType.REVIEW_REPORT: {},
    }
    seen: set[uuid.UUID] = set()
    for ref in service.get_for_workflow(workflow_id):
        if ref.type not in best or ref.artefact_id in seen:
            continue
        seen.add(ref.artefact_id)
        for version in service.get_history(ref.artefact_id):
            content = version.content if isinstance(version.content, dict) else {}
            number = _int(content.get("iteration"))
            if number is None:
                continue
            slot = best[ref.type]
            if number not in slot or version.created_at > slot[number][0]:
                slot[number] = (version.created_at, content)
    return (
        {n: c for n, (_, c) in best[ArtefactType.CI_RESULT].items()},
        {n: c for n, (_, c) in best[ArtefactType.REVIEW_REPORT].items()},
    )


def _rounds(
    db: Session, workflow_id: uuid.UUID, iterations: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    try:
        cis, reviews = _results(db, workflow_id)
    except Exception:  # noqa: BLE001 - the card still shows what the summary has
        cis, reviews = {}, {}
    out = []
    for item in iterations:
        number = _int(item.get("iteration")) or 1
        out.append({**item, "ci": cis.get(number), "review": reviews.get(number)})
    return out


def _failing(ci: dict[str, Any]) -> tuple[list[str], list[str]]:
    """``(required checks that did not pass, optional checks that did not pass)``."""
    required: list[str] = []
    optional: list[str] = []
    for check in ci.get("checks") or []:
        if not isinstance(check, dict) or check.get("status") in ("passed", "skipped"):
            continue
        (required if check.get("required") else optional).append(str(check.get("name") or "?"))
    return required, optional


def _checks_phrase(ci: dict[str, Any] | None) -> str:
    if not ci:
        return "no check result recorded"
    required, optional = _failing(ci)
    if required:
        return f"automatic checks failed ({', '.join(required[:5])})"
    status = str(ci.get("status") or "")
    if status and status != "passed":
        return f"automatic checks {status.replace('_', ' ')}"
    if optional:
        return f"required checks passed; optional check failed ({', '.join(optional[:5])})"
    return "all automatic checks passed"


def _review_phrase(round_: dict[str, Any]) -> str:
    review = round_.get("review")
    if review:
        decision = str(review.get("decision") or "").lower()
        if decision == "passed":
            return "review passed"
        if decision == "changes_required":
            return "the reviewer asked for changes"
        return f"review: {decision.replace('_', ' ') or 'no decision'}"
    ci = round_.get("ci")
    if ci and _failing(ci)[0]:
        return "review not reached (checks failed first)"
    return "no review recorded yet" if ci else "no review recorded"


# ----- sections ---------------------------------------------------------------------------------


def _next_step(state: WorkflowState, mr: dict[str, Any] | None) -> str:
    if state is WorkflowState.AWAITING_PRODUCT_APPROVAL:
        return "Approve or reject the user story in the factory."
    if state in (WorkflowState.AWAITING_HUMAN_REVIEW, WorkflowState.DRAFT_MR_CREATED):
        if mr and mr.get("url"):
            label = f"merge request !{mr['iid']}" if mr.get("iid") else "the merge request"
            return f"Review {label}: [open it]({mr['url']}). Merge it, or ask for changes."
        return "Review the merge request."
    if state is WorkflowState.HUMAN_INTERVENTION_REQUIRED:
        return "Decide what happens next: the factory stopped and needs a person's decision."
    if state is WorkflowState.FAILED:
        return "Nothing yet; an operator can resume or cancel it."
    if state in (
        WorkflowState.PRODUCT_REJECTED,
        WorkflowState.CANCELLED,
        WorkflowState.MR_MERGED,
        WorkflowState.MR_CLOSED,
    ):
        return "Nothing: this workflow is closed."
    return "Nothing: the factory is working on it."


def _approved_by(approvals: list[Approval]) -> str:
    names = {
        ApprovalType.PRODUCT_APPROVAL: "user story",
        ApprovalType.DESIGN_APPROVAL: "design",
        ApprovalType.FINAL_MR_REVIEW: "merge request",
    }
    latest: dict[ApprovalType, Approval] = {}
    for item in approvals:
        if item.approval_type in names:
            latest[item.approval_type] = item
    parts = []
    for kind, label in names.items():
        chosen = latest.get(kind)
        if (
            chosen is not None
            and str(getattr(chosen.decision, "value", chosen.decision)).upper() == "APPROVED"
        ):
            parts.append(f"{label}: {_cell(chosen.approved_by)}")
    return " · ".join(parts)


def _overview(
    workflow: Workflow,
    state: WorkflowState,
    mr: dict[str, Any] | None,
    rounds: list[dict[str, Any]],
    approvals: list[Approval],
) -> list[str]:
    out = [
        f"**Where it stands:** {STATE_WORDS[state]}  ",
        f"**Needs from you:** {_next_step(state, mr)}  ",
    ]
    if rounds:
        last = rounds[-1]
        attempts = "1 attempt" if len(rounds) == 1 else f"{len(rounds)} attempts"
        out.append(
            f"**Effort so far:** {attempts} · {last.get('files', 0)} files changed "
            f"(+{last.get('additions', 0)} −{last.get('deletions', 0)}) · "
            f"{_checks_phrase(last.get('ci'))} · {_review_phrase(last)}  "
        )
    out.append(
        f"**Started by:** {_cell(workflow.created_by)} on {_when(workflow.created_at)} UTC  "
    )
    approved = _approved_by(approvals)
    out.append(f"**Approved by:** {approved if approved else 'nothing approved yet'}")
    out.append("")
    return out


def _links(workflow: Workflow, mr: dict[str, Any] | None, review_template: str) -> list[str]:
    out = ["## Links", ""]
    if mr and mr.get("url"):
        label = f"!{mr['iid']}" if mr.get("iid") else "Merge request"
        title = f" {mr['title']}" if mr.get("title") else ""
        out.append(f"- **Merge request:** [{label}{title}]({mr['url']})")
        if mr.get("source_branch") and mr.get("target_branch"):
            out.append(f"  - branch `{mr['source_branch']}` into `{mr['target_branch']}`")
    else:
        out.append("- **Merge request:** not opened yet")
    if review_template:
        url = review_template.replace("{workflow_id}", str(workflow.workflow_id))
        out.append(f"- **Review page (changes and tests):** [open]({url})")
    out.append("")
    return out


def _audit(workflow: Workflow, approvals: list[Approval], state: WorkflowState) -> list[str]:
    out = [
        "## Who did what",
        "",
        "| When (UTC) | What | Who | Comment |",
        "|---|---|---|---|",
        f"| {_when(workflow.created_at)} | Workflow started | {_cell(workflow.created_by)} | |",
    ]
    for item in approvals:
        label = APPROVAL_LABELS.get(item.approval_type, str(item.approval_type))
        decision = getattr(item.decision, "value", str(item.decision)).replace("_", " ").lower()
        out.append(
            f"| {_when(item.timestamp)} | {label}: **{decision}** | "
            f"{_cell(item.approved_by)} | {_cell(item.comment or '', 200)} |"
        )
    kinds = {a.approval_type for a in approvals}
    if ApprovalType.DESIGN_APPROVAL not in kinds and state in _PAST_DESIGN:
        out.append(
            "| | Design decision | _none recorded: the design approval step is optional_ | |"
        )
    out.append("")
    return out


def _request(story: dict[str, Any], request: str) -> list[str]:
    out = ["## What was asked for", ""]
    if story.get("title"):
        if story.get("as_a") and story.get("i_want"):
            out.append(
                f"As a {story['as_a']}, I want {story['i_want']}, "
                f"so that {story.get('so_that') or '...'}"
            )
        criteria = story.get("criteria") or []
        if criteria:
            out += ["", "**It is done when:**"] + [f"- {c}" for c in criteria[:20]]
        out.append("")
    if request:
        label = "Original request" if story.get("title") else "Request"
        out += [f"**{label}:** {_cell(request, MAX_REQUEST_CHARS)}", ""]
    return out


def _progress(rounds: list[dict[str, Any]]) -> list[str]:
    if not rounds:
        return []
    out = ["## Attempts", ""]
    for item in rounds:
        error = item.get("error")
        if error and error.get("message"):
            out.append(f"- **Attempt {item['iteration']}:** the coding agent stopped")
            out.append(f"  - problem: {_cell(str(error['message']), 200)}")
            continue
        out.append(
            f"- **Attempt {item['iteration']}:** {item.get('files', 0)} files changed "
            f"(+{item.get('additions', 0)} −{item.get('deletions', 0)}) · "
            f"{_checks_phrase(item.get('ci'))} · {_review_phrase(item)}"
        )
        review = item.get("review") or {}
        if str(review.get("decision") or "").lower() == "changes_required" and review.get(
            "summary"
        ):
            out.append(f"  - reviewer: {_cell(str(review['summary']), 300)}")
    out.append("")
    return out


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone(UTC)


def _duration(start: datetime | None, end: datetime | None) -> str:
    a, b = _utc(start), _utc(end)
    if a is None or b is None:
        return ""
    minutes = max(0, int((b - a).total_seconds())) // 60
    if minutes < 1:
        return "under a minute"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def _history(transitions: list[AuditEvent]) -> list[str]:
    if not transitions:
        return []
    first = max(0, len(transitions) - MAX_TRANSITIONS_SHOWN)
    out = ["## Timeline (UTC)", ""]
    if first:
        out.append(f"_(the last {len(transitions) - first} of {len(transitions)} steps)_")
    for index in range(first, len(transitions)):
        event = transitions[index]
        to_state = str((event.event_metadata or {}).get("to_state") or "")
        try:
            words = STATE_WORDS[WorkflowState(to_state)]
        except ValueError:
            words = to_state or "?"
        if index + 1 < len(transitions):
            took = f" · {_duration(event.timestamp, transitions[index + 1].timestamp)}"
        else:
            took = " · current step"
        out.append(f"- {_when(event.timestamp)} · {words}{took}")
    out.append("")
    return out


def _details(workflow: Workflow, state: WorkflowState, repo_key: str) -> list[str]:
    status = getattr(workflow.status, "value", str(workflow.status))
    return [
        "## Technical details",
        "",
        f"- Exact state: `{state.value}` · workflow status `{status}` · "
        f"correction rounds so far: {workflow.iteration_count}",
        f"- Repository: `{repo_key}`",
        f"- Workflow id: `{workflow.workflow_id}`",
        f"- Last workflow activity: {_when(workflow.updated_at)} UTC",
        "",
        "_Written by the AI Agent Product Factory and rewritten as the workflow moves. "
        "Edit nothing in this description by hand: your changes are overwritten. "
        "Comments are safe._",
    ]


def _request_text(db: Session, workflow_id: uuid.UUID) -> str:
    service = ArtefactService(db)
    for ref in service.get_for_workflow(workflow_id):
        if ref.type is ArtefactType.RESEARCH:
            content = service.get_latest_version(ref.artefact_id).content
            if isinstance(content, dict):
                return str(content.get("description") or "").strip()
    return ""


def _when(value: datetime | None) -> str:
    moment = _utc(value)
    return "?" if moment is None else moment.strftime("%Y-%m-%d %H:%M")


def _cell(value: str, limit: int = 120) -> str:
    text = " ".join(str(value).split()).replace("|", "/")
    return text[:limit] + ("..." if len(text) > limit else "")


def _short(text: str, limit: int) -> str:
    """Cut at a word boundary so a task name never ends mid-word."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:") + "..."
