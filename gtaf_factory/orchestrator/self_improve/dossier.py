"""The whole-workflow evidence pack ("dossier") read by the post-workflow judge and diagnostician.

``build_dossier`` collects, from stored artefacts, audit events and agent executions:

* the user's raw request (never a PM rewrite), the files attached to it, the repository and its
  profile summary;
* the PM output: stories, acceptance criteria and the request-coverage list (R1..Rn);
* the design;
* every engineering attempt with its CI result and review round (grouped by iteration);
* escalations, failures, retries, resumes, the state timeline and the per-agent costs;
* the final state, branch, commits and merge request.

``render_dossier`` turns it into sectioned text within a character budget: older attempts are
shortened first; the latest attempt, failing CI checks and blocking review issues are always kept.
The diff, file excerpts and live-run evidence are added by the caller (``evaluate.py``).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.repo_connection import RepoConnection
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.attachments.service import AttachmentService, render_block

#: Factory stages a finding can be blamed on (same names as the meta-diagnostician uses).
STAGES: tuple[str, ...] = (
    "repo_profile",
    "pm",
    "investigation",
    "design",
    "engineer",
    "validation",
    "reviewer",
)
FINISHED_OK_STATES = frozenset(
    {"AWAITING_HUMAN_REVIEW", "DRAFT_MR_CREATED", "MR_MERGED", "MR_CLOSED"}
)

_TIMELINE_EVENTS = frozenset(
    {
        AuditEventType.STATE_TRANSITIONED,
        AuditEventType.FAILURE,
        AuditEventType.RETRY,
        AuditEventType.WORKFLOW_RESUMED,
        AuditEventType.HUMAN_APPROVAL,
        AuditEventType.HUMAN_REJECTION,
        AuditEventType.HUMAN_REVISION_REQUESTED,
        AuditEventType.MR_CREATED,
    }
)
_EXTRA_TIMELINE_NAMES = frozenset(
    {
        "LOOP_LIMIT_REACHED",
        "ESCALATION_ENTERED",
        "INTERVENTION_RESOLVED",
        "ITERATIONS_GRANTED",
        "CI_GATE_EVALUATED",
        "REVIEW_FAILED",
    }
)


@dataclass(frozen=True)
class Attempt:
    """One engineering iteration with the CI run and review round that followed it."""

    iteration: int
    engineering: dict[str, Any] | None
    ci: dict[str, Any] | None
    review: dict[str, Any] | None
    patch: str = ""
    patch_truncated: bool = False


@dataclass
class WorkflowDossier:
    workflow_id: uuid.UUID
    name: str
    final_state: str
    iteration_count: int
    project_path: str
    raw_statement: str
    repo_profile_summary: str = ""
    #: The files attached to the request, as one data block ("" when there are none).
    attachments: str = ""
    stories: list[dict[str, Any]] = field(default_factory=list)
    design: dict[str, Any] | None = None
    attempts: list[Attempt] = field(default_factory=list)
    escalations: list[dict[str, Any]] = field(default_factory=list)
    timeline: list[str] = field(default_factory=list)
    costs: list[str] = field(default_factory=list)
    total_cost_usd: float | None = None
    branch: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    merge_request: dict[str, Any] | None = None

    @property
    def reached_mr(self) -> bool:
        return self.final_state in FINISHED_OK_STATES

    @property
    def acceptance_criteria(self) -> list[tuple[str, str]]:
        """(id, text) pairs: ``S1.AC2`` style ids, stable across renders."""
        found: list[tuple[str, str]] = []
        for s_idx, story in enumerate(self.stories, 1):
            for c_idx, text in enumerate(story.get("acceptance_criteria") or [], 1):
                found.append((f"S{s_idx}.AC{c_idx}", str(text)))
        return found

    @property
    def requirement_ids(self) -> set[str]:
        ids: set[str] = set()
        for story in self.stories:
            for req in story.get("requirements") or []:
                if isinstance(req, dict) and req.get("id"):
                    ids.add(str(req["id"]))
        return ids

    @property
    def latest_attempt(self) -> Attempt | None:
        return self.attempts[-1] if self.attempts else None

    @property
    def changed_files(self) -> list[str]:
        latest = self.latest_attempt
        if latest is None or latest.engineering is None:
            return []
        return [str(p) for p in latest.engineering.get("changed_files") or []]

    def combined_patch(self, max_chars: int = 120_000) -> str:
        """Every attempt's patch in order (each one is relative to the attempt before it)."""
        parts = [
            f"# iteration {a.iteration}{' (truncated)' if a.patch_truncated else ''}\n{a.patch}"
            for a in self.attempts
            if a.patch
        ]
        text = "\n".join(parts)
        if len(text) > max_chars:
            text = text[:max_chars] + "\n... [patch truncated to budget] ...\n"
        return text


