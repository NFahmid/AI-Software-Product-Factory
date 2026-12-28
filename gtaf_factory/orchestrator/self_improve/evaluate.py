"""Post-workflow evaluation service: copy changes to local repo, judge with Sonnet, restore cleanly."""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.agents.evaluator import AGENT_TYPE, EvaluatorAgent
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.factory_common.json_repair import parse_model_json
from gtaf_factory.integrations.llm.openrouter import OpenRouterAdapter
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.self_improve.config import (
    SelfImproveSettings,
    load_self_improve_settings,
)
from gtaf_factory.orchestrator.self_improve.local_repo_sync import (
    AppliedWorkflowChanges,
    LocalRepoEvaluationSession,
)
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext

_MAX_FILE_LINES = 500
_MAX_EXCERPT_CHARS = 75_000
_SKIP_SCAN_DIRS = frozenset(
    {".git", "node_modules", ".next", "__pycache__", ".pytest_cache", ".factory_demo_backups"}
)
_TEXT_EXTS = frozenset(
    {
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".css",
        ".scss",
        ".json",
        ".py",
        ".html",
        ".md",
        ".yaml",
        ".yml",
        ".svg",
    }
)


class EvaluationServiceError(RuntimeError):
    """Post-workflow evaluation could not be completed."""


@dataclass(frozen=True)
class EvaluationOutcome:
    artefact_id: uuid.UUID
    content: dict[str, Any]
    score: int
    meets_bar: bool
    summary: str
    findings_count: int
    critical_count: int
    restored_cleanly: bool
    cost_usd: Decimal | None


def build_sonnet_provider(model: str, app_config: Settings = default_settings) -> LLMProvider:
    api_key = app_config.openrouter_api_key.get_secret_value()
    return OpenRouterAdapter(
        api_key=api_key,
        default_model=model,
        fallback_models=[],
        timeout_seconds=180.0,
    )


def extract_raw_problem_statement(
    db: Session, workflow_id: uuid.UUID, *, fallback_statement: str = ""
) -> str:
    """Return ONLY the user's raw original request (from ``RESEARCH.problem``), never PM rewrites."""
    rows = ArtefactService(db).get_for_workflow(workflow_id)
    research_rows = [a for a in rows if a.type is ArtefactType.RESEARCH]
    if research_rows:
        latest = max(research_rows, key=lambda a: (a.created_at, a.version))
        problem = str(
            latest.content.get("description") or latest.content.get("problem") or ""
        ).strip()
        if problem:
            return problem
    # Fallback only when a seeded or pre-PM workflow had no RESEARCH artefact:
    story_rows = [a for a in rows if a.type is ArtefactType.USER_STORY]
    if story_rows:
        story = max(story_rows, key=lambda a: (a.created_at, a.version)).content
        return "\n".join(
            str(story.get(k) or "") for k in ("title", "i_want", "so_that") if story.get(k)
        )
    if fallback_statement.strip():
        return fallback_statement.strip()
    raise EvaluationServiceError(f"Workflow {workflow_id} has no problem statement to evaluate.")


def _latest_artefact(rows: list[Artefact], kind: ArtefactType) -> Artefact | None:
    matched = [a for a in rows if a.type is kind]
    return max(matched, key=lambda a: (a.created_at, a.version)) if matched else None


def _summarize_ci(ci_artefact: Artefact | None) -> str:
    if ci_artefact is None:
        return "No CI gate result recorded."
    content = ci_artefact.content
    overall = content.get("overall_status") or content.get("status") or "unknown"
    lines = [f"overall_status: {overall}"]
    for check in content.get("checks") or []:
        if isinstance(check, dict):
            lines.append(
                f"- {check.get('name', '?')}: {check.get('status', '?')} "
                f"(required={check.get('required', True)}, exit_code={check.get('exit_code')})"
            )
    return "\n".join(lines)


