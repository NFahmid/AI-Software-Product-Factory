"""Upstream blame localization, hybrid queue management, and proposal generation."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from gtaf_factory.agents.meta_diagnostician import AGENT_TYPE, MetaDiagnosticianAgent
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.database.models.self_improve_finding import SelfImproveFinding
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.json_repair import parse_model_json
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.self_improve.config import (
    SelfImproveSettings,
    load_self_improve_settings,
)
from gtaf_factory.orchestrator.self_improve.evaluate import (
    build_sonnet_provider,
)
from gtaf_factory.orchestrator.self_improve.generalization_guard import (
    check_generalizability,
    extract_repo_tokens,
)
from gtaf_factory.orchestrator.self_improve.path_guard import (
    ProtectedFactoryPathError,
    assert_allowed_factory_paths,
)
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext

#: How many waiting findings (newest first) one proposal is written from, besides the new evaluation.
MAX_BATCH_FINDINGS = 8


class DiagnosisServiceError(RuntimeError):
    """Meta-diagnosis could not produce a valid, generalizable factory proposal."""


@dataclass(frozen=True)
class HybridTriggerDecision:
    should_propose_now: bool
    reason: str
    queued_count: int
    category_repeat_count: int
    has_open_factory_mr: bool = False


@dataclass(frozen=True)
class DiagnosisOutcome:
    proposal_artefact_id: uuid.UUID
    proposal_content: dict[str, Any]
    finding_id: uuid.UUID
    trigger: HybridTriggerDecision
    cost_usd: Decimal | None


def build_factory_inventory(factory_root: Path) -> str:
    """List current prompt versions and validation modules so the diagnostician names real files."""
    lines = ["## Prompt Packages (`gtaf_factory/prompts/`)"]
    prompts_dir = factory_root / "gtaf_factory" / "prompts"
    if prompts_dir.is_dir():
        for sub in sorted(prompts_dir.iterdir()):
            if not sub.is_dir() or sub.name.startswith("_") or sub.name == "common":
                continue
            versions = sorted(p.name for p in sub.glob("v*.py"))
            init_file = sub / "__init__.py"
            current = "unknown"
            if init_file.is_file():
                text = init_file.read_text(encoding="utf-8", errors="ignore")
                m = re.search(r"CURRENT_PROMPT_VERSION\s*=\s*(\S+)", text)
                if m:
                    current = m.group(1)
            lines.append(f"- gtaf_factory/prompts/{sub.name}/: files={versions}, current={current}")

    lines.append("\n## Validation Modules (`gtaf_factory/orchestrator/validation/`)")
    val_dir = factory_root / "gtaf_factory" / "orchestrator" / "validation"
    if val_dir.is_dir():
        for mod in sorted(val_dir.glob("*.py")):
            if not mod.name.startswith("_"):
                lines.append(f"- gtaf_factory/orchestrator/validation/{mod.name}")

    lines.append("\n## Agent Packages (`gtaf_factory/agents/`)")
    agents_dir = factory_root / "gtaf_factory" / "agents"
    if agents_dir.is_dir():
        for sub in sorted(agents_dir.iterdir()):
            if sub.is_dir() and not sub.name.startswith("_"):
                py_files = sorted(p.relative_to(factory_root).as_posix() for p in sub.rglob("*.py"))
                lines.append(f"- {sub.name}: {py_files[:6]}")
    return "\n".join(lines)


def _redact_repo_terms(text: str, repo_tokens: set[str]) -> str:
    masked = text
    for tok in sorted(repo_tokens, key=len, reverse=True):
        masked = re.sub(rf"\b{re.escape(tok)}\b", "<target-domain>", masked, flags=re.IGNORECASE)
    return masked


def summarize_workflow_trace(
    db: Session,
    workflow_id: uuid.UUID,
    *,
    repository_name: str,
    local_repo_path: str = "",
    fallback_statement: str = "",
) -> tuple[str, Artefact]:
    """Build a compact, domain-scrubbed trace from ``RESEARCH`` through ``EVALUATION_REPORT``."""
    artefacts = ArtefactService(db)
    rows = artefacts.get_for_workflow(workflow_id)
    eval_rows = [a for a in rows if a.type is ArtefactType.EVALUATION_REPORT]
    if not eval_rows:
        raise DiagnosisServiceError(f"Workflow {workflow_id} has no EVALUATION_REPORT to diagnose.")
    eval_art = max(eval_rows, key=lambda a: (a.created_at, a.version))

    wf = db.get(Workflow, workflow_id)
    tokens = extract_repo_tokens(repository_name, local_repo_path)

    from gtaf_factory.orchestrator.self_improve.dossier import build_dossier, render_dossier

    dossier = build_dossier(db, workflow_id, fallback_statement=fallback_statement)
    eval_c = eval_art.content
    judge_view = {
        "score": eval_c.get("score"),
        "live_status": eval_c.get("live_status"),
        "summary": eval_c.get("summary"),
        "requirements": eval_c.get("requirements"),
        "findings": eval_c.get("findings"),
        "stage_scores": eval_c.get("stage_scores"),
    }
    sections = [
        f"Workflow ID: {workflow_id}",
        f"Final Pipeline State: {wf.current_state.value if wf else 'UNKNOWN'} "
        f"(correction iterations={wf.iteration_count if wf else 0})",
        f"\n[1. Raw User Request]\n{_redact_repo_terms(dossier.raw_statement, tokens)}",
        "\n[2. The workflow, stage by stage (PM, design, attempts, CI, review, timeline)]\n"
        + _redact_repo_terms(render_dossier(dossier, budget_chars=24_000), tokens),
        "\n[3. Post-Workflow Judge Report (FAILED BAR)]\n"
        "The judge already named the stage it blames for each shortfall (stage_blame / stage) "
        "after seeing the whole workflow and the live run; start from that blame and only "
        "override it with a concrete reason.\n"
        + _redact_repo_terms(json.dumps(judge_view, indent=2)[:9000], tokens),
    ]
    return "\n".join(sections), eval_art


def compute_hybrid_trigger(
    db: Session,
    *,
    root_cause_category: str,
    severity: str,
    si_settings: SelfImproveSettings,
    has_open_factory_mr: bool = False,
) -> HybridTriggerDecision:
    queued = list(
        db.scalars(select(SelfImproveFinding).where(SelfImproveFinding.status == "QUEUED")).all()
    )
    queued_count = len(queued)
    repeat_count = sum(1 for row in queued if row.root_cause_category == root_cause_category)

    if has_open_factory_mr:
        return HybridTriggerDecision(
            should_propose_now=False,
            reason="An open factory self-improvement Draft MR already exists; queued until resolved.",
            queued_count=queued_count,
            category_repeat_count=repeat_count,
            has_open_factory_mr=True,
        )
    from gtaf_factory.orchestrator.self_improve.calibration import agreement

    calibration = agreement(db)
    if not calibration.trusted:
        return HybridTriggerDecision(
            should_propose_now=False,
            reason=f"Queued: {calibration.describe()}. Use /improve to propose on request.",
            queued_count=queued_count,
            category_repeat_count=repeat_count,
        )
    if si_settings.self_improve_mode == "manual":
        return HybridTriggerDecision(
            should_propose_now=False,
            reason="SELF_IMPROVE_MODE=manual; finding queued for on-demand `/improve`.",
            queued_count=queued_count,
            category_repeat_count=repeat_count,
        )
    if si_settings.self_improve_mode == "every_run":
        return HybridTriggerDecision(
            should_propose_now=True,
            reason="SELF_IMPROVE_MODE=every_run.",
            queued_count=queued_count,
            category_repeat_count=repeat_count,
        )
    if severity == "critical":
        return HybridTriggerDecision(
            should_propose_now=True,
            reason="Critical defect fast-track triggered immediately.",
            queued_count=queued_count,
            category_repeat_count=repeat_count,
        )
    if repeat_count >= si_settings.self_improve_repeat_threshold:
        return HybridTriggerDecision(
            should_propose_now=True,
            reason=(
                f"Root-cause pattern '{root_cause_category}' recurred {repeat_count} times "
                f"(threshold={si_settings.self_improve_repeat_threshold})."
            ),
            queued_count=queued_count,
            category_repeat_count=repeat_count,
        )
    if queued_count >= si_settings.self_improve_batch_size:
        return HybridTriggerDecision(
            should_propose_now=True,
            reason=(
                f"Queued findings reached batch size {queued_count} "
                f"(threshold={si_settings.self_improve_batch_size})."
            ),
            queued_count=queued_count,
            category_repeat_count=repeat_count,
        )
    return HybridTriggerDecision(
        should_propose_now=False,
        reason=(
            f"Queued ({queued_count}/{si_settings.self_improve_batch_size} in batch, "
            f"{repeat_count}/{si_settings.self_improve_repeat_threshold} for pattern '{root_cause_category}')."
        ),
        queued_count=queued_count,
        category_repeat_count=repeat_count,
    )


def _proposal_content(
    parsed: dict[str, Any],
    *,
    repository_name: str,
    local_repo_path: str,
    source_wf_ids: list[str],
    source_eval_ids: list[str],
    batch: list[SelfImproveFinding],
    user_guidance: str,
) -> dict[str, Any]:
    """The proposal the model returned, checked (paths, a test file, no target-repo terms)."""
    target_files = parsed.get("target_files") or []
    if not isinstance(target_files, list) or not target_files:
        raise ValueError("target_files must be a non-empty list.")
    raw_paths = [str(item.get("path") or "") for item in target_files]
    norm_paths = assert_allowed_factory_paths(raw_paths)
    if not any(p.startswith("tests/") for p in norm_paths):
        raise ProtectedFactoryPathError(
            "target_files MUST include at least one unit test file under tests/."
        )
    for item, norm in zip(target_files, norm_paths, strict=True):
        item["path"] = norm

    leaked = check_generalizability(
        [
            str(parsed.get("root_cause_category") or ""),
            str(parsed.get("headline") or ""),
            str(parsed.get("root_cause_analysis") or ""),
            str(parsed.get("proposed_fix_spec") or ""),
            str(parsed.get("test_plan") or ""),
        ],
        repository_name=repository_name,
        local_repo_path=local_repo_path,
    )
    if leaked:
        raise ValueError(
            f"Proposal contains target-repo-specific terms {leaked}; rewrite in "
            "100% stack-general terms."
        )

    return {
        "schema_version": "improvement-proposal/1",
        "root_cause_category": str(parsed["root_cause_category"]).strip()[:120],
        "blamed_stage": str(parsed["blamed_stage"]).strip(),
        "fix_tier": str(parsed["fix_tier"]).strip(),
        "severity": str(parsed["severity"]).strip().lower(),
        "headline": str(parsed["headline"]).strip()[:240],
        "root_cause_analysis": str(parsed["root_cause_analysis"]).strip()[:3000],
        "proposed_fix_spec": str(parsed["proposed_fix_spec"]).strip()[:4000],
        "test_plan": str(parsed["test_plan"]).strip()[:2000],
        "target_files": target_files[:15],
        "source_workflow_ids": source_wf_ids[:25],
        "source_evaluation_ids": source_eval_ids[:25],
        "source_finding_ids": [str(q.finding_id) for q in batch],
        "user_guidance": user_guidance.strip()[:2000],
    }


def diagnose_failed_evaluation(
    db: Session,
    *,
    workflow_id: uuid.UUID,
    repository_name: str,
    local_repo_path: str = "",
    fallback_statement: str = "",
    factory_root: Path | None = None,
    user_guidance: str = "",
    has_open_factory_mr: bool = False,
    diagnostician_agent: MetaDiagnosticianAgent | None = None,
    si_settings: SelfImproveSettings | None = None,
    app_config: Settings = default_settings,
) -> DiagnosisOutcome:
    """Localize upstream factory blame, validate generalizability & paths, and record proposal."""
    cfg = si_settings or load_self_improve_settings()
    root = (factory_root or Path.cwd()).resolve()
    llm = build_sonnet_provider(cfg.self_improve_diagnostician_model, app_config)
    agent = diagnostician_agent or MetaDiagnosticianAgent(
        llm, temperature=cfg.self_improve_temperature
    )

    # Include already-queued findings in the trace so batch proposals consolidate patterns. The
    # proposal records which ones it saw: only those can be settled when it is applied.
    batch = list(
        db.scalars(
            select(SelfImproveFinding)
            .where(SelfImproveFinding.status == "QUEUED")
            .order_by(SelfImproveFinding.created_at.desc(), SelfImproveFinding.finding_id)
            .limit(MAX_BATCH_FINDINGS)
        ).all()
    )
    primary_trace, eval_art = summarize_workflow_trace(
        db,
        workflow_id,
        repository_name=repository_name,
        local_repo_path=local_repo_path,
        fallback_statement=fallback_statement,
    )
    trace_blocks = [primary_trace]
    source_wf_ids = [str(workflow_id)]
    source_eval_ids = [str(eval_art.artefact_id)]

    for q in batch:
        if str(q.workflow_id) not in source_wf_ids:
            source_wf_ids.append(str(q.workflow_id))
        if str(q.evaluation_artefact_id) not in source_eval_ids:
            source_eval_ids.append(str(q.evaluation_artefact_id))
        trace_blocks.append(
            f"--- Earlier Queued Finding ({q.root_cause_category} at {q.blamed_stage}) ---\n"
            f"Headline: {q.headline}\nDetails: {json.dumps(q.details)[:1500]}"
        )

    inventory = build_factory_inventory(root)
    executions = AgentExecutionService(db)
    execution = executions.start(
        workflow_id=workflow_id,
        agent_type=AGENT_TYPE,
        model=cfg.self_improve_diagnostician_model,
        provider="openrouter",
        input_artefact_ids=[eval_art.artefact_id],
        run_metadata={"purpose": "upstream_blame_localization"},
    )

    correction: str | None = None
    prev_raw: str | None = None
    valid_payload: dict[str, Any] | None = None
    last_out = None
    artefacts = ArtefactService(db)

    try:
        for _attempt in range(3):
            out = agent.diagnose(
                workflow_traces="\n\n".join(trace_blocks),
                factory_inventory=inventory,
                user_guidance=user_guidance,
                model=cfg.self_improve_diagnostician_model,
                correction_feedback=correction,
                previous_response=prev_raw,
            )
            last_out = out
            try:
                parsed, _repaired = parse_model_json(out.raw_content)
                if not isinstance(parsed, dict):
                    raise ValueError("Proposal must be a JSON object.")
                candidate_content = _proposal_content(
                    parsed,
                    repository_name=repository_name,
                    local_repo_path=local_repo_path,
                    source_wf_ids=source_wf_ids,
                    source_eval_ids=source_eval_ids,
                    batch=batch,
                    user_guidance=user_guidance,
                )
                val = ArtefactValidator().validate(
                    ArtefactType.IMPROVEMENT_PROPOSAL,
                    candidate_content,
                    ValidationContext(artefact_repository=artefacts),
                )
                if not val.valid:
                    errs = "; ".join(f"{e.path}: {e.message}" for e in val.errors[:5])
                    raise ValueError(f"Schema validation error: {errs}")
                valid_payload = candidate_content
                break
            except Exception as exc:  # noqa: BLE001
                prev_raw = out.raw_content
                correction = str(exc)

        if valid_payload is None or last_out is None:
            raise DiagnosisServiceError(
                f"Meta-Diagnostician failed after 3 attempts; last error: {correction}"
            )

        usage = last_out.response.usage
        raw_cost = last_out.response.estimated_cost_usd
        cost_usd = Decimal(str(raw_cost)) if raw_cost is not None else None
        proposal_art = artefacts.create(
            workflow_id=workflow_id,
            type=ArtefactType.IMPROVEMENT_PROPOSAL,
            content=valid_payload,
            produced_by=AGENT_TYPE,
            status=ArtefactStatus.PENDING_APPROVAL,
            parent_ids=[eval_art.artefact_id],
            model_provider=f"{last_out.provider}/{last_out.model}",
            prompt_version=last_out.prompt_version,
            execution_id=execution.execution_id,
            actor_type=AuditActorType.AGENT,
        )
        proposal_id = proposal_art.artefact_id
        executions.complete(
            execution,
            output_artefact_ids=[proposal_id],
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            estimated_cost=cost_usd,
        )

        finding = SelfImproveFinding(
            workflow_id=workflow_id,
            evaluation_artefact_id=eval_art.artefact_id,
            repository=repository_name,
            root_cause_category=valid_payload["root_cause_category"],
            blamed_stage=valid_payload["blamed_stage"],
            fix_tier=valid_payload["fix_tier"],
            severity=valid_payload["severity"],
            headline=valid_payload["headline"],
            details={
                "root_cause_analysis": valid_payload["root_cause_analysis"],
                "proposed_fix_spec": valid_payload["proposed_fix_spec"],
            },
            status="QUEUED",
            proposal_artefact_id=proposal_id,
        )
        db.add(finding)
        db.flush()
        finding_id = finding.finding_id

        trigger = compute_hybrid_trigger(
            db,
            root_cause_category=valid_payload["root_cause_category"],
            severity=valid_payload["severity"],
            si_settings=cfg,
            has_open_factory_mr=has_open_factory_mr,
        )
        db.commit()
        return DiagnosisOutcome(
            proposal_artefact_id=proposal_id,
            proposal_content=valid_payload,
            finding_id=finding_id,
            trigger=trigger,
            cost_usd=cost_usd,
        )
    except Exception as exc:
        executions.fail(execution, error_message=str(exc)[:500])
        db.commit()
        raise


def findings_settled_by(db: Session, proposal_artefact_id: uuid.UUID) -> list[SelfImproveFinding]:
    """The findings that applying this proposal settles.

    Its own finding, plus the waiting findings it was written from that blame the same factory
    stage. A fix changes one stage, so every other finding keeps waiting.
    """
    proposal = ArtefactService(db).get_latest_version(proposal_artefact_id).content
    seen = [uuid.UUID(str(raw)) for raw in proposal.get("source_finding_ids") or []]
    return list(
        db.scalars(
            select(SelfImproveFinding)
            .where(
                or_(
                    SelfImproveFinding.proposal_artefact_id == proposal_artefact_id,
                    and_(
                        SelfImproveFinding.finding_id.in_(seen),
                        SelfImproveFinding.status == "QUEUED",
                        SelfImproveFinding.blamed_stage == proposal.get("blamed_stage"),
                    ),
                )
            )
            .order_by(SelfImproveFinding.created_at.desc())
        ).all()
    )


def _decide(row: SelfImproveFinding, status: str, mr_url: str | None = None) -> None:
    row.status = status
    row.decided_at = datetime.now(UTC)
    if mr_url:
        row.mr_url = mr_url


def mark_findings_decided(
    db: Session,
    *,
    proposal_artefact_id: uuid.UUID,
    status: str,
    mr_url: str | None = None,
) -> None:
    """Record a decision on a proposal.

    ``APPLIED`` settles the findings of ``findings_settled_by``; any other decision (dismissing
    the proposal) touches only the proposal's own finding.
    """
    if status == "APPLIED":
        rows = findings_settled_by(db, proposal_artefact_id)
    else:
        rows = list(
            db.scalars(
                select(SelfImproveFinding).where(
                    SelfImproveFinding.proposal_artefact_id == proposal_artefact_id
                )
            ).all()
        )
    for row in rows:
        _decide(row, status, mr_url)
    db.commit()


def dismiss_finding(db: Session, finding_id: uuid.UUID) -> bool:
    """Take one waiting finding off the queue. False when it was not waiting any more."""
    row = db.get(SelfImproveFinding, finding_id)
    if row is None or row.status != "QUEUED":
        return False
    _decide(row, "DISMISSED")
    db.commit()
    return True