# ----- building ------------------------------------------------------------------------------


def _key(row: Artefact) -> tuple[datetime, int]:
    return (row.created_at, row.version)


def _latest_per_lineage(rows: list[Artefact], kind: ArtefactType) -> list[Artefact]:
    latest: dict[uuid.UUID, Artefact] = {}
    for row in rows:
        if row.type is not kind:
            continue
        current = latest.get(row.artefact_id)
        if current is None or row.version > current.version:
            latest[row.artefact_id] = row
    return sorted(latest.values(), key=_key)


def _by_iteration(rows: list[Artefact], kind: ArtefactType) -> dict[int, dict[str, Any]]:
    """Latest content per ``iteration`` (versions without one count as iteration 1)."""
    found: dict[int, tuple[tuple[datetime, int], dict[str, Any]]] = {}
    for row in rows:
        if row.type is not kind:
            continue
        content = dict(row.content or {})
        iteration = content.get("iteration")
        it = int(iteration) if isinstance(iteration, int) and iteration >= 1 else 1
        if it not in found or _key(row) > found[it][0]:
            found[it] = (_key(row), content)
    return {it: content for it, (_k, content) in found.items()}


def _patches_by_iteration(
    rows: list[Artefact], runs: dict[int, dict[str, Any]]
) -> dict[int, tuple[str, bool]]:
    """Map each engineering iteration to the patch of the logs artefact of the same run."""
    by_run: dict[str, tuple[str, bool]] = {}
    for row in rows:
        if row.type is not ArtefactType.CODE_EXECUTION_RESULT:
            continue
        content = row.content or {}
        run_id = str(content.get("run_id") or "")
        patch = content.get("patch")
        if run_id and isinstance(patch, str):
            by_run[run_id] = (patch, bool(content.get("patch_truncated")))
    return {
        it: by_run[str(run.get("run_id"))]
        for it, run in runs.items()
        if str(run.get("run_id") or "") in by_run
    }


def _profile_summary(profile: RepoProfile | None) -> str:
    if profile is None:
        return ""
    content = profile.content or {}
    keep: dict[str, Any] = {}
    for key, value in content.items():
        if isinstance(value, (str, int, float, bool)) and len(str(value)) <= 300:
            keep[key] = value
        elif isinstance(value, list) and value and all(isinstance(v, str) for v in value):
            keep[key] = value[:12]
    commands = content.get("commands")
    if isinstance(commands, list):
        keep["commands"] = [
            f"{c.get('kind')}: {c.get('command')}" for c in commands[:10] if isinstance(c, dict)
        ]
    text = json.dumps(keep, ensure_ascii=False, default=str)
    return f"{profile.project_path}@{profile.branch} ({profile.commit_sha[:10]}): {text}"[:3000]


def _timeline(db: Session, workflow_id: uuid.UUID) -> list[str]:
    events = db.scalars(
        select(AuditEvent)
        .where(AuditEvent.workflow_id == workflow_id)
        .order_by(AuditEvent.sequence)
    ).all()
    lines: list[str] = []
    previous: datetime | None = None
    for ev in events:
        name = getattr(ev.event_type, "value", str(ev.event_type))
        if ev.event_type not in _TIMELINE_EVENTS and name not in _EXTRA_TIMELINE_NAMES:
            continue
        meta = ev.event_metadata or {}
        if ev.event_type is AuditEventType.STATE_TRANSITIONED:
            detail = f"{meta.get('from_state', '?')} -> {meta.get('to_state', '?')}"
        else:
            detail = ", ".join(
                f"{k}={str(v)[:120]}"
                for k, v in meta.items()
                if k in {"reason", "error", "message", "stage", "agent", "iteration", "attempt"}
            )
        gap = ""
        if previous is not None and ev.timestamp is not None:
            seconds = int((ev.timestamp - previous).total_seconds())
            gap = f" (+{seconds // 60}m{seconds % 60:02d}s)"
        previous = ev.timestamp or previous
        stamp = ev.timestamp.strftime("%H:%M:%S") if ev.timestamp else "--:--:--"
        lines.append(f"{stamp}{gap} {name} {detail}".rstrip())
    return lines[-80:]


