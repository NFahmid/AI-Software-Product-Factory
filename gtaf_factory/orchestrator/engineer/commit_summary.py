"""The commit subject of an engineering run.

Every iteration used to commit with the story title (``US-001: <title>``), so a merge request's
history was three identical subjects and nothing said what a correction changed (audit of
six Flutter merge requests). Iteration 1 still uses the title; a correction names what it answers:

    US-014: address B1, B2, AC3 (iteration 2)
    US-014: fix CI failures: test (iteration 2)

The ids come from the feedback the Engineer was given (``CodingTask.previous_review_feedback``,
rendered by ``gtaf_factory.agents.engineer.context.feedback``), so the subject states what the run was asked to
do, not what it claims to have done. ``gtaf_factory.integrations.gitlab.service.build_commit_message`` adds the
story id and sanitises the line.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_ITEM_RE = re.compile(r"^\[(?P<kind>[a-z_]+)\]\s+(?P<first>\S+)")
# Review ids are short codes such as B1, G2, S1, AC3; anything else is not quoted.
_ID_RE = re.compile(r"^[A-Z]{1,4}\d{1,3}$")
_CHECK_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
_REVIEW_KINDS = frozenset({"criterion", "blocking", "test_gap", "security", "non_blocking"})
MAX_IDS = 6
MAX_CHECKS = 3


def _unique(values: Iterable[str]) -> list[str]:
    seen: dict[str, None] = {}
    for value in values:
        seen.setdefault(value, None)
    return list(seen)


def commit_summary(story_title: str, iteration: int, feedback: Iterable[str]) -> str:
    """The summary line (without the story id) for this run's commit."""
    if iteration <= 1:
        return story_title
    ids: list[str] = []
    checks: list[str] = []
    for item in feedback:
        match = _ITEM_RE.match(item.strip())
        if match is None:
            continue
        first = match["first"].rstrip(":,")
        if match["kind"] == "ci_check":
            check = first.strip("'\"")
            if _CHECK_RE.match(check):
                checks.append(check)
        elif match["kind"] in _REVIEW_KINDS and _ID_RE.match(first):
            ids.append(first)
    parts: list[str] = []
    if ids:
        unique = _unique(ids)
        more = f" +{len(unique) - MAX_IDS}" if len(unique) > MAX_IDS else ""
        parts.append("address " + ", ".join(unique[:MAX_IDS]) + more)
    if checks:
        parts.append("fix CI failures: " + ", ".join(_unique(checks)[:MAX_CHECKS]))
    what = "; ".join(parts) if parts else "address review feedback"
    return f"{what} (iteration {iteration})"
