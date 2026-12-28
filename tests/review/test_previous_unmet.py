"""Unmet criteria and blocking test gaps are re-checked in the next review round.

Only blocking issues used to be carried to the next review, so a criterion judged ``not_met`` in
round 1 could be marked met in round 2 without the reviewer saying what changed.
"""

from __future__ import annotations

from gtaf_factory.orchestrator.review.assembler import _previous_unmet
from tests.review.support import gap, met, not_met


def test_not_met_criteria_and_blocking_gaps_are_carried() -> None:
    content = {
        "criteria_results": [met(1), not_met(2), not_met(3)],
        "test_gaps": [gap("T1"), gap("T2", blocking=False)],
    }
    carried = _previous_unmet(content)
    assert [i.id for i in carried] == ["AC2", "AC3", "T1"]
    assert carried[0].description.startswith("criterion was not met:")
    assert carried[2].description.startswith("missing test (AC2):")
    assert all(i.status == "unknown" for i in carried)


def test_nothing_is_carried_from_a_clean_review() -> None:
    assert _previous_unmet({"criteria_results": [met(1)], "test_gaps": []}) == ()
    assert _previous_unmet({}) == ()