def _pick_related_files(
    local_repo: Path, request_text: str, already: set[str], limit: int = 4
) -> list[str]:
    words = {
        w.lower()
        for w in re.findall(r"[a-zA-Z]{4,}", request_text)
        if w.lower()
        not in {"when", "with", "that", "this", "from", "have", "show", "make", "page", "pages"}
    }
    scored: list[tuple[int, str]] = []
    for dirpath, dirnames, filenames in os.walk(local_repo):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_SCAN_DIRS]
        rel_dir = Path(dirpath).relative_to(local_repo)
        for fname in filenames:
            if fname == "package-lock.json":
                continue
            ext = Path(fname).suffix.lower()
            if ext not in _TEXT_EXTS:
                continue
            rel = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
            if rel in already:
                continue
            full = Path(dirpath) / fname
            try:
                text = full.read_text(encoding="utf-8", errors="ignore").lower()
            except OSError:
                continue
            score = sum(3 if w in rel.lower() else (1 if w in text else 0) for w in words)
            if score > 0:
                scored.append((score, rel))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [rel for _, rel in scored[:limit]]


def _render_numbered_files(
    local_repo: Path,
    applied: AppliedWorkflowChanges,
    request_text: str,
) -> tuple[str, dict[str, int], set[str]]:
    """Return rendered numbered excerpts, total line counts per shown file, and partial file set."""
    primary = [*applied.added_files, *applied.modified_files]
    related = _pick_related_files(local_repo, request_text, set(primary), limit=4)
    chunks: list[str] = []
    line_counts: dict[str, int] = {}
    partial_files: set[str] = set()
    used_chars = 0

    for rel in [*primary, *related]:
        full = local_repo / rel
        if not full.is_file():
            continue
        try:
            lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        total = len(lines)
        line_counts[rel] = total
        role = "MODIFIED/ADDED" if rel in primary else "RELATED CONTEXT"
        if total <= _MAX_FILE_LINES:
            header = f"=== {rel} [{role}] [COMPLETE: lines 1-{total}] ==="
            numbered = "\n".join(f"{idx:>4}: {line}" for idx, line in enumerate(lines, 1))
        else:
            partial_files.add(rel)
            shown = lines[:_MAX_FILE_LINES]
            header = (
                f"=== {rel} [{role}] [PARTIAL: lines 1-{_MAX_FILE_LINES} of {total}; "
                f"lines {_MAX_FILE_LINES + 1}-{total} not shown] ==="
            )
            numbered = (
                "\n".join(f"{idx:>4}: {line}" for idx, line in enumerate(shown, 1))
                + f"\n... (lines {_MAX_FILE_LINES + 1}-{total} not shown)"
            )
        block = f"{header}\n{numbered}"
        if used_chars + len(block) > _MAX_EXCERPT_CHARS and chunks:
            break
        chunks.append(block)
        used_chars += len(block)

    for deleted in applied.deleted_files:
        chunks.append(f"=== {deleted} [DELETED BY WORKFLOW] ===")

    return "\n\n".join(chunks), line_counts, partial_files


