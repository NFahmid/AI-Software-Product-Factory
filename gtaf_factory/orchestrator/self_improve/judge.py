"""Whole-workflow judging (``evaluation-report/2``).

``evaluate_workflow`` gives the judge the dossier (request, PM, design, every attempt, CI, review,
escalations, timeline, costs), the final diff, numbered file contents at the head commit and, when
the app was run, the live evidence with screenshots. The answer is grounded (paths, lines, stages,
requirement and evidence references must exist), the score is capped deterministically, and the
report is stored as an ``EVALUATION_REPORT`` artefact.

``CodeView`` is what the judge sees of the code: built from git (``code_view_from_git``) when a
repository with the commits is reachable, else from the patches stored with each engineering
attempt (``code_view_from_dossier``).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.agents.evaluator import AGENT_TYPE, EvaluatorAgent
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.database.models.artefact import ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.factory_common.json_repair import parse_model_json
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.self_improve.budget import CostBudget
from gtaf_factory.orchestrator.self_improve.config import (
    SelfImproveSettings,
    load_self_improve_settings,
)
from gtaf_factory.orchestrator.self_improve.dossier import (
    STAGES,
    WorkflowDossier,
    render_dossier,
)
from gtaf_factory.orchestrator.self_improve.evaluate import (
    _MAX_EXCERPT_CHARS,
    _MAX_FILE_LINES,
    EvaluationOutcome,
    EvaluationServiceError,
    _ground_and_sanitize_evaluation,
    build_sonnet_provider,
)
from gtaf_factory.orchestrator.self_improve.live.runtime import GitReader
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext
from gtaf_factory.schemas.evaluation_report import EVALUATION_REPORT_SCHEMA_V2

_STOP_WORDS = frozenset(
    {"when", "with", "that", "this", "from", "have", "show", "make", "page", "pages", "should"}
)
_RELATED_LIMIT = 4
_TEXT_SUFFIXES = (
    ".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte", ".css", ".scss", ".html", ".py", ".dart",
    ".kt", ".java", ".go", ".rb", ".php", ".json", ".yaml", ".yml",
)  # fmt: skip


@dataclass(frozen=True)
class CodeView:
    """The final code as the judge sees it, plus what grounding needs to check citations."""

    diff_text: str
    excerpts: str = ""
    line_counts: dict[str, int] = field(default_factory=dict)
    partial_files: frozenset[str] = frozenset()
    deleted_files: frozenset[str] = frozenset()
    #: Every path that exists at the head commit; None when unknown (no repository reachable).
    known_files: frozenset[str] | None = None
    base_sha: str | None = None
    head_sha: str | None = None

    def path_exists(self, path: str) -> bool:
        if self.known_files is not None:
            return path in self.known_files
        return path in self.line_counts or f"b/{path}" in self.diff_text or path in self.diff_text


@dataclass(frozen=True)
class LiveView:
    """What the live run produced, ready for the judge (see ``live/service.py``)."""

    status: str  # run_live | not_run_live | build_failed | start_failed | walk_failed
    text: str
    refs: frozenset[str] = frozenset()
    images: tuple[str, ...] = ()
    screenshots: tuple[str, ...] = ()
    evidence_dir: str | None = None
    local_repo_path: str | None = None
    restored_cleanly: bool = True


def _related_paths(tree: list[str], request_text: str, exclude: set[str]) -> list[str]:
    words = {
        w.lower() for w in re.findall(r"[a-zA-Z]{4,}", request_text) if w.lower() not in _STOP_WORDS
    }
    scored: list[tuple[int, str]] = []
    for path in tree:
        if path in exclude or not path.endswith(_TEXT_SUFFIXES):
            continue
        if any(part in {"node_modules", "dist", "build", ".next"} for part in path.split("/")):
            continue
        low = path.lower()
        score = sum(1 for w in words if w in low)
        if score:
            scored.append((score, path))
    scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    return [p for _, p in scored[:_RELATED_LIMIT]]


def _number(rel: str, text: str, role: str) -> tuple[str, int, bool]:
    lines = text.splitlines()
    total = len(lines)
    if total <= _MAX_FILE_LINES:
        header = f"=== {rel} [{role}] [COMPLETE: lines 1-{total}] ==="
        body = "\n".join(f"{i:>4}: {line}" for i, line in enumerate(lines, 1))
        return f"{header}\n{body}", total, False
    header = (
        f"=== {rel} [{role}] [PARTIAL: lines 1-{_MAX_FILE_LINES} of {total}; "
        f"lines {_MAX_FILE_LINES + 1}-{total} not shown] ==="
    )
    body = "\n".join(f"{i:>4}: {line}" for i, line in enumerate(lines[:_MAX_FILE_LINES], 1))
    return f"{header}\n{body}\n... (lines {_MAX_FILE_LINES + 1}-{total} not shown)", total, True


def code_view_from_git(
    reader: GitReader, base: str, head: str, request_text: str, *, max_chars: int = 0
) -> CodeView:
    """Diff and numbered head-commit contents of the changed files (+ a few related ones)."""
    budget = max_chars or _MAX_EXCERPT_CHARS
    pairs = reader.name_status(base, head)
    deleted = {p for s, p in pairs if s == "D"}
    primary = [p for s, p in pairs if s != "D"]
    tree = reader.tree(head)
    related = _related_paths(tree, request_text, set(primary))
    chunks: list[str] = []
    counts: dict[str, int] = {}
    partial: set[str] = set()
    used = 0
    for rel in [*primary, *related]:
        text = reader.show(head, rel)
        if text is None or "\x00" in text[:2000]:
            continue
        block, total, is_partial = _number(
            rel, text, "CHANGED" if rel in primary else "RELATED CONTEXT"
        )
        if used + len(block) > budget and chunks:
            break
        chunks.append(block)
        counts[rel] = total
        if is_partial:
            partial.add(rel)
        used += len(block)
    chunks.extend(f"=== {rel} [DELETED BY WORKFLOW] ===" for rel in sorted(deleted))
    return CodeView(
        diff_text=reader.diff(base, head),
        excerpts="\n\n".join(chunks),
        line_counts=counts,
        partial_files=frozenset(partial),
        deleted_files=frozenset(deleted),
        known_files=frozenset(tree) if tree else None,
        base_sha=base,
        head_sha=head,
    )


def code_view_from_dossier(dossier: WorkflowDossier) -> CodeView:
    """When no repository is reachable: the patches stored with each engineering attempt."""
    return CodeView(
        diff_text=dossier.combined_patch(),
        base_sha=dossier.base_sha,
        head_sha=dossier.head_sha,
    )


def _ground_v2(
    parsed: dict[str, Any],
    *,
    code: CodeView,
    live: LiveView | None,
    pass_threshold: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int, int, bool]:
    """v1 grounding plus: known stages only, live references that exist, one score per stage."""
    reqs, findings, stripped, score, meets_bar = _ground_and_sanitize_evaluation(
        parsed,
        line_counts=dict(code.line_counts),
        partial_files=set(code.partial_files),
        deleted_files=set(code.deleted_files),
        pass_threshold=pass_threshold,
        path_exists=code.path_exists,
    )
    refs = live.refs if live is not None else frozenset()

    def clean_refs(raw: Any) -> list[str]:
        nonlocal stripped
        kept: list[str] = []
        for ref in raw or []:
            text = str(ref).strip()
            if text in refs:
                kept.append(text[:120])
            elif text:
                stripped += 1
        return kept[:12]

    def clean_stage(raw: Any) -> str | None:
        value = str(raw or "").strip().lower()
        if value in {"ci", "validation_engine"}:
            value = "validation"
        return value if value in STAGES else None

    raw_reqs = [r for r in parsed.get("requirements") or [] if isinstance(r, dict)]
    for clean, raw in zip(reqs, raw_reqs, strict=False):
        clean["stage_blame"] = (
            None if clean["status"] == "pass" else clean_stage(raw.get("stage_blame"))
        )
        clean["evidence_refs"] = clean_refs(raw.get("evidence_refs"))
    # v1 grounding drops findings it cannot verify; pair the survivors back up by summary.
    raw_findings = {
        str(f.get("summary") or "").strip()[:400]: f
        for f in parsed.get("findings") or []
        if isinstance(f, dict)
    }
    for clean in findings:
        raw = raw_findings.get(clean["summary"], {})
        clean["stage"] = clean_stage(raw.get("stage"))
        clean["evidence_refs"] = clean_refs(raw.get("evidence_refs"))

    stage_scores: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in parsed.get("stage_scores") or []:
        if not isinstance(entry, dict):
            continue
        stage = clean_stage(entry.get("stage"))
        value = entry.get("score")
        rationale = str(entry.get("rationale") or "").strip()
        if stage is None or stage in seen or not isinstance(value, (int, float)):
            continue
        if len(rationale) < 3:
            continue
        seen.add(stage)
        stage_scores.append(
            {"stage": stage, "score": max(0, min(10, int(value))), "rationale": rationale[:800]}
        )
    return reqs, findings, stage_scores, stripped, score, meets_bar


def evaluate_workflow(
    db: Session,
    *,
    dossier: WorkflowDossier,
    code: CodeView,
    live: LiveView | None = None,
    budget: CostBudget | None = None,
    evaluator_agent: EvaluatorAgent | None = None,
    si_settings: SelfImproveSettings | None = None,
    app_config: Settings = default_settings,
    progress: Callable[[str], None] = lambda _m: None,
) -> EvaluationOutcome:
    """Judge the whole workflow with the v2 prompt and store an ``evaluation-report/2``."""
    cfg = si_settings or load_self_improve_settings()
    budget = budget or CostBudget(cfg.self_improve_max_cost_usd_per_workflow)
    agent = evaluator_agent or EvaluatorAgent(
        build_sonnet_provider(cfg.self_improve_judge_model, app_config),
        prompt_version="evaluator-v2",
        temperature=cfg.self_improve_temperature,
    )
    workflow_id = dossier.workflow_id
    artefacts = ArtefactService(db)
    rows = artefacts.get_for_workflow(workflow_id)

    def latest(kind: ArtefactType):  # type: ignore[no-untyped-def]
        matched = [a for a in rows if a.type is kind]
        return max(matched, key=lambda a: (a.created_at, a.version)) if matched else None

    eng_run = latest(ArtefactType.ENGINEERING_RUN)
    review = latest(ArtefactType.REVIEW_REPORT)
    mr = latest(ArtefactType.MERGE_REQUEST)
    parent = mr or review or eng_run
    parent_ids = [parent.artefact_id] if parent is not None else []

    dossier_text = render_dossier(dossier)
    live_text = live.text if live is not None else ""
    images = live.images[: cfg.self_improve_max_judge_images] if live is not None else ()

    executions = AgentExecutionService(db)
    execution = executions.start(
        workflow_id=workflow_id,
        agent_type=AGENT_TYPE,
        model=cfg.self_improve_judge_model,
        provider="openrouter",
        input_artefact_ids=parent_ids or None,
        run_metadata={
            "purpose": "post_workflow_evaluation",
            "live_status": live.status if live is not None else "not_run_live",
            "dossier_chars": len(dossier_text),
            "images": len(images),
        },
    )
    db.commit()
    try:
        parsed: dict[str, Any] | None = None
        last = None
        correction: str | None = None
        previous: str | None = None
        for attempt in range(3):
            budget.check("asking the judge")
            progress(f"Judge ({cfg.self_improve_judge_model}), try {attempt + 1}...")
            last = agent.judge_workflow(
                request_text=dossier.raw_statement,
                dossier_text=dossier_text,
                diff_text=code.diff_text,
                file_excerpts=code.excerpts,
                live_text=live_text,
                images=images,
                model=cfg.self_improve_judge_model,
                correction_feedback=correction,
                previous_response=previous,
            )
            budget.add(last.response.estimated_cost_usd)
            try:
                candidate, _repaired = parse_model_json(last.raw_content)
                if not isinstance(candidate, dict):
                    raise ValueError("Top-level JSON value must be an object.")
                parsed = candidate
                break
            except Exception as exc:  # noqa: BLE001
                previous, correction = last.raw_content, f"JSON parse error: {exc}"
        if parsed is None or last is None:
            raise EvaluationServiceError("The judge did not return valid JSON after 3 tries.")

        reqs, findings, stage_scores, stripped, score, meets_bar = _ground_v2(
            parsed, code=code, live=live, pass_threshold=cfg.self_improve_pass_threshold
        )
        live_status = live.status if live is not None else "not_run_live"
        if live_status in {"build_failed", "start_failed"}:
            # The change does not even run: never a pass, whatever the judge thought.
            score, meets_bar = min(score, max(0, cfg.self_improve_pass_threshold - 30)), False
        summary = str(parsed.get("summary") or "").strip()[:2000]
        if len(summary) < 3:
            summary = "Evaluated the workflow against the user's request."
        content: dict[str, Any] = {
            "schema_version": EVALUATION_REPORT_SCHEMA_V2,
            "workflow_id": str(workflow_id),
            "repository": dossier.project_path or "unknown",
            "local_repo_path": live.local_repo_path if live is not None else None,
            "commit_sha": code.head_sha,
            "base_sha": code.base_sha,
            "score": score,
            "meets_bar": meets_bar,
            "summary": summary,
            "requirements": reqs[:40],
            "findings": findings[:50],
            "unverified_claims_stripped": stripped,
            "restored_cleanly": live.restored_cleanly if live is not None else True,
            "source_engineering_run_id": str(eng_run.artefact_id) if eng_run else None,
            "source_review_id": str(review.artefact_id) if review else None,
            "source_merge_request_id": str(mr.artefact_id) if mr else None,
            "workflow_final_state": dossier.final_state[:64],
            "stage_scores": stage_scores,
            "live_status": live_status,
            "live_summary": live_text[:4000] if live_text else None,
            "screenshots": list(live.screenshots[:60]) if live is not None else [],
            "evidence_dir": live.evidence_dir if live is not None else None,
            "judge_model": str(last.model or cfg.self_improve_judge_model)[:200],
            "cost_usd": round(budget.spent_usd, 6),
        }
        validation = ArtefactValidator().validate(
            ArtefactType.EVALUATION_REPORT,
            content,
            ValidationContext(artefact_repository=artefacts),
        )
        if not validation.valid:
            errors = "; ".join(f"{e.path}: {e.message}" for e in validation.errors[:5])
            raise EvaluationServiceError(f"Evaluation report failed schema check: {errors}")
        usage = last.response.usage
        raw_cost = last.response.estimated_cost_usd
        artefact = artefacts.create(
            workflow_id=workflow_id,
            type=ArtefactType.EVALUATION_REPORT,
            content=content,
            produced_by=AGENT_TYPE,
            status=ArtefactStatus.APPROVED,
            parent_ids=parent_ids or None,
            model_provider=f"{last.provider}/{last.model}",
            prompt_version=last.prompt_version,
            execution_id=execution.execution_id,
            actor_type=AuditActorType.AGENT,
        )
        executions.complete(
            execution,
            output_artefact_ids=[artefact.artefact_id],
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            estimated_cost=Decimal(str(raw_cost)) if raw_cost is not None else None,
        )
        db.commit()
        return EvaluationOutcome(
            artefact_id=artefact.artefact_id,
            content=content,
            score=score,
            meets_bar=meets_bar,
            summary=summary,
            findings_count=len(findings),
            critical_count=sum(1 for f in findings if f["severity"] == "critical"),
            restored_cleanly=content["restored_cleanly"],
            cost_usd=Decimal(str(budget.spent_usd)),
        )
    except Exception as exc:
        db.rollback()
        executions.fail(execution, error_message=str(exc)[:500])
        db.commit()
        raise
