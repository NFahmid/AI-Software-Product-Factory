"""How often people agree with the post-workflow judge, and whether automatic proposals may run.

Each verdict on an evaluation is ``agree`` (1), ``partly`` (0.5) or ``disagree`` (0). Over the
latest verdicts, when there are enough of them and agreement is low, the judge is not trusted to
trigger proposals on its own: findings are still queued, and proposals are made only when a person
asks (``/improve``), until agreement recovers.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.self_improve_job import SelfImproveVerdict

VERDICTS = {"agree": 1.0, "partly": 0.5, "disagree": 0.0}
WINDOW = 20
MIN_VERDICTS = 8
MIN_AGREEMENT = 0.7


@dataclass(frozen=True)
class Agreement:
    rate: float | None  # None: no verdicts yet
    count: int

    @property
    def trusted(self) -> bool:
        """False only when enough verdicts show the judge is often wrong."""
        return self.rate is None or self.count < MIN_VERDICTS or self.rate >= MIN_AGREEMENT

    def describe(self) -> str:
        if self.rate is None:
            return "no verdicts on the judge yet"
        text = f"you agreed with the judge {self.rate:.0%} of the time ({self.count} verdicts)"
        if not self.trusted:
            text += f"; below {MIN_AGREEMENT:.0%}, so automatic proposals are paused"
        return text


def record_verdict(
    db: Session,
    *,
    workflow_id: uuid.UUID,
    evaluation_artefact_id: uuid.UUID,
    actor: str,
    verdict: str,
    note: str = "",
    overrides: dict[str, str] | None = None,
) -> SelfImproveVerdict:
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {', '.join(VERDICTS)}")
    row = SelfImproveVerdict(
        workflow_id=workflow_id,
        evaluation_artefact_id=evaluation_artefact_id,
        actor=actor[:200],
        verdict=verdict,
        note=note[:4000],
        overrides=dict(overrides or {}),
    )
    db.add(row)
    db.commit()
    return row


def agreement(db: Session, *, window: int = WINDOW) -> Agreement:
    rows = db.scalars(
        select(SelfImproveVerdict).order_by(SelfImproveVerdict.created_at.desc()).limit(window)
    ).all()
    if not rows:
        return Agreement(None, 0)
    return Agreement(sum(VERDICTS.get(r.verdict, 0.0) for r in rows) / len(rows), len(rows))


def verdict_for(db: Session, evaluation_artefact_id: uuid.UUID) -> SelfImproveVerdict | None:
    return db.scalar(
        select(SelfImproveVerdict)
        .where(SelfImproveVerdict.evaluation_artefact_id == evaluation_artefact_id)
        .order_by(SelfImproveVerdict.created_at.desc())
    )
