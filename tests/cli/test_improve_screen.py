"""``/improve``: dismissing a waiting finding, and leaving the screen without doing anything."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.cli import self_improve_ui
from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.self_improve_finding import SelfImproveFinding


class Scripted:
    """Answers menus and yes/no questions from lists; a menu answer may be a position."""

    interactive = True

    def __init__(self, picks: list, confirms: list[bool] | None = None) -> None:
        self.picks = list(picks)
        self.confirms = list(confirms or [])
        self.menus: list[tuple[str, list[str], int]] = []

    def select(self, title, options, *, default=0, footer=True):  # type: ignore[no-untyped-def]
        self.menus.append((title, [o.key for o in options], default))
        pick = self.picks.pop(0)
        return options[pick].key if isinstance(pick, int) else pick

    def confirm(self, message, *, default=False):  # type: ignore[no-untyped-def]
        assert default is False
        return self.confirms.pop(0)


@pytest.fixture()
def waiting(db: Session, monkeypatch) -> list[SelfImproveFinding]:
    """Exactly two waiting findings; the model must never be called."""

    def never(*_a, **_k):  # type: ignore[no-untyped-def]
        raise AssertionError("no proposal was asked for")

    monkeypatch.setattr(self_improve_ui, "diagnose_failed_evaluation", never)
    for row in db.scalars(select(SelfImproveFinding)).all():
        db.delete(row)
    workflow = Workflow(name="x", created_by="t")
    db.add(workflow)
    db.flush()
    rows = [
        SelfImproveFinding(
            workflow_id=workflow.workflow_id,
            evaluation_artefact_id=uuid.uuid4(),
            repository="acme/zzzzq",
            root_cause_category="c",
            blamed_stage=stage,
            fix_tier="prompt",
            severity="important",
            headline=f"{stage} headline",
            details={"root_cause_analysis": f"{stage} analysis"},
            status="QUEUED",
        )
        for stage in ("engineer", "reviewer")
    ]
    db.add_all(rows)
    db.commit()
    return rows


def _statuses(db: Session) -> list[str]:
    return sorted(r.status for r in db.scalars(select(SelfImproveFinding)).all())


def test_one_finding_is_dismissed_after_a_yes(make_ctx, db, terminal, waiting) -> None:
    prompter = Scripted(["dismiss", 0, "back"], [True])
    self_improve_ui.show_improve_queue(make_ctx(prompter=prompter))

    assert _statuses(db) == ["DISMISSED", "QUEUED"]
    assert "Finding dismissed." in terminal.output and "analysis" in terminal.output
    # The list is shown again with what is left.
    assert [m[0] for m in prompter.menus] == [
        "What next?",
        "Dismiss which finding?",
        "What next?",
    ]


@pytest.mark.parametrize(
    ("picks", "confirms"),
    [
        (["back"], []),
        (["/help"], []),  # a typed command is never a decision
        (["dismiss", "back", "back"], []),
        (["dismiss", "/quit", "back"], []),
        (["dismiss", 0, "back"], [False]),
    ],
)
def test_leaving_or_saying_no_keeps_every_finding(make_ctx, db, waiting, picks, confirms) -> None:
    prompter = Scripted(picks, confirms)
    self_improve_ui.show_improve_queue(make_ctx(prompter=prompter))

    assert _statuses(db) == ["QUEUED", "QUEUED"]
    assert prompter.menus[0][2] == 2  # pressing Enter at the menu means "Back"
    assert not prompter.picks and not prompter.confirms


def test_dismissing_the_last_findings_ends_the_screen(make_ctx, db, terminal, waiting) -> None:
    prompter = Scripted(["dismiss", 0, "dismiss", 0], [True, True])
    self_improve_ui.show_improve_queue(make_ctx(prompter=prompter))

    assert _statuses(db) == ["DISMISSED", "DISMISSED"]
    assert "No queued self-improvement findings." in terminal.output