def _ground_and_sanitize_evaluation(
    parsed: dict[str, Any],
    *,
    local_repo: Path | None = None,
    line_counts: dict[str, int],
    partial_files: set[str],
    deleted_files: set[str],
    pass_threshold: int,
    path_exists: Callable[[str], bool] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int, bool]:
    """Verify cited files/lines and compute deterministic ``meets_bar``.

    Paths are checked with ``path_exists`` (e.g. against the head commit's tree), or against the
    files of ``local_repo`` when only that is given.
    """
    if path_exists is None:
        if local_repo is None:
            raise ValueError("Give local_repo or path_exists.")
        root = local_repo

        def path_exists(rel: str) -> bool:
            return (root / rel).exists()

    stripped = 0
    clean_reqs: list[dict[str, Any]] = []
    for idx, raw_req in enumerate(parsed.get("requirements") or [], 1):
        if not isinstance(raw_req, dict):
            continue
        cited: list[str] = []
        for p in raw_req.get("cited_files") or []:
            sp = str(p).strip()
            if sp and (path_exists(sp) or sp in deleted_files):
                cited.append(sp)
            elif sp:
                stripped += 1
        status = str(raw_req.get("status") or "fail").lower()
        if status not in {"pass", "partial", "fail"}:
            status = "partial"
        clean_reqs.append(
            {
                "requirement_id": str(raw_req.get("requirement_id") or f"REQ-{idx}")[:32],
                "requirement": str(raw_req.get("requirement") or "Unspecified requirement")[:600],
                "status": status,
                "evidence": str(raw_req.get("evidence") or "Checked against diff.")[:1200],
                "cited_files": cited[:25],
            }
        )

    clean_findings: list[dict[str, Any]] = []
    for raw_f in parsed.get("findings") or []:
        if not isinstance(raw_f, dict):
            continue
        raw_path = raw_f.get("path")
        path = str(raw_path).strip() if isinstance(raw_path, str) and raw_path.strip() else None
        line = raw_f.get("line") if isinstance(raw_f.get("line"), int) else None
        details = str(raw_f.get("details") or "").strip()
        summary = str(raw_f.get("summary") or "").strip()

        if path is not None:
            exists_now = path_exists(path)
            if not exists_now and path not in deleted_files:
                stripped += 1
                continue
            if path in partial_files and any(
                phrase in (summary + " " + details).lower()
                for phrase in ("missing", "absent", "does not define", "not imported")
            ):
                if line is None or line > _MAX_FILE_LINES:
                    stripped += 1
                    continue
            max_line = line_counts.get(path)
            if line is not None and max_line is not None and (line < 1 or line > max_line):
                line = None

        sev = str(raw_f.get("severity") or "important").lower()
        if sev not in {"critical", "important", "minor"}:
            sev = "important"
        if len(summary) >= 3 and len(details) >= 3:
            clean_findings.append(
                {
                    "summary": summary[:400],
                    "severity": sev,
                    "details": details[:1500],
                    "path": path[:300] if path else None,
                    "line": line if (isinstance(line, int) and line >= 1) else None,
                }
            )

    raw_score = parsed.get("score")
    score = int(raw_score) if isinstance(raw_score, (int, float)) else 0
    score = max(0, min(100, score))

    has_critical = any(f["severity"] == "critical" for f in clean_findings)
    has_failed_req = any(r["status"] == "fail" for r in clean_reqs)
    has_partial_req = any(r["status"] == "partial" for r in clean_reqs)
    important_count = sum(1 for f in clean_findings if f["severity"] == "important")

    if has_critical or has_failed_req:
        score = min(score, max(0, pass_threshold - 10))
    elif has_partial_req or important_count >= 2:
        score = min(score, max(0, pass_threshold - 5))

    meets_bar = (
        score >= pass_threshold and not has_critical and not has_failed_req and not has_partial_req
    )
    return clean_reqs, clean_findings, stripped, score, meets_bar


