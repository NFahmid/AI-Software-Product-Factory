"""Which waiting findings a decision settles. Fake models; DB tests use a throwaway database."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.meta_diagnostician import MetaDiagnosticianAgent
from gtaf_factory.database.models.self_improve_finding import SelfImproveFinding
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.self_improve import diagnose as diagnose_module
from gtaf_factory.orchestrator.self_improve.diagnose import (
    DiagnosisOutcome,
    diagnose_failed_evaluation,
    dismiss_finding,
    findings_settled_by,
    mark_findings_decided,
)
from gtaf_factory.orchestrator.self_improve.dossier import build_dossier
from gtaf_factory.orchestrator.self_improve.judge import evaluate_workflow
from tests.orchestrator.self_improve.fakes import CannedLLM, db, seed_workflow
from tests.orchestrator.self_improve.test_dossier_and_judge import _answer, _code, _settings

__all__ = ["db"]

PROPOSAL = {
    "root_cause_category": "dropped-behaviour",
    "blamed_stage": "engineer",
    "fix_tier": "prompt",
    "severity": "important",
    "headline": "Coding stage drops requested behaviour",
    "root_cause_analysis": "The coding stage skipped a behaviour the plan asked for.",
    "proposed_fix_spec": "Tell the coding stage to cover every planned behaviour.",
    "test_plan": "Check the new instruction is in the prompt.",
    "target_files": [
        {"path": "gtaf_factory/prompts/engineer/v99.py", "action": "create",
         "rationale": "new prompt version"},
        {"path": "tests/prompts/test_engineer_v99.py", "action": "create",
         "rationale": "covers the instruction"},
    ],
}  # fmt: skip


def _finding(db: Session, workflow_id: uuid.UUID, evaluation_id: uuid.UUID, stage: str):
    row = SelfImproveFinding(
        workflow_id=workflow_id,
        evaluation_artefact_id=evaluation_id,
        repository="acme/zzzzq",
        root_cause_category=f"{stage}-problem",
        blamed_stage=stage,
        fix_tier="prompt",
        severity="important",
        headline=f"A waiting {stage} finding",
        details={"root_cause_analysis": "why", "proposed_fix_spec": "what"},
        status="QUEUED",
    )
    db.add(row)
    db.flush()
    return row


@pytest.fixture()
def diagnosed(db: Session, monkeypatch):
    """Two waiting findings (engineer, reviewer), then one proposal blaming the engineer."""
    monkeypatch.setattr(diagnose_module, "build_sonnet_provider", lambda *a, **k: None)
    wf = seed_workflow(db)
    evaluation = evaluate_workflow(
        db,
        dossier=build_dossier(db, wf.workflow_id),
        code=_code(),
        live=None,
        evaluator_agent=_judge(),
        si_settings=_settings(),
    )
    engineer = _finding(db, wf.workflow_id, evaluation.artefact_id, "engineer")
    reviewer = _finding(db, wf.workflow_id, evaluation.artefact_id, "reviewer")
    db.commit()
    outcome: DiagnosisOutcome = diagnose_failed_evaluation(
        db,
        workflow_id=wf.workflow_id,
        repository_name="acme/zzzzq",
        diagnostician_agent=MetaDiagnosticianAgent(CannedLLM([json.dumps(PROPOSAL)])),
        si_settings=_settings(),
    )
    own = db.get(SelfImproveFinding, outcome.finding_id)
    # Arrived after the proposal was written, so the proposal cannot have covered it.
    later = _finding(db, wf.workflow_id, evaluation.artefact_id, "engineer")
    db.commit()
    return outcome, engineer, reviewer, own, later


def _judge():
    from gtaf_factory.agents.evaluator import EvaluatorAgent

    return EvaluatorAgent(CannedLLM([_answer()]), prompt_version="evaluator-v2")


def test_a_proposal_records_the_findings_it_was_written_from(db, diagnosed) -> None:
    outcome, engineer, reviewer, own, later = diagnosed
    stored = ArtefactService(db).get_latest_version(outcome.proposal_artefact_id).content
    seen = set(stored["source_finding_ids"])
    assert {str(engineer.finding_id), str(reviewer.finding_id)} <= seen
    assert str(own.finding_id) not in seen and str(later.finding_id) not in seen


def test_applying_a_fix_leaves_unrelated_findings_waiting(db, diagnosed) -> None:
    outcome, engineer, reviewer, own, later = diagnosed
    settled = {r.finding_id for r in findings_settled_by(db, outcome.proposal_artefact_id)}
    assert settled == {engineer.finding_id, own.finding_id}

    mark_findings_decided(
        db,
        proposal_artefact_id=outcome.proposal_artefact_id,
        status="APPLIED",
        mr_url="https://gitlab.example.invalid/mr/1",
    )

    assert engineer.status == own.status == "APPLIED"
    assert engineer.mr_url == own.mr_url == "https://gitlab.example.invalid/mr/1"
    assert reviewer.status == later.status == "QUEUED"  # other stage / not covered
    assert reviewer.mr_url is None and reviewer.decided_at is None


def test_a_finding_dismissed_meanwhile_stays_dismissed(db, diagnosed) -> None:
    outcome, engineer, *_ = diagnosed
    assert dismiss_finding(db, engineer.finding_id)
    mark_findings_decided(db, proposal_artefact_id=outcome.proposal_artefact_id, status="APPLIED")
    assert engineer.status == "DISMISSED"


def test_dismissing_a_proposal_touches_only_its_own_finding(db, diagnosed) -> None:
    outcome, engineer, reviewer, own, later = diagnosed
    mark_findings_decided(db, proposal_artefact_id=outcome.proposal_artefact_id, status="DISMISSED")
    assert own.status == "DISMISSED"
    assert engineer.status == reviewer.status == later.status == "QUEUED"


def test_an_older_proposal_without_the_record_settles_only_its_own(db, diagnosed) -> None:
    outcome, engineer, reviewer, own, later = diagnosed
    artefact = ArtefactService(db).get_latest_version(outcome.proposal_artefact_id)
    artefact.content = {k: v for k, v in artefact.content.items() if k != "source_finding_ids"}
    db.commit()
    mark_findings_decided(db, proposal_artefact_id=outcome.proposal_artefact_id, status="APPLIED")
    assert own.status == "APPLIED"
    assert engineer.status == reviewer.status == later.status == "QUEUED"


def test_only_a_waiting_finding_can_be_dismissed(db, diagnosed) -> None:
    _, engineer, *_ = diagnosed
    assert dismiss_finding(db, engineer.finding_id)
    assert engineer.status == "DISMISSED" and engineer.decided_at is not None
    assert not dismiss_finding(db, engineer.finding_id)
    assert not dismiss_finding(db, uuid.uuid4())