def _costs(db: Session, workflow_id: uuid.UUID) -> tuple[list[str], float | None]:
    try:
        from gtaf_factory.orchestrator.costs.summary import CostSummaryService

        summary = CostSummaryService(db).for_workflow(workflow_id)
    except Exception:  # noqa: BLE001 - costs are context, not required
        return [], None
    lines = [
        f"{agent.display_name}: {agent.run_count} run(s), ${agent.total_cost_usd:.4f}, "
        f"{int(agent.duration_seconds)}s"
        for agent in summary.agents
    ]
    try:
        total = float(summary.total_cost_usd)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        total = float(sum(a.total_cost_usd for a in summary.agents))
    return lines, total


def build_dossier(
    db: Session, workflow_id: uuid.UUID, *, fallback_statement: str = ""
) -> WorkflowDossier:
    from gtaf_factory.orchestrator.self_improve.evaluate import extract_raw_problem_statement

    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise LookupError(f"Workflow {workflow_id} does not exist.")
    rows = ArtefactService(db).get_for_workflow(workflow_id)

    project_path = ""
    if workflow.repo_connection_id is not None:
        conn = db.get(RepoConnection, workflow.repo_connection_id)
        project_path = conn.project_path if conn is not None else ""
    profile = db.get(RepoProfile, workflow.repo_profile_id) if workflow.repo_profile_id else None
    if not project_path and profile is not None:
        project_path = profile.project_path

    stories = [dict(r.content or {}) for r in _latest_per_lineage(rows, ArtefactType.USER_STORY)]
    designs = _latest_per_lineage(rows, ArtefactType.DESIGN)
    runs = _by_iteration(rows, ArtefactType.ENGINEERING_RUN)
    cis = _by_iteration(rows, ArtefactType.CI_RESULT)
    reviews = _by_iteration(rows, ArtefactType.REVIEW_REPORT)
    patches = _patches_by_iteration(rows, runs)
    attempts = [
        Attempt(
            iteration=it,
            engineering=runs.get(it),
            ci=cis.get(it),
            review=reviews.get(it),
            patch=patches.get(it, ("", False))[0],
            patch_truncated=patches.get(it, ("", False))[1],
        )
        for it in sorted({*runs, *cis, *reviews})
    ]
    escalations = [
        dict(r.content or {}) for r in _latest_per_lineage(rows, ArtefactType.ESCALATION_REPORT)
    ]
    mrs = _latest_per_lineage(rows, ArtefactType.MERGE_REQUEST)
    costs, total = _costs(db, workflow_id)

    latest_run = runs[max(runs)] if runs else {}
    try:
        statement = extract_raw_problem_statement(
            db, workflow_id, fallback_statement=fallback_statement
        )
    except Exception:  # noqa: BLE001 - a dossier without a statement is still useful
        statement = fallback_statement or workflow.name
    return WorkflowDossier(
        workflow_id=workflow_id,
        name=workflow.name,
        final_state=str(getattr(workflow.current_state, "value", workflow.current_state)),
        iteration_count=workflow.iteration_count,
        project_path=project_path,
        raw_statement=statement,
        repo_profile_summary=_profile_summary(profile),
        attachments=render_block(AttachmentService(db).list_for_workflow(workflow_id)),
        stories=stories,
        design=dict(designs[-1].content or {}) if designs else None,
        attempts=attempts,
        escalations=escalations,
        timeline=_timeline(db, workflow_id),
        costs=costs,
        total_cost_usd=total,
        branch=latest_run.get("branch"),
        base_sha=latest_run.get("base_sha_before"),
        head_sha=latest_run.get("commit_sha") or latest_run.get("remote_branch_sha"),
        merge_request=dict(mrs[-1].content or {}) if mrs else None,
    )


# ----- rendering -----------------------------------------------------------------------------


def _clip(text: Any, limit: int) -> str:
    s = str(text or "").strip()
    return s if len(s) <= limit else s[: max(0, limit - 15)] + " ...[clipped]"


