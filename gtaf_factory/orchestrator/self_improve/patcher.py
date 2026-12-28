"""Guarded TDD Factory Meta-Engineer: synthesizes & verifies patches on a factory clone."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.agents.common.project_context import _fence
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.factory_common.json_repair import parse_model_json
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMRole
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.self_improve.budget import CostBudget
from gtaf_factory.orchestrator.self_improve.config import (
    FactoryRepoSettings,
    SelfImproveSettings,
    load_factory_repo_settings,
    load_self_improve_settings,
)
from gtaf_factory.orchestrator.self_improve.diagnose import mark_findings_decided
from gtaf_factory.orchestrator.self_improve.evaluate import build_sonnet_provider
from gtaf_factory.orchestrator.self_improve.generalization_guard import check_generalizability
from gtaf_factory.orchestrator.self_improve.path_guard import assert_allowed_factory_paths
from gtaf_factory.orchestrator.self_improve.publisher import (
    FactoryPublishError,
    FactoryRepoPublisher,
    PreparedPatch,
    PublishedImprovementMR,
    assert_no_ai_attribution,
    run_scoped_factory_checks,
    sanitize_attribution,
)
from gtaf_factory.orchestrator.self_improve.replay.prompt_text import (
    render_prompt_in_clone,
    stage_prompt_package,
)
from gtaf_factory.orchestrator.self_improve.replay.verify import FixVerification, verify_prompt_fix
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext
from gtaf_factory.prompts.factory_patcher import CURRENT_PROMPT_VERSION, render_system_prompt

AGENT_TYPE = "factory_patcher"


class FactoryPatchError(RuntimeError):
    """Could not generate and verify a passing factory patch."""


class FixNotVerified(RuntimeError):  # noqa: N818 - reads as a statement, like the others here
    """The replay check did not show the fix helps, and nobody chose to open the MR anyway."""

    def __init__(self, verification: FixVerification) -> None:
        super().__init__(
            "The replay check did not show that this change helps "
            f"({verification.reason}); no merge request was opened."
        )
        self.verification = verification


def apply_search_replace(original: str, edits: list[tuple[str, str]], *, path: str) -> str:
    """Apply exact, unique search/replace edits in order. Raises ``FactoryPatchError``."""
    text = original
    for n, (search, replace) in enumerate(edits, 1):
        if not search:
            raise FactoryPatchError(f"{path}: edit {n} has an empty `search`.")
        count = text.count(search)
        if count != 1:
            where = "does not occur" if count == 0 else f"occurs {count} times"
            raise FactoryPatchError(
                f"{path}: the `search` text of edit {n} {where} in the current file; copy a "
                "unique span exactly from the file shown to you."
            )
        text = text.replace(search, replace, 1)
    return text


def _file_map_from_answer(repo_clone: Path, parsed: dict[str, Any]) -> dict[str, str]:
    """Final contents of every touched file: edits applied to existing files, plus new files."""
    edits_by_path: dict[str, list[tuple[str, str]]] = {}
    for entry in parsed.get("edits") or []:
        if not isinstance(entry, dict):
            continue
        rel = str(entry.get("path") or "").strip()
        edits_by_path.setdefault(rel, []).append(
            (str(entry.get("search") or ""), str(entry.get("replace") or ""))
        )
    new_files: dict[str, str] = {}
    for key in ("new_files", "files"):  # "files": the v1 shape, accepted for new files only
        for entry in parsed.get(key) or []:
            if isinstance(entry, dict):
                new_files[str(entry.get("path") or "").strip()] = str(entry.get("content") or "")
    if not edits_by_path and not new_files:
        raise FactoryPatchError("The answer has no `edits` and no `new_files`.")
    assert_allowed_factory_paths([*edits_by_path, *new_files])
    file_map: dict[str, str] = {}
    for rel, edits in edits_by_path.items():
        target = repo_clone / rel
        if not target.is_file():
            raise FactoryPatchError(f"{rel} does not exist; create it under `new_files` instead.")
        file_map[rel] = apply_search_replace(target.read_text(encoding="utf-8"), edits, path=rel)
    for rel, content in new_files.items():
        if rel in file_map:
            raise FactoryPatchError(f"{rel} is both edited and created; use one of the two.")
        if (repo_clone / rel).exists():
            raise FactoryPatchError(
                f"{rel} already exists: change it with `edits` (exact search/replace), "
                "not by returning the whole file."
            )
        file_map[rel] = content if content.endswith("\n") else content + "\n"
    return file_map


def _changed_prompt_packages(paths: list[str]) -> set[str]:
    found: set[str] = set()
    for rel in paths:
        m = re.match(r"^gtaf_factory/prompts/([a-z0-9_]+)/", rel)
        if m:
            found.add(m.group(1))
    return found


@dataclass(frozen=True)
class SelfImprovementExecutionOutcome:
    run_artefact: Artefact
    published: PublishedImprovementMR
    cost_usd: Decimal | None


def _read_factory_context(repo_clone: Path, proposal: dict[str, Any]) -> str:
    """Gather exact current contents of target files and adjacent prompts/tests from ``repo_clone``."""
    blocks: list[str] = []
    seen: set[str] = set()

    def _add_file(rel: str, label: str) -> None:
        if rel in seen:
            return
        seen.add(rel)
        full = repo_clone / rel
        if full.is_file():
            content = full.read_text(encoding="utf-8", errors="replace")
            blocks.append(f"=== {rel} [{label} — EXISTING] ===\n{content[:18_000]}")
        else:
            blocks.append(f"=== {rel} [{label} — DOES NOT EXIST YET (TO CREATE)] ===")

    for item in proposal.get("target_files") or []:
        if isinstance(item, dict) and item.get("path"):
            rel = str(item["path"])
            _add_file(rel, f"TARGET ({item.get('action', 'modify')})")
            # If creating a new prompt version `gtaf_factory/prompts/<stage>/v<N>.py`, also show
            # `__init__.py` and the latest existing `v<M>.py` so the patcher copies exact structure!
            m = re.match(r"^(gtaf_factory/prompts/[a-z0-9_]+)/v\d+\.py$", rel)
            if m:
                pkg = m.group(1)
                _add_file(f"{pkg}/__init__.py", "PROMPT REGISTRY")
                pkg_dir = repo_clone / pkg
                if pkg_dir.is_dir():
                    existing_vs = sorted(pkg_dir.glob("v*.py"))
                    if existing_vs:
                        _add_file(
                            existing_vs[-1].relative_to(repo_clone).as_posix(),
                            "LATEST EXISTING PROMPT VERSION",
                        )

    for extra_ref in (
        "gtaf_factory/orchestrator/validation/validator.py",
        "gtaf_factory/orchestrator/validation/validation_models.py",
        "gtaf_factory/orchestrator/validation/design_validator.py",
    ):
        if (repo_clone / extra_ref).is_file():
            _add_file(extra_ref, "VALIDATION REFERENCE")

    return "\n\n".join(blocks)


def _assert_prompt_versioning_discipline(
    repo_clone: Path, original_snapshots: dict[str, str | None], files: dict[str, str]
) -> None:
    """Ensure existing ``prompts/<stage>/v<N>.py`` files are never mutated in place."""
    for rel in files:
        if re.match(r"^gtaf_factory/prompts/[a-z0-9_]+/v\d+\.py$", rel):
            if original_snapshots.get(rel) is not None:
                raise FactoryPatchError(
                    f"{rel} already exists in the factory repository. Create the next v<N+1>.py "
                    "and update __init__.py instead of editing an existing prompt version in place."
                )


def _snapshot_targets(repo_clone: Path, paths: list[str]) -> dict[str, str | None]:
    snap: dict[str, str | None] = {}
    for rel in paths:
        f = repo_clone / rel
        snap[rel] = f.read_text(encoding="utf-8") if f.is_file() else None
    return snap


def _restore_targets(repo_clone: Path, snap: dict[str, str | None]) -> None:
    for rel, content in snap.items():
        f = repo_clone / rel
        if content is None:
            if f.exists():
                f.unlink()
        else:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(content, encoding="utf-8", newline="\n")


def _model_id_for_openrouter(model: str) -> str:
    clean = model.strip()
    if clean.startswith("openrouter/"):
        return clean[len("openrouter/") :]
    return clean


def _source_workflow_ids(proposal: dict[str, Any], workflow_id: uuid.UUID) -> list[uuid.UUID]:
    """The workflows the proposal came from (the triggering one when it names none)."""
    ids: list[uuid.UUID] = []
    for raw_id in proposal.get("source_workflow_ids") or [str(workflow_id)]:
        try:
            ids.append(uuid.UUID(str(raw_id)))
        except ValueError:
            continue
    return ids


def _patch_messages(
    user_prompt: str, correction: str | None, prev_raw: str | None
) -> list[LLMMessage]:
    """The patch request, plus the previous answer and its errors when this is a retry."""
    msgs = [
        LLMMessage(role=LLMRole.SYSTEM, content=render_system_prompt(CURRENT_PROMPT_VERSION)),
        LLMMessage(role=LLMRole.USER, content=user_prompt),
    ]
    if correction and prev_raw:
        msgs.append(LLMMessage(role=LLMRole.ASSISTANT, content=prev_raw))
        msgs.append(
            LLMMessage(
                role=LLMRole.USER,
                content=(
                    "Your previous patch failed verification or guardrails. Fix EVERY "
                    "error below and return the complete corrected JSON object:\n\n" + correction
                ),
            )
        )
    return msgs


def _write_checked_patch(
    repo_clone: Path,
    parsed: dict[str, Any],
    snap: dict[str, str | None],
    *,
    repository_name: str,
    local_repo_path: str,
) -> dict[str, str]:
    """Check the model's files against the guardrails and write them into the clone.

    ``snap`` is filled with the files' previous contents before anything is written, so the caller
    can put them back whatever fails. Returns the written files by normalised path.
    """
    file_map = _file_map_from_answer(repo_clone, parsed)
    norm_paths = assert_allowed_factory_paths(file_map.keys())
    normalized_map = {
        norm: file_map[orig] for orig, norm in zip(file_map.keys(), norm_paths, strict=True)
    }
    if not any(p.startswith("tests/") for p in normalized_map):
        raise FactoryPatchError("Patch must include at least one unit test file under `tests/`.")

    snap.update(_snapshot_targets(repo_clone, list(normalized_map.keys())))
    _assert_prompt_versioning_discipline(repo_clone, snap, normalized_map)

    leaked = check_generalizability(
        normalized_map.values(),
        repository_name=repository_name,
        local_repo_path=local_repo_path,
    )
    if leaked:
        raise FactoryPatchError(
            f"Patch files contain target-repo-specific terms {leaked}; keep factory "
            "code 100% stack-general."
        )

    for p, text in normalized_map.items():
        assert_no_ai_attribution(text)
        dest = repo_clone / p
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8", newline="\n")
    return normalized_map


def _prepared_patch(
    parsed: dict[str, Any],
    proposal: dict[str, Any],
    workflow_id: uuid.UUID,
    verification: FixVerification,
    check_log: str,
    final_files: dict[str, str],
) -> PreparedPatch:
    """Branch name, commit message and merge request text for a verified patch."""
    slug = re.sub(
        r"[^a-z0-9\-]+", "-", str(parsed.get("branch_slug") or "factory-check").lower()
    ).strip("-")[:50]
    if len(slug) < 3:
        slug = "factory-validation-check"

    commit_title = sanitize_attribution(
        str(parsed.get("commit_title") or "feat(validation): tighten artefact checks")
    ).splitlines()[0][:72]
    if not re.match(r"^(feat|fix|refactor|test|chore)\([a-z0-9_\-]+\):\s+\S+", commit_title):
        commit_title = f"feat(orchestrator): {commit_title[:52]}"

    why_txt = sanitize_attribution(str(parsed.get("why") or proposal["root_cause_analysis"]))
    what_txt = sanitize_attribution(str(parsed.get("what") or proposal["proposed_fix_spec"]))
    impact_txt = sanitize_attribution(
        str(parsed.get("impact") or "Prevents recurring downstream defects without regressions.")
    )

    commit_message = (
        f"{commit_title}\n\nWhy:\n{why_txt}\n\nWhat:\n{what_txt}\n\nImpact:\n{impact_txt}"
    )
    sources = ", ".join(proposal.get("source_workflow_ids") or [str(workflow_id)])
    mr_description = (
        f"## Why\n\n{why_txt}\n\n"
        f"## What\n\n{what_txt}\n\n"
        f"## Impact\n\n{impact_txt}\n\n"
        f"## Traceability\n\n"
        f"- Triggering workflow(s): {sources}\n"
        f"- Root-cause stage: `{proposal.get('blamed_stage')}` "
        f"(`{proposal.get('root_cause_category')}`)\n\n"
        f"## Replay check\n\n{verification.markdown()}\n\n"
        f"## Scoped Verification\n\n```\n{check_log[-1800:]}\n```"
    )
    mr_title = commit_title
    if verification.status == "not_better":
        mr_title = f"{commit_title} (unverified)"
        mr_description = (
            "> **Unverified:** replaying the blamed stage did not show that this "
            "change helps. It was opened on explicit request; review with extra "
            "care.\n\n" + mr_description
        )
    assert_no_ai_attribution(commit_title, commit_message, mr_title, mr_description)
    return PreparedPatch(
        branch_slug=slug,
        commit_title=commit_title,
        commit_message=commit_message,
        mr_title=mr_title,
        mr_description=mr_description,
        files=final_files,
        verification_summary=check_log,
    )


def _run_content(
    proposal_art: Artefact, published: Any, verification: FixVerification | None
) -> dict[str, Any]:
    """The SELF_IMPROVEMENT_RUN artefact content for a published merge request."""
    run_content: dict[str, Any] = {
        "schema_version": "self-improvement-run/1",
        "source_proposal_id": str(proposal_art.artefact_id),
        "factory_project": published.project_path,
        "target_branch": published.target_branch,
        "source_branch": published.source_branch,
        "commit_sha": published.commit_sha,
        "mr_iid": published.mr_iid,
        "mr_url": published.mr_url,
        "changed_files": list(published.changed_files),
        "verification_passed": True,
        "verification_summary": published.verification_summary[:3000],
    }
    if verification is not None:
        run_content["replay_status"] = verification.status
        run_content["replay_summary"] = verification.markdown()[:3000]
        run_content["unverified_override"] = verification.status == "not_better"
    return run_content


def _store_run(
    db: Session,
    artefacts: ArtefactService,
    workflow_id: uuid.UUID,
    proposal_art: Artefact,
    run_content: dict[str, Any],
    *,
    patch_model: str,
    execution_id: uuid.UUID,
) -> Artefact:
    """Validate and store the SELF_IMPROVEMENT_RUN, and mark the proposal approved."""
    val = ArtefactValidator().validate(
        ArtefactType.SELF_IMPROVEMENT_RUN,
        run_content,
        ValidationContext(artefact_repository=artefacts),
    )
    if not val.valid:
        errs = "; ".join(f"{e.path}: {e.message}" for e in val.errors[:5])
        raise FactoryPatchError(f"SELF_IMPROVEMENT_RUN schema error: {errs}")

    proposal_art.status = ArtefactStatus.APPROVED
    db.add(proposal_art)
    return artefacts.create(
        workflow_id=workflow_id,
        type=ArtefactType.SELF_IMPROVEMENT_RUN,
        content=run_content,
        produced_by=AGENT_TYPE,
        status=ArtefactStatus.APPROVED,
        parent_ids=[proposal_art.artefact_id],
        model_provider=f"openrouter/{patch_model}",
        prompt_version=CURRENT_PROMPT_VERSION,
        execution_id=execution_id,
        actor_type=AuditActorType.AGENT,
    )


def execute_approved_improvement(
    db: Session,
    *,
    workflow_id: uuid.UUID,
    proposal_artefact_id: uuid.UUID,
    repository_name: str,
    local_repo_path: str = "",
    extra_user_note: str = "",
    publisher: FactoryRepoPublisher | None = None,
    llm: LLMProvider | None = None,
    si_settings: SelfImproveSettings | None = None,
    factory_repo_settings: FactoryRepoSettings | None = None,
    app_config: Settings = default_settings,
    on_unverified: Callable[[FixVerification], bool] = lambda _v: False,
    replay_llm: LLMProvider | None = None,
    fix_judge_llm: LLMProvider | None = None,
    session_factory: Callable[[], Session] | None = None,
    progress: Callable[[str], None] = lambda _m: None,
) -> SelfImprovementExecutionOutcome:
    """Clone the factory repo, generate & TDD-verify the patch, replay-check it, open a Draft MR.

    For a prompt fix of a replayable stage (pm, design) the blamed stage is replayed on the
    triggering workflows with the current and the patched prompt. If the patched one is not better,
    ``on_unverified`` decides (default: no merge request; ``FixNotVerified`` is raised).
    """
    cfg = si_settings or load_self_improve_settings()
    f_cfg = factory_repo_settings or load_factory_repo_settings()
    pub = publisher or FactoryRepoPublisher(f_cfg)

    artefacts = ArtefactService(db)
    proposal_art = artefacts.get_latest_version(proposal_artefact_id)
    proposal = dict(proposal_art.content)
    if extra_user_note.strip():
        proposal["user_guidance"] = (
            (proposal.get("user_guidance") or "") + "\n" + extra_user_note.strip()
        ).strip()[:2000]

    patch_model = _model_id_for_openrouter(cfg.self_improve_patch_model)
    provider = llm or build_sonnet_provider(patch_model, app_config)

    executions = AgentExecutionService(db)
    execution = executions.start(
        workflow_id=workflow_id,
        agent_type=AGENT_TYPE,
        model=patch_model,
        provider="openrouter",
        input_artefact_ids=[proposal_art.artefact_id],
        run_metadata={"purpose": "factory_self_patch_and_mr"},
    )

    total_in = 0
    total_out = 0
    total_cost = Decimal("0")
    has_cost = False
    replay_state: dict[str, FixVerification] = {}
    stage = str(proposal.get("blamed_stage") or "")
    source_ids = _source_workflow_ids(proposal, workflow_id)

    def _sessions() -> Session:
        if session_factory is not None:
            return session_factory()
        from gtaf_factory.database.session import SessionLocal

        return SessionLocal()

    def _replay_check(
        repo_clone: Path, changed: list[str], baselines: dict[str, tuple[str, str] | None]
    ) -> FixVerification:
        package = stage_prompt_package(stage)
        if package is None or package not in _changed_prompt_packages(changed):
            return FixVerification(
                "unmeasured",
                stage or "unknown",
                "the change is not a prompt change of a stage that can be replayed",
            )
        candidate = render_prompt_in_clone(repo_clone, package)
        baseline = baselines.get(package)
        progress(f"Replay check: running the {stage} stage with the old and the new prompt...")
        return verify_prompt_fix(
            _sessions,
            stage=stage,
            workflow_ids=source_ids,
            baseline_prompt=baseline[1] if baseline else None,
            candidate_prompt=candidate[1] if candidate else None,
            agent_llm=replay_llm or build_sonnet_provider(app_config.llm_model, app_config),
            agent_model=app_config.llm_model,
            judge_llm=fix_judge_llm
            or build_sonnet_provider(cfg.self_improve_fix_judge_model, app_config),
            judge_model=cfg.self_improve_fix_judge_model,
            budget=CostBudget(cfg.self_improve_max_cost_usd_per_workflow),
            progress=progress,
        )

    def _build_and_verify_inside_clone(repo_clone: Path) -> PreparedPatch:
        nonlocal total_in, total_out, total_cost, has_cost
        # The prompt each replayable stage uses BEFORE any change (the replay's baseline).
        baselines: dict[str, tuple[str, str] | None] = {}
        package = stage_prompt_package(stage)
        if package is not None:
            baselines[package] = render_prompt_in_clone(repo_clone, package)
        context_text = _read_factory_context(repo_clone, proposal)
        user_prompt = (
            "# Approved Factory Improvement Proposal\n\n"
            f"{_fence(json.dumps(proposal, indent=2))}\n\n"
            "# Current Factory Repository Files\n\n"
            f"{_fence(context_text)}\n\n"
            "Implement the changes + unit tests and return the single JSON object now."
        )

        correction: str | None = None
        prev_raw: str | None = None

        for _attempt in range(3):
            msgs = _patch_messages(user_prompt, correction, prev_raw)
            resp = provider.complete(msgs, model=patch_model, temperature=0.1)
            if resp.usage is not None:
                total_in += resp.usage.input_tokens or 0
                total_out += resp.usage.output_tokens or 0
            if resp.estimated_cost_usd is not None:
                total_cost += Decimal(str(resp.estimated_cost_usd))
                has_cost = True

            prev_raw = resp.content
            snap: dict[str, str | None] = {}
            try:
                parsed, _repaired = parse_model_json(resp.content)
                if not isinstance(parsed, dict):
                    raise FactoryPatchError("Patch response must be a JSON object.")
                normalized_map = _write_checked_patch(
                    repo_clone,
                    parsed,
                    snap,
                    repository_name=repository_name,
                    local_repo_path=local_repo_path,
                )

                ok, check_log = run_scoped_factory_checks(repo_clone, list(normalized_map.keys()))
                if not ok:
                    _restore_targets(repo_clone, snap)
                    raise FactoryPatchError(f"Scoped checks failed:\n{check_log}")

                verification = _replay_check(repo_clone, list(normalized_map), baselines)
                if verification.status == "not_better" and not on_unverified(verification):
                    _restore_targets(repo_clone, snap)
                    raise FixNotVerified(verification)
                replay_state["verification"] = verification

                # Re-read formatted files after `ruff format`
                final_files = {
                    p: (repo_clone / p).read_text(encoding="utf-8") for p in normalized_map
                }
                _restore_targets(repo_clone, snap)
                return _prepared_patch(
                    parsed, proposal, workflow_id, verification, check_log, final_files
                )
            except (FactoryPatchError, FactoryPublishError, ValueError) as exc:
                if snap:
                    _restore_targets(repo_clone, snap)
                correction = str(exc)

        raise FactoryPatchError(
            f"Factory patcher failed to produce a verified patch after 3 tries: {correction}"
        )

    try:
        published = pub.clone_and_publish(_build_and_verify_inside_clone)
        cost_val = total_cost if has_cost else None

        run_art = _store_run(
            db,
            artefacts,
            workflow_id,
            proposal_art,
            _run_content(proposal_art, published, replay_state.get("verification")),
            patch_model=patch_model,
            execution_id=execution.execution_id,
        )
        executions.complete(
            execution,
            output_artefact_ids=[run_art.artefact_id],
            input_tokens=total_in or None,
            output_tokens=total_out or None,
            estimated_cost=cost_val,
        )
        mark_findings_decided(
            db,
            proposal_artefact_id=proposal_art.artefact_id,
            status="APPLIED",
            mr_url=published.mr_url,
        )
        return SelfImprovementExecutionOutcome(
            run_artefact=run_art,
            published=published,
            cost_usd=cost_val,
        )
    except Exception as exc:
        executions.fail(execution, error_message=str(exc)[:500])
        db.commit()
        raise
