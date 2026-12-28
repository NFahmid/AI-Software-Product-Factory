"""The demo sweeper's selection rules (pure; no GitLab, no network)."""

from __future__ import annotations

import re

from tests.e2e.helpers.sweep_demo_artifacts import select

KEEP = re.compile("left-open")


def mr(iid: int, source: str, *, state: str = "opened", draft: bool = True) -> dict:
    return {
        "iid": iid,
        "title": f"Draft: {source}",
        "source_branch": source,
        "state": state,
        "draft": draft,
    }


def test_only_factory_named_branches_are_candidates() -> None:
    branches, mrs = select(
        ["main", "dev", "feature/x", "ai-factory/US-10101-reschedule-a-session", "ai-factory/x"],
        [],
        exclude=KEEP,
    )

    assert branches == ["ai-factory/US-10101-reschedule-a-session"]
    assert mrs == []


def test_open_draft_mrs_are_closed_and_their_branches_deleted() -> None:
    name = "ai-factory/US-101-reschedule"

    branches, mrs = select([name], [mr(7, name)], exclude=KEEP)

    assert branches == [name]
    assert [m["iid"] for m in mrs] == [7]


def test_a_branch_with_a_ready_or_merged_mr_is_never_touched() -> None:
    ready, merged = "ai-factory/US-102-ready", "ai-factory/US-103-merged"

    branches, mrs = select(
        [ready, merged],
        [mr(1, ready, draft=False), mr(2, merged, state="merged")],
        exclude=KEEP,
    )

    assert branches == [] and mrs == []


def test_excluded_branches_are_kept() -> None:
    kept = "ai-factory/US-707562-demo-run-left-open"

    branches, mrs = select([kept], [mr(3, kept)], exclude=KEEP)

    assert branches == [] and mrs == []
