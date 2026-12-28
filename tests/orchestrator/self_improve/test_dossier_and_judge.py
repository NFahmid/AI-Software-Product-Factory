"""The whole-workflow dossier and the v2 judge (fake model; DB tests use a throwaway database)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from gtaf_factory.agents.evaluator import EvaluatorAgent
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.database.models.workflow_attachment import AttachmentKind, AttachmentPurpose
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.attachments.intake import PreparedAttachment
from gtaf_factory.orchestrator.attachments.service import AttachmentService
from gtaf_factory.orchestrator.self_improve.budget import BudgetExceeded, CostBudget
from gtaf_factory.orchestrator.self_improve.config import SelfImproveSettings
from gtaf_factory.orchestrator.self_improve.dossier import build_dossier, render_dossier
from gtaf_factory.orchestrator.self_improve.judge import (
    CodeView,
    LiveView,
    code_view_from_dossier,
    code_view_from_git,
    evaluate_workflow,
)
from gtaf_factory.orchestrator.self_improve.live.runtime import GitReader, LocalRuntime
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext
from tests.orchestrator.self_improve.fakes import REQUEST, CannedLLM, db, seed_workflow

__all__ = ["db"]  # the fixture is used by name


def _settings(**overrides) -> SelfImproveSettings:
    values = {"self_improve_enabled": True, "self_improve_pass_threshold": 85}
    values.update(overrides)
    return SelfImproveSettings(**values)


# ----- dossier -------------------------------------------------------------------------------


def test_dossier_collects_every_stage_and_groups_attempts(db) -> None:
    wf = seed_workflow(db)
    d = build_dossier(db, wf.workflow_id)
    assert d.raw_statement == REQUEST
    assert d.final_state == "AWAITING_HUMAN_REVIEW"
    assert d.reached_mr
    assert [a.iteration for a in d.attempts] == [1, 2]
    first, latest = d.attempts
    assert first.engineering and first.engineering["status"] == "FAILED"
    assert first.ci and first.ci["status"] == "failed"
    assert first.review is None
    assert latest.review and latest.review["decision"] == "pass"
    assert "ThemeToggle.jsx" in latest.patch
    assert d.head_sha == "b" * 40 and d.base_sha == "a" * 40
    assert d.changed_files == ["src/Header.jsx", "src/ThemeToggle.jsx"]
    assert [ac for ac, _ in d.acceptance_criteria] == ["S1.AC1", "S1.AC2"]
    assert d.requirement_ids == {"R1", "R2"}
    assert any("REVIEW_RUNNING -> REVIEW_PASSED" in line for line in d.timeline)
    assert any("RETRY" in line and "provider timeout" in line for line in d.timeline)
    assert d.merge_request and d.merge_request["mr_iid"] == 7


def test_render_shows_coverage_failures_and_shortens_old_attempts(db) -> None:
    wf = seed_workflow(db)
    d = build_dossier(db, wf.workflow_id)
    text = render_dossier(d)
    assert "R2: [out_of_scope] Remember the choice across visits" in text
    assert "S1.AC1: A toggle in the header switches the theme" in text
    assert "ReferenceError: ThemeToggle is not defined" in text  # failing CI is kept
    assert "Iteration 2: engineering SUCCEEDED" in text
    tiny = render_dossier(d, budget_chars=10)
    assert "Iteration 2: engineering SUCCEEDED" in tiny  # the latest attempt is always kept


def test_the_judge_sees_the_attached_files_and_is_told_when_it_sees_only_a_part(db) -> None:
    wf = seed_workflow(db)
    assert "Files attached" not in render_dossier(build_dossier(db, wf.workflow_id))
    spec = PreparedAttachment(
        "spec.md",
        AttachmentKind.TEXT,
        AttachmentPurpose.REFERENCE,
        "text/markdown",
        ("Keep the toggle in the header. " * 400).encode(),
    )
    AttachmentService(db).add(wf.workflow_id, [spec])
    dossier = build_dossier(db, wf.workflow_id)

    whole = render_dossier(dossier)
    assert "## Files attached to the request (part of what was asked" in whole
    assert "### spec.md (reference, text)" in whole and "is not shown here" not in whole
    part = render_dossier(dossier, budget_chars=6_000)
    assert "do not call something added scope only because you cannot find it" in part


def test_combined_patch_keeps_attempt_order(db) -> None:
    wf = seed_workflow(db)
    patch = build_dossier(db, wf.workflow_id).combined_patch()
    assert patch.index("# iteration 1") < patch.index("# iteration 2")


# ----- code view from git --------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "HOME": str(cwd),
            "PATH": "/usr/bin:/bin",
        },
    )
    return out.stdout.strip()


def test_code_view_from_git_numbers_changed_files_and_lists_deleted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src" / "Header.jsx").write_text("export const Header = () => null;\n")
    (repo / "src" / "old.js").write_text("gone\n")
    (repo / "src" / "theme.css").write_text(".dark {}\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "src" / "Header.jsx").write_text(
        "import T from './ThemeToggle';\nexport const H = T;\n"
    )
    (repo / "src" / "ThemeToggle.jsx").write_text("export default function T() {}\n")
    (repo / "src" / "old.js").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "head")
    head = _git(repo, "rev-parse", "HEAD")

    view = code_view_from_git(GitReader(LocalRuntime(), str(repo)), base, head, "dark theme")
    assert "src/Header.jsx [CHANGED] [COMPLETE: lines 1-2]" in view.excerpts
    assert "src/ThemeToggle.jsx [CHANGED]" in view.excerpts
    assert "src/theme.css [RELATED CONTEXT]" in view.excerpts
    assert view.deleted_files == {"src/old.js"}
    assert view.path_exists("src/ThemeToggle.jsx") and not view.path_exists("src/nope.js")
    assert "+import T from './ThemeToggle';" in view.diff_text


# ----- the v2 judge --------------------------------------------------------------------------


def _answer(**overrides) -> str:
    payload = {
        "score": 92,
        "summary": "The toggle works but the choice is not remembered; PM dropped it.",
        "requirements": [
            {
                "requirement_id": "REQ-1",
                "requirement": "A header toggle switches the theme",
                "status": "pass",
                "evidence": "src/ThemeToggle.jsx line 1; live S1.AC1/step2",
                "cited_files": ["src/ThemeToggle.jsx"],
                "stage_blame": None,
                "evidence_refs": ["S1.AC1/step2"],
            },
            {
                "requirement_id": "REQ-2",
                "requirement": "Remember the choice across visits",
                "status": "fail",
                "evidence": "No storage code; PM marked R2 out of scope.",
                "cited_files": ["src/Imaginary.jsx"],
                "stage_blame": "pm",
                "evidence_refs": ["made-up-ref"],
            },
        ],
        "findings": [
            {
                "summary": "Theme choice is lost on reload",
                "severity": "critical",
                "details": "Nothing stores the theme; the request asked to remember it.",
                "path": "src/ThemeToggle.jsx",
                "line": 1,
                "stage": "pm",
                "evidence_refs": ["S1.AC1/step2"],
            },
            {
                "summary": "Invented file problem",
                "severity": "important",
                "details": "This path does not exist anywhere.",
                "path": "src/Ghost.jsx",
                "line": 3,
                "stage": "engineer",
            },
        ],
        "stage_scores": [
            {"stage": "pm", "score": 2, "rationale": "Dropped the persistence requirement."},
            {"stage": "ci", "score": 8, "rationale": "Caught the missing import in round 1."},
            {"stage": "bogus", "score": 5, "rationale": "not a stage"},
        ],
    }
    payload.update(overrides)
    return json.dumps(payload)


def _code() -> CodeView:
    return CodeView(
        diff_text="diff --git a/src/ThemeToggle.jsx b/src/ThemeToggle.jsx\n+x\n",
        excerpts="=== src/ThemeToggle.jsx [CHANGED] [COMPLETE: lines 1-1] ===\n   1: x",
        line_counts={"src/ThemeToggle.jsx": 1},
        known_files=frozenset({"src/ThemeToggle.jsx", "src/Header.jsx"}),
        base_sha="a" * 40,
        head_sha="b" * 40,
    )


def test_judge_grounds_blame_refs_and_caps_the_score(db) -> None:
    wf = seed_workflow(db)
    dossier = build_dossier(db, wf.workflow_id)
    llm = CannedLLM(["not json at all", _answer()])
    live = LiveView(
        status="run_live",
        text="S1.AC1/step2 click toggle: ok",
        refs=frozenset({"S1.AC1/step2"}),
        images=("data:image/png;base64,AAAA",),
        screenshots=("c1-after.png",),
        evidence_dir="/tmp/evidence",
        local_repo_path="/demo/repo",
    )
    out = evaluate_workflow(
        db,
        dossier=dossier,
        code=_code(),
        live=live,
        evaluator_agent=EvaluatorAgent(llm, prompt_version="evaluator-v2"),
        si_settings=_settings(),
    )
    c = out.content
    assert c["schema_version"] == "evaluation-report/2"
    assert out.score <= 75 and not out.meets_bar  # failed requirement + critical finding
    req2 = c["requirements"][1]
    assert req2["stage_blame"] == "pm"
    assert req2["cited_files"] == [] and req2["evidence_refs"] == []
    assert c["requirements"][0]["stage_blame"] is None  # passed: no blame
    assert [f["summary"] for f in c["findings"]] == ["Theme choice is lost on reload"]
    assert c["findings"][0]["stage"] == "pm"
    assert {s["stage"] for s in c["stage_scores"]} == {"pm", "validation"}
    assert c["unverified_claims_stripped"] >= 3
    assert c["live_status"] == "run_live" and c["screenshots"] == ["c1-after.png"]
    assert c["cost_usd"] == 0.02  # two judge calls
    # The images reach the model with the request.
    user_message = llm.calls[-1][1]
    assert user_message.images == ("data:image/png;base64,AAAA",)
    assert "S1.AC1: A toggle in the header switches the theme" in user_message.content
    # Stored and valid.
    stored = ArtefactService(db).get_latest_version(out.artefact_id)
    assert stored.type is ArtefactType.EVALUATION_REPORT
    result = ArtefactValidator().validate(
        ArtefactType.EVALUATION_REPORT,
        stored.content,
        ValidationContext(artefact_repository=ArtefactService(db)),
    )
    assert result.valid, result.errors


def test_a_failed_workflow_is_judged_from_the_dossier_only(db) -> None:
    wf = seed_workflow(db, final_state=WorkflowState.FAILED)
    dossier = build_dossier(db, wf.workflow_id)
    code = code_view_from_dossier(dossier)
    llm = CannedLLM([_answer(findings=[], requirements=[], score=40)])
    out = evaluate_workflow(
        db,
        dossier=dossier,
        code=code,
        live=None,
        evaluator_agent=EvaluatorAgent(llm, prompt_version="evaluator-v2"),
        si_settings=_settings(),
    )
    assert out.content["live_status"] == "not_run_live"
    assert out.content["workflow_final_state"] == "FAILED"
    assert "NOT RUN LIVE" in llm.calls[0][1].content
    assert "# iteration 2" in llm.calls[0][1].content  # stored patches stand in for the diff


def test_a_build_failure_can_never_pass(db) -> None:
    wf = seed_workflow(db)
    dossier = build_dossier(db, wf.workflow_id)
    llm = CannedLLM([_answer(findings=[], requirements=[], score=99)])
    out = evaluate_workflow(
        db,
        dossier=dossier,
        code=_code(),
        live=LiveView(status="build_failed", text="npm run build failed"),
        evaluator_agent=EvaluatorAgent(llm, prompt_version="evaluator-v2"),
        si_settings=_settings(),
    )
    assert not out.meets_bar and out.score <= 55


def test_the_budget_stops_the_judge_before_the_call(db) -> None:
    wf = seed_workflow(db)
    dossier = build_dossier(db, wf.workflow_id)
    budget = CostBudget(limit_usd=0.5)
    budget.add(0.6)
    llm = CannedLLM([_answer()])
    try:
        evaluate_workflow(
            db,
            dossier=dossier,
            code=_code(),
            budget=budget,
            evaluator_agent=EvaluatorAgent(llm, prompt_version="evaluator-v2"),
            si_settings=_settings(),
        )
    except BudgetExceeded as exc:
        assert "cap" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected BudgetExceeded")
    assert llm.calls == []
