"""Search/replace patches, the replay gate before a factory MR, and judge calibration.

Fake models and a fake publisher (no GitLab, no push); DB tests use a throwaway database.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactStatus, ArtefactType
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.self_improve import patcher as patcher_module
from gtaf_factory.orchestrator.self_improve.calibration import agreement, record_verdict
from gtaf_factory.orchestrator.self_improve.config import SelfImproveSettings
from gtaf_factory.orchestrator.self_improve.diagnose import compute_hybrid_trigger
from gtaf_factory.orchestrator.self_improve.patcher import (
    FactoryPatchError,
    FixNotVerified,
    _file_map_from_answer,
    apply_search_replace,
    execute_approved_improvement,
)
from gtaf_factory.orchestrator.self_improve.path_guard import ProtectedFactoryPathError
from gtaf_factory.orchestrator.self_improve.publisher import PublishedImprovementMR
from gtaf_factory.orchestrator.self_improve.replay.verify import FixVerification
from tests.orchestrator.self_improve.fakes import CannedLLM, db, seed_workflow

__all__ = ["db"]


# ----- search/replace ------------------------------------------------------------------------


def test_search_replace_needs_one_exact_match() -> None:
    text = "a = 1\nb = 2\na = 1\n"
    assert apply_search_replace("x = 1\n", [("x = 1", "x = 2")], path="f.py") == "x = 2\n"
    with pytest.raises(FactoryPatchError, match="occurs 2 times"):
        apply_search_replace(text, [("a = 1", "a = 3")], path="f.py")
    with pytest.raises(FactoryPatchError, match="does not occur"):
        apply_search_replace(text, [("zzz", "y")], path="f.py")
    # Edits apply in order: the second sees the first's result.
    assert apply_search_replace("p\n", [("p", "q"), ("q", "r")], path="f.py") == "r\n"


def _clone(root: Path) -> Path:
    pkg = root / "gtaf_factory" / "prompts" / "pm"
    pkg.mkdir(parents=True)
    (root / "gtaf_factory" / "__init__.py").write_text("")
    (root / "gtaf_factory" / "prompts" / "__init__.py").write_text("")
    (pkg / "v1.py").write_text('_SYSTEM_PROMPT = "You are the PM."\n')
    (pkg / "__init__.py").write_text(
        "from gtaf_factory.prompts.pm import v1\n"
        "CURRENT_PROMPT_VERSION = 'pm-v1'\n"
        "_VERSIONS = {'pm-v1': lambda: v1._SYSTEM_PROMPT}\n"
        "def render_system_prompt(version=CURRENT_PROMPT_VERSION):\n"
        "    return _VERSIONS[version]()\n"
    )
    (root / "tests").mkdir()
    return root


PATCH_ANSWER = {
    "branch_slug": "pm-keep-persistence",
    "commit_title": "feat(pm): keep persistence requirements in stories",
    "why": "Stories dropped persistence asks.",
    "what": "- new PM prompt version\n- test",
    "impact": "Fewer dropped requirements.",
    "edits": [
        {
            "path": "gtaf_factory/prompts/pm/__init__.py",
            "search": "CURRENT_PROMPT_VERSION = 'pm-v1'\n_VERSIONS = {'pm-v1': lambda: v1._SYSTEM_PROMPT}",
            "replace": "from gtaf_factory.prompts.pm import v2\nCURRENT_PROMPT_VERSION = 'pm-v2'\n"
            "_VERSIONS = {'pm-v1': lambda: v1._SYSTEM_PROMPT, 'pm-v2': lambda: v2._SYSTEM_PROMPT}",
        }
    ],
    "new_files": [
        {
            "path": "gtaf_factory/prompts/pm/v2.py",
            "content": '_SYSTEM_PROMPT = "You are the PM. Keep every persistence requirement."\n',
        },
        {"path": "tests/prompts/test_pm_v2.py", "content": "def test_ok():\n    assert True\n"},
    ],
}


def test_answer_to_files_applies_edits_and_refuses_rewrites(tmp_path: Path) -> None:
    clone = _clone(tmp_path / "c")
    files = _file_map_from_answer(clone, PATCH_ANSWER)
    assert "CURRENT_PROMPT_VERSION = 'pm-v2'" in files["gtaf_factory/prompts/pm/__init__.py"]
    assert files["tests/prompts/test_pm_v2.py"].endswith("\n")
    rewrite = {"new_files": [{"path": "gtaf_factory/prompts/pm/__init__.py", "content": "x"}]}
    with pytest.raises(FactoryPatchError, match="already exists"):
        _file_map_from_answer(clone, rewrite)
    missing = {"edits": [{"path": "gtaf_factory/prompts/pm/v9.py", "search": "a", "replace": "b"}]}
    with pytest.raises(FactoryPatchError, match="does not exist"):
        _file_map_from_answer(clone, missing)
    with pytest.raises(ProtectedFactoryPathError):  # outside the allow-list
        _file_map_from_answer(
            clone, {"new_files": [{"path": "gtaf_factory/sandbox/x.py", "content": "x"}]}
        )


# ----- the replay gate -----------------------------------------------------------------------


class FakePublisher:
    def __init__(self, clone: Path) -> None:
        self.clone = clone
        self.prepared = None

    def list_open_self_improve_mrs(self) -> list:
        return []

    def clone_and_publish(self, build):
        self.prepared = build(self.clone)
        return PublishedImprovementMR(
            project_path="group/factory",
            target_branch="development",
            source_branch="improve/pm-keep-persistence",
            commit_sha="c" * 40,
            mr_iid=5,
            mr_url="https://gitlab.example.invalid/group/factory/-/merge_requests/5",
            changed_files=tuple(self.prepared.files),
            verification_summary=self.prepared.verification_summary,
        )


def _proposal(db: Session, workflow_id: uuid.UUID) -> uuid.UUID:
    art = ArtefactService(db).create(
        workflow_id,
        ArtefactType.IMPROVEMENT_PROPOSAL,
        {
            "headline": "PM drops persistence",
            "blamed_stage": "pm",
            "fix_tier": "prompt",
            "root_cause_category": "dropped-requirement",
            "root_cause_analysis": "The PM marked persistence out of scope.",
            "proposed_fix_spec": "Tell the PM to keep persistence asks.",
            "source_workflow_ids": [str(workflow_id)],
            "target_files": [{"path": "gtaf_factory/prompts/pm/v2.py", "action": "create"}],
        },
        produced_by="tests",
        status=ArtefactStatus.PENDING_APPROVAL,
    )
    db.commit()
    return art.artefact_id


def _run(db, tmp_path, monkeypatch, verification: FixVerification, *, allow: bool):
    wf = seed_workflow(db)
    proposal_id = _proposal(db, wf.workflow_id)
    clone = _clone(tmp_path / "clone")
    seen: dict = {}

    def fake_verify(_sessions, **kwargs):
        seen.update(kwargs)
        return verification

    monkeypatch.setattr(patcher_module, "verify_prompt_fix", fake_verify)
    monkeypatch.setattr(
        patcher_module,
        "run_scoped_factory_checks",
        lambda *a, **k: (True, "ruff, mypy, pytest passed"),
    )
    monkeypatch.setattr(patcher_module, "mark_findings_decided", lambda *a, **k: None)
    publisher = FakePublisher(clone)
    asked: list[FixVerification] = []

    def on_unverified(v: FixVerification) -> bool:
        asked.append(v)
        return allow

    result = execute_approved_improvement(
        db,
        workflow_id=wf.workflow_id,
        proposal_artefact_id=proposal_id,
        repository_name="group/target",
        publisher=publisher,  # type: ignore[arg-type]
        llm=CannedLLM([json.dumps(PATCH_ANSWER)]),
        si_settings=SelfImproveSettings(self_improve_enabled=True),
        on_unverified=on_unverified,
        replay_llm=CannedLLM(["x"]),
        fix_judge_llm=CannedLLM(["x"]),
    )
    return result, publisher, seen, asked


def test_a_verified_prompt_fix_opens_the_mr_with_the_replay_table(
    db, tmp_path, monkeypatch
) -> None:
    verification = FixVerification("verified", "pm", "the changed prompt did better on 1 of 1")
    result, publisher, seen, asked = _run(db, tmp_path, monkeypatch, verification, allow=False)
    # The replay compared the clone's prompt before and after the patch.
    assert seen["baseline_prompt"] == "You are the PM."
    assert seen["candidate_prompt"] == "You are the PM. Keep every persistence requirement."
    assert seen["stage"] == "pm"
    assert asked == []
    assert "Replay check (pm): verified" in publisher.prepared.mr_description
    assert "(unverified)" not in publisher.prepared.mr_title
    assert result.run_artefact.content["replay_status"] == "verified"
    # The clone was left as it was (the publisher writes the files itself).
    assert not (publisher.clone / "gtaf_factory/prompts/pm/v2.py").exists()


def test_a_fix_that_is_not_better_is_blocked_by_default(db, tmp_path, monkeypatch) -> None:
    verification = FixVerification("not_better", "pm", "the changed prompt won 0, lost 1")
    with pytest.raises(FixNotVerified, match="no merge request was opened"):
        _run(db, tmp_path, monkeypatch, verification, allow=False)


def test_a_person_can_open_it_anyway_labelled_unverified(db, tmp_path, monkeypatch) -> None:
    verification = FixVerification("not_better", "pm", "the changed prompt won 0, lost 1")
    result, publisher, _seen, asked = _run(db, tmp_path, monkeypatch, verification, allow=True)
    assert asked == [verification]
    assert publisher.prepared.mr_title.endswith("(unverified)")
    assert publisher.prepared.mr_description.startswith("> **Unverified:**")
    assert result.run_artefact.content["unverified_override"] is True


# ----- calibration ---------------------------------------------------------------------------


def test_low_agreement_pauses_automatic_proposals(db: Session) -> None:
    wf = seed_workflow(db)
    db.commit()
    settings = SelfImproveSettings(self_improve_mode="every_run")
    assert agreement(db).rate is None
    decision = compute_hybrid_trigger(db, root_cause_category="x", severity="critical",
                                      si_settings=settings)  # fmt: skip
    assert decision.should_propose_now
    for _ in range(6):
        record_verdict(db, workflow_id=wf.workflow_id, evaluation_artefact_id=uuid.uuid4(),
                       actor="t", verdict="disagree")  # fmt: skip
    for _ in range(2):
        record_verdict(db, workflow_id=wf.workflow_id, evaluation_artefact_id=uuid.uuid4(),
                       actor="t", verdict="agree")  # fmt: skip
    calibration = agreement(db)
    assert calibration.count == 8 and calibration.rate == pytest.approx(0.25)
    assert not calibration.trusted
    decision = compute_hybrid_trigger(db, root_cause_category="x", severity="critical",
                                      si_settings=settings)  # fmt: skip
    assert not decision.should_propose_now
    assert "paused" in decision.reason and "/improve" in decision.reason


def test_a_bad_verdict_value_is_refused(db: Session) -> None:
    wf = seed_workflow(db)
    with pytest.raises(ValueError):
        record_verdict(db, workflow_id=wf.workflow_id, evaluation_artefact_id=uuid.uuid4(),
                       actor="t", verdict="maybe")  # fmt: skip