def _render_story(idx: int, story: dict[str, Any]) -> str:
    lines = [
        f"Story S{idx}: {story.get('title', '')}",
        f"  As a {story.get('as_a', '')}, I want {story.get('i_want', '')}, "
        f"so that {story.get('so_that', '')}",
        "  Acceptance criteria:",
    ]
    for c_idx, text in enumerate(story.get("acceptance_criteria") or [], 1):
        lines.append(f"    S{idx}.AC{c_idx}: {_clip(text, 400)}")
    reqs = story.get("requirements") or []
    if reqs:
        lines.append("  Request coverage (PM's split of the raw request):")
        for req in reqs:
            if not isinstance(req, dict):
                continue
            covered = req.get("covered_by") or []
            lines.append(
                f"    {req.get('id')}: [{req.get('status')}] {_clip(req.get('text'), 300)}"
                + (f" -> AC {covered}" if covered else "")
                + (f" (reason: {_clip(req.get('reason'), 160)})" if req.get("reason") else "")
            )
    for key in ("assumptions", "open_questions", "preserved_behaviours"):
        values = story.get(key) or []
        if values:
            lines.append(f"  {key}: " + "; ".join(_clip(v, 200) for v in values[:8]))
    return "\n".join(lines)


def _render_ci(ci: dict[str, Any] | None, *, full: bool) -> str:
    if not ci:
        return "    CI: not run"
    counts = ci.get("counts") or {}
    head = (
        f"    CI: {ci.get('status', '?')} (passed {counts.get('passed', '?')}/"
        f"{counts.get('total', '?')}; failed required: "
        f"{', '.join(ci.get('failed_required_checks') or []) or 'none'})"
    )
    lines = [head]
    for check in ci.get("checks") or []:
        if not isinstance(check, dict):
            continue
        failed = check.get("status") not in {"passed", "skipped"}
        if not failed and not full:
            continue
        line = f"      - {check.get('name')}: {check.get('status')}"
        if failed:
            reason = check.get("failure_reason") or check.get("failure_category") or ""
            stderr = (check.get("stderr") or {}).get("text") if check.get("stderr") else ""
            line += f" {_clip(reason, 200)}"
            if stderr:
                line += f"\n        stderr: {_clip(stderr, 600 if full else 250)}"
        lines.append(line)
    for finding in ci.get("ui_findings") or []:
        if isinstance(finding, dict):
            lines.append(
                f"      UI {finding.get('rule')}{' (blocking)' if finding.get('blocking') else ''}: "
                f"{_clip(finding.get('message') or finding.get('detail') or finding, 200)}"
            )
    return "\n".join(lines)


def _render_review(review: dict[str, Any] | None, *, full: bool) -> str:
    if not review:
        return "    Review: none"
    lines = [f"    Review: {review.get('decision', '?')} - {_clip(review.get('summary'), 500)}"]
    for result in review.get("criteria_results") or []:
        if isinstance(result, dict) and (full or result.get("verdict") != "met"):
            lines.append(
                f"      {result.get('criterion_id')}: {result.get('verdict')} "
                f"{_clip(result.get('evidence'), 200 if full else 120)}"
            )
    for issue in review.get("blocking_issues") or []:
        text = issue.get("description") if isinstance(issue, dict) else issue
        loc = issue.get("location") if isinstance(issue, dict) else None
        lines.append(f"      BLOCKING: {_clip(text, 300)}" + (f" @ {loc}" if loc else ""))
    if full:
        for issue in (review.get("non_blocking_issues") or [])[:8]:
            text = issue.get("description") if isinstance(issue, dict) else issue
            lines.append(f"      note: {_clip(text, 200)}")
        for gap in (review.get("test_gaps") or [])[:5]:
            text = gap.get("behaviour") if isinstance(gap, dict) else gap
            lines.append(f"      test gap: {_clip(text, 200)}")
    return "\n".join(lines)


