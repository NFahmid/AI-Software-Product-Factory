"""Full automation answers every question a workflow stops for, and writes down each answer.

``AutomationDecider`` implements ``gtaf_factory.cli.deciders.GateDecider``. The workflow loop is the
one a person uses; only the answers differ:

=====================================  =======================================================
question                               automatic answer
=====================================  =======================================================
product approval of the stories        approve
design approval (set or forced)        approve
risky change set                       approve (the risky items are kept as evidence)
escalation (correction loop used up)   grant the limit's extra runs once, then mark failed
cost cap reached                       raise the cap up to the per-task limit, then stop
push and Draft MR                      yes (no in a dry run)
failed stage / CI that could not run   resume it (within the policy's resume budget)
engineering resume needing a person    override (or mark a dead run interrupted)
resume budget used up                  stop (no extra resumes)
temporary failure pause                leave it paused; the service retries it later
stack / CI check list / sandbox image  the environment auto-setup, as before
=====================================  =======================================================

Every answer is recorded as an ``AUTOMATIC_DECISION`` audit event on the workflow: the gate, the
decision, on whose behalf (the person who turned automation on), the session, the ClickUp task and
the evidence. A decision the services refuse is never retried in a loop: the decider answers "not
now" and the service ends the task as failed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from gtaf_factory.automation.authority import (
    AUTOMATION_ACTOR_TYPE,
    AutomationAuthority,
    AutomationNotAllowedError,
    verify,
)
from gtaf_factory.automation.limits import AutomationLimits
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.audit import AuditService

if TYPE_CHECKING:
    from gtaf_factory.cli.context import CliContext
    from gtaf_factory.orchestrator.ci.rerun import CiRerunPlan
    from gtaf_factory.orchestrator.engineer.resume import ResumeBudget, ResumeOverride
    from gtaf_factory.orchestrator.repo_profile.service import StackOnboardingRequired
    from gtaf_factory.orchestrator.stage_resume import StageResumePlan

logger = get_logger("gtaf.automation.decider")

APPROVED, DECLINED, STOPPED = "approved", "declined", "stopped"


@dataclass(frozen=True)
class Decision:
    workflow_id: uuid.UUID
    gate: str
    decision: str
    summary: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class AutomationDecider:
    authority: AutomationAuthority
    limits: AutomationLimits
    #: The ClickUp task the workflow came from (kept with every decision).
    task_ref: dict[str, Any] = field(default_factory=dict)
    dry_run: bool = False
    #: Every decision taken by this decider, in order (for the MR and ClickUp reports).
    decisions: list[Decision] = field(default_factory=list)
    #: Why the last "not now" answer was given (the service puts it in the failure report).
    stop_reason: str | None = None
    #: A stage paused on a temporary failure (the service schedules the retry).
    paused: bool = False
    #: A dry run reached the push: everything before it ran; the run ends here as planned.
    dry_run_finished: bool = False

    interactive = False

    # ----- recording --------------------------------------------------------------------------

    def _record(
        self,
        ctx: CliContext,
        workflow_id: uuid.UUID,
        gate: str,
        decision: str,
        summary: str,
        evidence: dict[str, Any] | None = None,
    ) -> Decision:
        found = Decision(workflow_id, gate, decision, summary, dict(evidence or {}))
        self.decisions.append(found)
        try:
            with ctx.session() as db:
                AuditService(db).record(
                    workflow_id=workflow_id,
                    event_type=AuditEventType.AUTOMATIC_DECISION,
                    actor_type=AuditActorType.SYSTEM,
                    actor_id=self.authority.actor_id,
                    metadata={
                        "event": "automatic_decision",
                        "gate": gate,
                        "decision": decision,
                        "summary": summary,
                        "on_behalf_of": self.authority.on_behalf_of,
                        "automation_session_id": str(self.authority.session_id),
                        "runner_id": self.authority.runner_id,
                        "clickup_task": self.task_ref,
                        "evidence": found.evidence,
                    },
                )
                db.commit()
        except Exception:  # noqa: BLE001 - the decision stands; the log says it was not stored
            logger.exception("automatic decision on %s could not be audited", workflow_id)
        ctx.console.print(f"[automation] {gate}: {decision} - {summary}", markup=False)
        return found

    def _allowed(self, ctx: CliContext, workflow_id: uuid.UUID) -> bool:
        """The authority still holds (automation on, this session, this workflow)."""
        try:
            with ctx.session() as db:
                verify(db, self.authority, workflow_id)
        except AutomationNotAllowedError as exc:
            self.stop_reason = f"full automation may not decide: {exc}"
            ctx.console.print(f"[automation] {self.stop_reason}", markup=False)
            return False
        return True

    def _stop(
        self, ctx: CliContext, workflow_id: uuid.UUID, gate: str, why: str, **ev: Any
    ) -> None:
        self.stop_reason = why
        self._record(ctx, workflow_id, gate, STOPPED, why, ev)

    # ----- product and design -----------------------------------------------------------------

    def product(self, ctx: CliContext, workflow_id: uuid.UUID) -> Any:
        from gtaf_factory.cli.gates import GateOutcome
        from gtaf_factory.orchestrator.workflows.decisions import enforce_product_decision
        from gtaf_factory.orchestrator.workflows.service import WorkflowService

        if not self._allowed(ctx, workflow_id):
            return GateOutcome.LATER
        evidence = _product_evidence(ctx, workflow_id)
        comment = (
            f"Approved automatically by full automation on behalf of "
            f"{self.authority.on_behalf_of} (ClickUp task {self.task_ref.get('id', '?')})."
        )
        try:
            enforce_product_decision(ctx.policy_factory(), "approve", comment, str(workflow_id))
            with ctx.session() as db:
                service = WorkflowService(db)
                service.approve_product(
                    workflow_id, approved_by=self.authority.actor_id, comment=comment
                )
                service.commit()
        except Exception as exc:  # noqa: BLE001 - recorded, then the task stops
            self._stop(ctx, workflow_id, "product_approval", f"could not approve: {exc}")
            return GateOutcome.LATER
        self._record(
            ctx, workflow_id, "product_approval", APPROVED, "user stories approved", evidence
        )
        return GateOutcome.APPROVED

    def design_gate_on(self, ctx: CliContext, workflow_id: uuid.UUID, reasons: list[str]) -> bool:
        # Always hold the design, so its approval is an explicit, audited decision.
        self._forced_design_reasons = list(reasons)
        return True

    def design(self, ctx: CliContext, workflow_id: uuid.UUID) -> Any:
        from gtaf_factory.cli.gates import GateOutcome
        from gtaf_factory.orchestrator.workflows.decisions import enforce_design_decision
        from gtaf_factory.orchestrator.workflows.service import WorkflowService

        if not self._allowed(ctx, workflow_id):
            return GateOutcome.LATER
        reasons = list(getattr(self, "_forced_design_reasons", []) or [])
        comment = (
            f"Approved automatically by full automation on behalf of {self.authority.on_behalf_of}."
        )
        try:
            enforce_design_decision(ctx.policy_factory(), "approve", comment, str(workflow_id))
            with ctx.session() as db:
                service = WorkflowService(db)
                service.approve_design(
                    workflow_id, approved_by=self.authority.actor_id, comment=comment
                )
                service.commit()
        except Exception as exc:  # noqa: BLE001
            self._stop(ctx, workflow_id, "design_approval", f"could not approve: {exc}")
            return GateOutcome.LATER
        summary = "design approved"
        if reasons:
            summary += " (it would have waited for a person: " + "; ".join(reasons) + ")"
        self._record(
            ctx, workflow_id, "design_approval", APPROVED, summary, {"forced_reasons": reasons}
        )
        return GateOutcome.APPROVED

    # ----- delivery ---------------------------------------------------------------------------

    def change_set(self, ctx: CliContext, workflow_id: uuid.UUID) -> Any:
        from gtaf_factory.cli.gates import GateOutcome
        from gtaf_factory.orchestrator.workflows.change_set import (
            ChangeSetDecision,
            ChangeSetService,
            pending_change_set,
        )

        if not self._allowed(ctx, workflow_id):
            return GateOutcome.LATER
        try:
            with ctx.session() as db:
                pending = pending_change_set(db, workflow_id)
                items = list(pending.items) if pending is not None else []
                evidence = {
                    "risky_items": items,
                    "commit": pending.commit_sha if pending else None,
                    "branch": pending.branch if pending else None,
                }
                ChangeSetService(db, policy=ctx.policy_factory()).decide(
                    workflow_id,
                    decision=ChangeSetDecision.APPROVE,
                    decided_by=self.authority.actor_id,
                    comment="Approved automatically by full automation; flagged for the reviewer.",
                    actor_type=AUTOMATION_ACTOR_TYPE,
                    automation=self.authority,
                )
                db.commit()
        except Exception as exc:  # noqa: BLE001
            self._stop(ctx, workflow_id, "risky_change_set", f"could not approve: {exc}")
            return GateOutcome.LATER
        names = ", ".join(_item_label(i) for i in items[:8]) or "no items listed"
        self._record(
            ctx,
            workflow_id,
            "risky_change_set",
            APPROVED,
            f"risky change set approved: {names}",
            evidence,
        )
        return GateOutcome.APPROVED

    def escalation(self, ctx: CliContext, workflow_id: uuid.UUID) -> Any:
        from gtaf_factory.cli.gates import EscalationOutcome
        from gtaf_factory.orchestrator.workflows.intervention import InterventionDecision
        from gtaf_factory.orchestrator.workflows.service import WorkflowService

        if not self._allowed(ctx, workflow_id):
            return EscalationOutcome.LATER
        engine = ctx.policy_factory()
        ceiling = engine.review_loop().max_granted_iterations
        extra = min(int(self.limits.max_extra_iterations), int(ceiling))
        already = self._count(ctx, workflow_id, "escalation", APPROVED)
        grant = extra > 0 and already == 0
        decision = (
            InterventionDecision.GRANT_ADDITIONAL_ITERATIONS
            if grant
            else InterventionDecision.MARK_FAILED
        )
        report = _escalation_evidence(ctx, workflow_id)
        try:
            with ctx.session() as db:
                service = WorkflowService(db)
                service.resolve_intervention(
                    workflow_id,
                    decision=decision,
                    resolved_by=self.authority.actor_id,
                    comment=(
                        f"Full automation granted {extra} extra engineering run(s)."
                        if grant
                        else "Full automation's extra runs are used up: marked failed."
                    ),
                    additional_iterations=extra if grant else None,
                    actor_type=AUTOMATION_ACTOR_TYPE,
                    policy=engine,
                    automation=self.authority,
                )
                service.commit()
        except Exception as exc:  # noqa: BLE001
            self._stop(ctx, workflow_id, "escalation", f"could not resolve: {exc}")
            return EscalationOutcome.LATER
        if grant:
            self._record(
                ctx,
                workflow_id,
                "escalation",
                APPROVED,
                f"granted {extra} extra engineering run(s)",
                report,
            )
            return EscalationOutcome.GRANTED
        self.stop_reason = "the correction loop and the extra runs were used up"
        self._record(
            ctx, workflow_id, "escalation", DECLINED, "marked failed: " + self.stop_reason, report
        )
        return EscalationOutcome.MARKED_FAILED

    def cost_cap(self, ctx: CliContext, workflow_id: uuid.UUID) -> bool:
        from gtaf_factory.orchestrator.costs import cap as cost_cap

        with ctx.session() as db:
            current = cost_cap.status(db, workflow_id)
        if not current.reached:
            return True
        if not self._allowed(ctx, workflow_id):
            return False
        ceiling = float(self.limits.max_cost_per_task_usd)
        cap_now = float(current.cap_usd or 0.0)
        room = min(ceiling - cap_now, float(cost_cap.MAX_GRANT_USD))
        evidence = {"spent_usd": round(current.spent_usd, 4), "cap_usd": cap_now, "limit": ceiling}
        if room < 0.01:
            self._stop(
                ctx,
                workflow_id,
                "cost_cap",
                f"the task reached its limit of ${ceiling:.2f}",
                **evidence,
            )
            return False
        try:
            with ctx.session() as db:
                cost_cap.grant(
                    db,
                    workflow_id,
                    amount_usd=round(room, 2),
                    granted_by=self.authority.actor_id,
                    comment=f"full automation raised the cap to its limit of ${ceiling:.2f}",
                )
                db.commit()
        except Exception as exc:  # noqa: BLE001
            self._stop(ctx, workflow_id, "cost_cap", f"could not raise the cap: {exc}")
            return False
        self._record(
            ctx,
            workflow_id,
            "cost_cap",
            APPROVED,
            f"added ${room:.2f} (cap now ${cap_now + room:.2f})",
            evidence,
        )
        return True

    def stack(
        self, ctx: CliContext, workflow_id: uuid.UUID, required: StackOnboardingRequired
    ) -> Any:
        from gtaf_factory.cli.stack_gate import StackOutcome, stack_gate

        outcome = stack_gate(ctx, workflow_id, required)  # the environment auto-setup decides
        ok = outcome is StackOutcome.READY
        if not ok:
            self.stop_reason = (
                f"the sandbox cannot build {', '.join(required.languages)} yet; onboard this "
                "repository once by hand (factory menu)"
            )
        self._record(
            ctx,
            workflow_id,
            "stack_onboarding",
            APPROVED if ok else STOPPED,
            f"tech stack set up ({outcome.value})" if ok else self.stop_reason or "",
            {"languages": list(required.languages)},
        )
        return outcome

    def ci_checks(self, ctx: CliContext, workflow_id: uuid.UUID) -> bool:
        from gtaf_factory.cli.gates import ci_checks_gate

        ok = bool(ci_checks_gate(ctx, workflow_id))
        if not ok:
            self._stop(
                ctx,
                workflow_id,
                "ci_check_list",
                "the repository has no usable CI check list; add one by hand "
                "(validation_configs/) and move the task back to ready",
            )
        return ok

    def image(
        self, ctx: CliContext, image: str | None, cli: Any, run_ids: tuple[int, int] | None
    ) -> bool:
        from gtaf_factory.cli.image_gate import image_gate

        ok = bool(image_gate(ctx, image, cli, run_ids))
        if not ok:
            self.stop_reason = f"the sandbox image {image} could not be built"
        return ok

    def confirm_push(self, ctx: CliContext, workflow_id: uuid.UUID, question: str) -> bool:
        if not self._allowed(ctx, workflow_id):
            return False
        if self.dry_run:
            self._stop(
                ctx,
                workflow_id,
                "push",
                "dry run (AUTOMATION_DRY_RUN): nothing was pushed and no MR opened",
            )
            self.dry_run_finished = True
            return False
        if not _repo_enabled(ctx, workflow_id):
            self._stop(ctx, workflow_id, "push", "the repository is not enabled for automation")
            return False
        self._record(
            ctx, workflow_id, "push", APPROVED, "push a new branch and open a Draft MR", {}
        )
        return True

    def stage_resume(
        self,
        ctx: CliContext,
        workflow_id: uuid.UUID,
        plan: StageResumePlan,
        *,
        offer_engineering: bool = False,
    ) -> str:
        from gtaf_factory.cli.stage_resume_gate import LATER, RESUME

        if not self._allowed(ctx, workflow_id):
            return LATER
        self._record(
            ctx,
            workflow_id,
            "stage_resume",
            APPROVED,
            f"run the failed {plan.stage} stage again",
            {"stage": plan.stage, "category": plan.category, "last_error": plan.last_error},
        )
        return RESUME

    def ci_rerun(self, ctx: CliContext, workflow_id: uuid.UUID, plan: CiRerunPlan) -> str:
        from gtaf_factory.cli.deciders import CI_LATER, CI_ONLY

        if not self._allowed(ctx, workflow_id):
            return CI_LATER
        self._record(
            ctx,
            workflow_id,
            "ci_rerun",
            APPROVED,
            f"run CI again for commit {plan.commit_sha[:7]}",
            {"commit": plan.commit_sha, "last_error": plan.last_error},
        )
        return CI_ONLY

    def resume_override(
        self, ctx: CliContext, workflow_id: uuid.UUID, refusal: str
    ) -> ResumeOverride | None:
        from gtaf_factory.orchestrator.engineer.resume import ResumeOverride

        if not self._allowed(ctx, workflow_id):
            return None
        reason = f"full automation resumes the failed run (refusal: {refusal})"[:500]
        self._record(
            ctx,
            workflow_id,
            "engineering_resume",
            APPROVED,
            "resume a run that asked for a person",
            {"refusal": refusal},
        )
        return ResumeOverride(by=self.authority.actor_id, reason=reason)

    def dead_run(
        self, ctx: CliContext, workflow_id: uuid.UUID, refusal: str
    ) -> ResumeOverride | None:
        from gtaf_factory.orchestrator.engineer.resume import ResumeOverride

        if not self._allowed(ctx, workflow_id):
            return None
        # The service holds this workflow's drive lease, so no other process runs it now.
        self._record(
            ctx,
            workflow_id,
            "dead_run",
            APPROVED,
            "mark the interrupted run as dead and resume",
            {"refusal": refusal},
        )
        return ResumeOverride(
            by=self.authority.actor_id,
            reason="the automation service holds the workflow's lease; no other run is active",
        )

    def resume_limit(
        self, ctx: CliContext, workflow_id: uuid.UUID, budget: ResumeBudget
    ) -> tuple[int, str] | None:
        self._stop(
            ctx,
            workflow_id,
            "resume_limit",
            f"the workflow used all {budget.limit} resumes the policy allows",
            resumed=budget.resumed,
            limit=budget.limit,
        )
        return None

    def retry_after_pause(self, ctx: CliContext, workflow_id: uuid.UUID, label: str) -> bool:
        self.paused = True
        self.stop_reason = f"paused in {label} on a temporary problem"
        self._record(
            ctx,
            workflow_id,
            "temporary_failure",
            "retry_later",
            f"{label} paused on a temporary problem; retried later",
            {"stage": label},
        )
        return False

    # ----- helpers ----------------------------------------------------------------------------

    def _count(self, ctx: CliContext, workflow_id: uuid.UUID, gate: str, decision: str) -> int:
        with ctx.session() as db:
            rows = (
                db.query(AuditEvent)
                .filter(
                    AuditEvent.workflow_id == workflow_id,
                    AuditEvent.event_type == AuditEventType.AUTOMATIC_DECISION,
                    AuditEvent.event_metadata["gate"].astext == gate,
                    AuditEvent.event_metadata["decision"].astext == decision,
                )
                .count()
            )
        return int(rows)


def _item_label(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("path") or item.get("file") or item.get("kind") or item)[:120]
    return str(item)[:120]


def _product_evidence(ctx: CliContext, workflow_id: uuid.UUID) -> dict[str, Any]:
    try:
        from gtaf_factory.cli.product import load_product

        with ctx.session() as db:
            story = load_product(db, workflow_id).story
        criteria = story.get("acceptance_criteria") or []
        return {
            "story_id": story.get("story_id"),
            "title": story.get("title"),
            "acceptance_criteria": len(criteria) if isinstance(criteria, list) else None,
        }
    except Exception:  # noqa: BLE001 - evidence is best effort
        return {}


def _escalation_evidence(ctx: CliContext, workflow_id: uuid.UUID) -> dict[str, Any]:
    try:
        from gtaf_factory.database.models.workflow import Workflow

        with ctx.session() as db:
            wf = db.get(Workflow, workflow_id)
            return {
                "iteration_count": wf.iteration_count if wf else None,
                "granted_iterations": wf.granted_iterations if wf else None,
            }
    except Exception:  # noqa: BLE001
        return {}


def _repo_enabled(ctx: CliContext, workflow_id: uuid.UUID) -> bool:
    from gtaf_factory.database.models.repo_connection import RepoConnection
    from gtaf_factory.database.models.workflow import Workflow

    with ctx.session() as db:
        wf = db.get(Workflow, workflow_id)
        if wf is None or wf.repo_connection_id is None:
            return False
        conn = db.get(RepoConnection, wf.repo_connection_id)
        return bool(conn is not None and conn.automation_enabled and conn.archived_at is None)


def automatic_decisions(db: Any, workflow_id: uuid.UUID | None = None, limit: int = 200) -> list:
    """The ``AUTOMATIC_DECISION`` audit events, newest first (one workflow, or all)."""
    query = db.query(AuditEvent).filter(AuditEvent.event_type == AuditEventType.AUTOMATIC_DECISION)
    if workflow_id is not None:
        query = query.filter(AuditEvent.workflow_id == workflow_id)
    return list(query.order_by(AuditEvent.sequence.desc()).limit(limit))


__all__ = [
    "APPROVED",
    "DECLINED",
    "STOPPED",
    "AutomationDecider",
    "Decision",
    "automatic_decisions",
]