def evaluate_workflow_on_local_repo(
    db: Session,
    *,
    workflow_id: uuid.UUID,
    local_repo: Path,
    git_source: Path,
    base_sha: str,
    head_sha: str,
    repository_name: str,
    evaluator_agent: EvaluatorAgent | None = None,
    si_settings: SelfImproveSettings | None = None,
    app_config: Settings = default_settings,
    backup_root: Path | None = None,
) -> EvaluationOutcome:
    """Copy ``base_sha..head_sha`` into ``local_repo``, evaluate with Sonnet, and restore."""
    cfg = si_settings or load_self_improve_settings()
    llm = build_sonnet_provider(cfg.self_improve_judge_model, app_config)
    # The diff-only path keeps the v1 prompt; whole-workflow judging is ``evaluate_workflow``.
    agent = evaluator_agent or EvaluatorAgent(
        llm, prompt_version="evaluator-v1", temperature=cfg.self_improve_temperature
    )

    artefacts = ArtefactService(db)
    rows = artefacts.get_for_workflow(workflow_id)
    eng_run = _latest_artefact(rows, ArtefactType.ENGINEERING_RUN)
    review = _latest_artefact(rows, ArtefactType.REVIEW_REPORT)
    mr = _latest_artefact(rows, ArtefactType.MERGE_REQUEST)
    ci = _latest_artefact(rows, ArtefactType.CI_RESULT)

    raw_statement = extract_raw_problem_statement(db, workflow_id)
    ci_summary = _summarize_ci(ci)
    bkp_root = backup_root or cfg.backup_root

    executions = AgentExecutionService(db)
    parent = mr or review or eng_run
    parent_ids = [parent.artefact_id] if parent is not None else []

    session = LocalRepoEvaluationSession(
        local_repo=local_repo,
        git_source=git_source,
        base_sha=base_sha,
        head_sha=head_sha,
        backup_root=bkp_root,
        workflow_id=str(workflow_id),
    )

    execution = executions.start(
        workflow_id=workflow_id,
        agent_type=AGENT_TYPE,
        model=cfg.self_improve_judge_model,
        provider="openrouter",
        input_artefact_ids=parent_ids or None,
        run_metadata={"purpose": "post_workflow_evaluation", "local_repo": str(local_repo)},
    )

    try:
        with session as applied:
            excerpts, line_counts, partial_files = _render_numbered_files(
                local_repo, applied, raw_statement
            )
            correction: str | None = None
            prev_raw: str | None = None
            parsed_json: dict[str, Any] | None = None
            last_output = None

            for _attempt in range(3):
                out = agent.evaluate(
                    request_text=raw_statement,
                    ci_summary=ci_summary,
                    diff_text=applied.diff_text,
                    file_excerpts=excerpts,
                    changed_files=applied.changed_files,
                    model=cfg.self_improve_judge_model,
                    correction_feedback=correction,
                    previous_response=prev_raw,
                )
                last_output = out
                try:
                    candidate, _repaired = parse_model_json(out.raw_content)
                    if not isinstance(candidate, dict):
                        raise ValueError("Top-level JSON value must be an object.")
                    parsed_json = candidate
                    break
                except Exception as exc:  # noqa: BLE001
                    prev_raw = out.raw_content
                    correction = f"JSON parse error: {exc}"

            if parsed_json is None or last_output is None:
                raise EvaluationServiceError("Evaluator failed to return valid JSON after 3 tries.")

            clean_reqs, clean_findings, stripped, score, meets_bar = (
                _ground_and_sanitize_evaluation(
                    parsed_json,
                    local_repo=local_repo,
                    line_counts=line_counts,
                    partial_files=partial_files,
                    deleted_files=set(applied.deleted_files),
                    pass_threshold=cfg.self_improve_pass_threshold,
                )
            )
            summary_text = str(
                parsed_json.get("summary") or "Evaluated workflow output against user statement."
            ).strip()[:2000]
            if len(summary_text) < 3:
                summary_text = "Evaluated workflow output against user statement."

        restored_ok = bool(session.restore_result and session.restore_result.restored_cleanly)
        content: dict[str, Any] = {
            "schema_version": "evaluation-report/1",
            "workflow_id": str(workflow_id),
            "repository": repository_name,
            "local_repo_path": str(local_repo),
            "commit_sha": head_sha,
            "base_sha": base_sha,
            "score": score,
            "meets_bar": meets_bar,
            "summary": summary_text,
            "requirements": clean_reqs,
            "findings": clean_findings,
            "unverified_claims_stripped": stripped,
            "restored_cleanly": restored_ok,
            "source_engineering_run_id": str(eng_run.artefact_id) if eng_run else None,
            "source_review_id": str(review.artefact_id) if review else None,
            "source_merge_request_id": str(mr.artefact_id) if mr else None,
        }
        validation = ArtefactValidator().validate(
            ArtefactType.EVALUATION_REPORT,
            content,
            ValidationContext(artefact_repository=artefacts),
        )
        if not validation.valid:
            errors = "; ".join(f"{e.path}: {e.message}" for e in validation.errors[:5])
            raise EvaluationServiceError(f"Evaluation report failed schema check: {errors}")

        usage = last_output.response.usage
        raw_cost = last_output.response.estimated_cost_usd
        cost_usd = Decimal(str(raw_cost)) if raw_cost is not None else None
        artefact = artefacts.create(
            workflow_id=workflow_id,
            type=ArtefactType.EVALUATION_REPORT,
            content=content,
            produced_by=AGENT_TYPE,
            status=ArtefactStatus.APPROVED,
            parent_ids=parent_ids or None,
            model_provider=f"{last_output.provider}/{last_output.model}",
            prompt_version=last_output.prompt_version,
            execution_id=execution.execution_id,
            actor_type=AuditActorType.AGENT,
        )
        artefact_id = artefact.artefact_id
        executions.complete(
            execution,
            output_artefact_ids=[artefact_id],
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            estimated_cost=cost_usd,
        )
        db.commit()

        critical_count = sum(1 for f in clean_findings if f["severity"] == "critical")
        return EvaluationOutcome(
            artefact_id=artefact_id,
            content=content,
            score=score,
            meets_bar=meets_bar,
            summary=summary_text,
            findings_count=len(clean_findings),
            critical_count=critical_count,
            restored_cleanly=restored_ok,
            cost_usd=cost_usd,
        )
    except Exception as exc:
        executions.fail(execution, error_message=str(exc)[:500])
        db.commit()
        raise