def _render_attempt(attempt: Attempt, *, full: bool) -> str:
    run = attempt.engineering or {}
    head = f"  Iteration {attempt.iteration}: engineering {run.get('status', 'not recorded')}"
    lines = [head]
    if run.get("failed_phase") or run.get("error_message"):
        lines.append(
            f"    failure: phase={run.get('failed_phase')} category={run.get('error_category')} "
            f"{_clip(run.get('error_message'), 500 if full else 200)}"
        )
    changed = run.get("changed_files") or []
    if changed:
        lines.append(f"    changed ({len(changed)}): " + ", ".join(map(str, changed[:30])))
    retries = (run.get("retries") or {}).get("total")
    if retries:
        lines.append(f"    harness retries: {retries}")
    lines.append(_render_ci(attempt.ci, full=full))
    lines.append(_render_review(attempt.review, full=full))
    return "\n".join(lines)


def _render_attachments(block: str, limit: int) -> str:
    """The request's files. What does not fit is said to be missing, so a reader does not take a
    requirement from the unshown part for something the factory added on its own."""
    head = (
        "## Files attached to the request (part of what was asked; the written request wins "
        "over them)\n"
    )
    if len(block) <= limit:
        return head + block
    return (
        head
        + block[:limit]
        + "\n... [the rest of the attached files is not shown here: do not call something added "
        "scope only because you cannot find it]"
    )


def render_dossier(dossier: WorkflowDossier, *, budget_chars: int = 60_000) -> str:
    """Sectioned text for the judge. Shortens the oldest attempts first to fit the budget."""
    head = [
        "## Workflow",
        f"name: {dossier.name}",
        f"repository: {dossier.project_path or '(unknown)'}",
        f"final state: {dossier.final_state}; correction rounds: {dossier.iteration_count}",
        f"branch: {dossier.branch or '-'}; base {str(dossier.base_sha or '-')[:10]} -> head "
        f"{str(dossier.head_sha or '-')[:10]}",
    ]
    if dossier.merge_request:
        mr = dossier.merge_request
        head.append(f"merge request: !{mr.get('mr_iid')} {mr.get('mr_url', '')}")
    if dossier.total_cost_usd is not None:
        head.append(f"total model cost: ${dossier.total_cost_usd:.4f}")
    sections = ["\n".join(head)]
    if dossier.attachments:
        sections.append(_render_attachments(dossier.attachments, budget_chars // 3))
    if dossier.repo_profile_summary:
        sections.append(
            "## Repository profile (shared context all agents saw)\n"
            + _clip(dossier.repo_profile_summary, 3000)
        )
    if dossier.stories:
        sections.append(
            "## PM output\n"
            + "\n\n".join(_render_story(i, s) for i, s in enumerate(dossier.stories, 1))
        )
    else:
        sections.append("## PM output\n(no user story was produced)")
    if dossier.design:
        sections.append(
            "## Design output\n"
            + _clip(json.dumps(dossier.design, ensure_ascii=False, default=str), 8000)
        )
    if dossier.escalations:
        esc_lines = []
        for esc in dossier.escalations:
            esc_lines.append(
                f"- {esc.get('reason')} -> {esc.get('outcome')} after "
                f"{esc.get('iteration_count')} round(s); unresolved: "
                + "; ".join(
                    _clip(u.get("description"), 200)
                    for u in (esc.get("unresolved_blocking_issues") or [])[:6]
                    if isinstance(u, dict)
                )
            )
        sections.append("## Escalations\n" + "\n".join(esc_lines))
    if dossier.costs:
        sections.append("## Cost per agent\n" + "\n".join(dossier.costs))
    if dossier.timeline:
        sections.append(
            "## Timeline (state changes, failures, retries, resumes)\n"
            + "\n".join(dossier.timeline)
        )

    fixed = "\n\n".join(sections)
    remaining = max(4000, budget_chars - len(fixed))
    attempts = dossier.attempts
    rendered: list[str] = []
    # Latest attempt in full; older ones short, newest first, until the budget runs out.
    if attempts:
        rendered.append(_render_attempt(attempts[-1], full=True))
        used = len(rendered[0])
        for attempt in reversed(attempts[:-1]):
            block = _render_attempt(attempt, full=False)
            if used + len(block) > remaining:
                rendered.append(f"  Iteration {attempt.iteration}: (omitted for space)")
                continue
            rendered.append(block)
            used += len(block)
        rendered.reverse()
    attempts_text = "## Engineering attempts, CI and review rounds\n" + (
        "\n".join(rendered) if rendered else "(engineering never ran)"
    )
    return fixed + "\n\n" + attempts_text
