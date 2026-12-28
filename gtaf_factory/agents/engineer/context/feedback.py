"""Select the review feedback the Engineer must address on iteration 2 and later.

Only the *latest* review counts. Of that review, only what the Engineer must act on is kept;
non-blocking findings are excluded unless the strategy asks for them. Earlier reviews and
earlier iterations are never included. Nothing of the Reviewer's reasoning (its summary, its
per-criterion evidence beyond a one-line reason) is passed on: only the structured findings.

Both review schema versions are read. A ``review/2`` (``schemas/review.py``) gives, in this order:
the acceptance criteria that are ``not_met``; the blocking issues (id, location, description,
suggested fix); the *blocking* test gaps (behaviour, test to add) and the *blocking* security
concerns (id, location, description, fix). A ``review/1`` (free-text lists) gives its blocking
issues, test gaps and security concerns as written. Every item is single-line and capped; the
suggested fix is kept when the description has to be shortened, and what did not fit is counted
and reported as ``[truncated: N more feedback items omitted]`` in the rendered section.

Behaviour when there is nothing to act on is an error, not an empty result: asking for
iteration 2+ with no review (or with a review that passed) means the caller's state is
wrong, and silently running the Engineer without feedback would hide that.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from gtaf_factory.agents.engineer.context.budget import ContextBudget, truncate_text
from gtaf_factory.agents.engineer.context.models import FeedbackItem, FeedbackKind, ReviewFeedback
from gtaf_factory.agents.engineer.context.strategy import DEFAULT_STRATEGY, ContextStrategy

_WHITESPACE = re.compile(r"\s+")


class FeedbackSelectionError(Exception):
    """Base class: the review state does not allow assembling a later iteration."""


class NoReviewFeedbackError(FeedbackSelectionError):
    """Iteration 2+ was requested but the workflow has no review artefact."""


class ReviewNotActionableError(FeedbackSelectionError):
    """The latest review did not ask for changes (it passed), so there is nothing to fix."""


@dataclass(frozen=True, slots=True)
class ReviewSource:
    """A review artefact version, as read from the artefact store."""

    artefact_id: str
    version: int
    content: Mapping[str, Any]
    created_at: datetime
    content_hash: str | None = None


def latest_review(reviews: Sequence[ReviewSource]) -> ReviewSource | None:
    """The most recently created review (ties: version, then review number, then id)."""
    return max(
        reviews,
        key=lambda r: (
            r.created_at,
            r.version,
            _sequence(r.content.get("review_id")),
            r.artefact_id,
        ),
        default=None,
    )


def _sequence(identifier: object) -> int:
    """Numeric part of ``REV-007`` (0 when absent), so ties never fall back to random ids."""
    match = re.search(r"(\d+)$", str(identifier or ""))
    return int(match.group(1)) if match else 0


def select_review_feedback(
    reviews: Sequence[ReviewSource],
    iteration: int,
    *,
    budget: ContextBudget | None = None,
    strategy: ContextStrategy = DEFAULT_STRATEGY,
    ci_failures: Sequence[str] = (),
    mr_round: bool = False,
) -> ReviewFeedback:
    """Feedback for ``iteration`` (empty for iteration 1; see the module docstring).

    ``mr_round``: the iteration answers review comments people left on the open Draft MR. The
    comments are rendered on their own; the latest review then judged the previous, accepted
    change, so a ``passed`` review is not an error here and is not passed on.
    """
    if iteration < 1:
        raise ValueError("iteration must be >= 1")
    if iteration == 1:
        return ReviewFeedback()
    budget = budget or ContextBudget()
    review = latest_review(reviews)
    if mr_round and review is not None and review.content.get("decision") == "passed":
        review = None
        if not ci_failures:
            return ReviewFeedback()
    if review is None and not ci_failures:
        raise NoReviewFeedbackError(
            f"iteration {iteration} requires a review artefact or CI failures, "
            "but the workflow has neither"
        )
    # Without a review the feedback is the CI failures alone: the previous iteration was stopped
    # by the CI gate before any review ran (callers pass no stale review in that case).
    content: Mapping[str, Any] = review.content if review is not None else {}
    if review is not None and content.get("decision") == "passed":
        raise ReviewNotActionableError(
            f"the latest review ({content.get('review_id')}) passed; "
            f"there is no feedback to address in iteration {iteration}"
        )

    if content.get("schema_version") == "review/2":
        groups = _groups_v2(content, strategy, budget.feedback_item_max_chars)
    else:
        groups = [
            ("blocking", _as_list(content.get("blocking_issues"))),
            ("test_gap", _as_list(content.get("test_gaps"))),
        ]
        if strategy.include_security_concerns:
            groups.append(("security", _as_list(content.get("security_concerns"))))
        if strategy.include_non_blocking_issues:
            groups.append(("non_blocking", _as_list(content.get("non_blocking_issues"))))
    groups.append(("ci_check", [str(c) for c in ci_failures]))

    items: list[FeedbackItem] = []
    omitted = 0
    used = 0
    for kind, raw_items in groups:
        cleaned = _clean(raw_items, budget.feedback_item_max_chars)
        omitted += max(0, len(cleaned) - budget.feedback_max_items_per_kind)
        for text in cleaned[: budget.feedback_max_items_per_kind]:
            item = FeedbackItem(kind=kind, text=text)
            if used + len(item.render()) + 1 > budget.feedback_max_chars:
                omitted += 1
                continue
            items.append(item)
            used += len(item.render()) + 1
    if review is None:
        return ReviewFeedback(items=items, omitted_items=omitted)
    review_id = content.get("review_id")
    reviewed = content.get("iteration")
    return ReviewFeedback(
        review_artefact_id=review.artefact_id,
        review_id=str(review_id) if review_id else None,
        review_version=review.version,
        review_decision=str(content["decision"]) if content.get("decision") else None,
        review_iteration=reviewed if isinstance(reviewed, int) else None,
        items=items,
        omitted_items=omitted,
    )


def ci_failures_from_artefact(content: Mapping[str, Any] | None) -> list[str]:
    """Unused placeholder, kept for compatibility: it always returns no failures.

    The CI feedback is built by ``gtaf_factory.validation_engine.review.ci_feedback_lines`` from the stored
    ``CI_RESULT`` and handed to ``select_review_feedback(ci_failures=...)`` by the orchestrator's
    ``EngineeringContextAssembler``. This package stays free of the artefact store and the
    validation engine, so it takes the failures as plain strings.
    """
    return []


def _groups_v2(
    content: Mapping[str, Any], strategy: ContextStrategy, max_chars: int
) -> list[tuple[FeedbackKind, Sequence[Any]]]:
    """The items of a ``review/2``, already worded; one entry per thing the Engineer must do."""
    unmet = [
        _fit(
            f"{r.get('criterion_id')} (acceptance criterion "
            f"{str(r.get('criterion_id', ''))[2:] or '?'}) is not met: ",
            str(r.get("evidence") or ""),
            "",
            max_chars,
        )
        for r in _as_list(content.get("criteria_results"))
        if isinstance(r, Mapping) and r.get("verdict") == "not_met"
    ]
    blocking = [_issue_text(i, max_chars) for i in _as_list(content.get("blocking_issues"))]
    gaps = [
        _gap_text(g, max_chars)
        for g in _as_list(content.get("test_gaps"))
        if isinstance(g, Mapping) and g.get("blocking") is True
    ]
    groups: list[tuple[FeedbackKind, Sequence[Any]]] = [
        ("criterion", unmet),
        ("blocking", blocking),
        ("test_gap", gaps),
    ]
    if strategy.include_security_concerns:
        groups.append(
            (
                "security",
                [
                    _issue_text(c, max_chars)
                    for c in _as_list(content.get("security_concerns"))
                    if isinstance(c, Mapping) and c.get("blocking") is True
                ],
            )
        )
    if strategy.include_non_blocking_issues:
        extra = [_issue_text(i, max_chars) for i in _as_list(content.get("non_blocking_issues"))]
        extra += [
            _gap_text(g, max_chars)
            for g in _as_list(content.get("test_gaps"))
            if isinstance(g, Mapping) and g.get("blocking") is not True
        ]
        extra += [
            _issue_text(c, max_chars)
            for c in _as_list(content.get("security_concerns"))
            if isinstance(c, Mapping) and c.get("blocking") is not True
        ]
        groups.append(("non_blocking", extra))
    return groups


def _gap_text(gap: Mapping[str, Any], max_chars: int) -> str:
    criterion = f" ({gap['criterion_id']})" if gap.get("criterion_id") else ""
    return _fit(
        f"{gap.get('id')}{criterion}: ",
        str(gap.get("behaviour") or ""),
        f"Test to add: {gap.get('suggested_test')}" if gap.get("suggested_test") else "",
        max_chars,
    )


def _issue_text(issue: Any, max_chars: int) -> str:
    """``B1 app.py:12: <description> Fix: <suggested fix>``; a plain string is kept as it is."""
    if not isinstance(issue, Mapping):
        return str(issue)
    where = f" {issue['location']}" if issue.get("location") else ""
    return _fit(
        f"{issue.get('id')}{where}: ",
        str(issue.get("description") or ""),
        f"Fix: {issue['suggested_fix']}" if issue.get("suggested_fix") else "",
        max_chars,
    )


_CUT = " [truncated]"


def _fit(head: str, body: str, tail: str, max_chars: int) -> str:
    """``head + body + tail`` on one line within ``max_chars``.

    When it does not fit the *body* is shortened (visibly, with ``[truncated]``) so the head (id
    and location) and the tail (the suggested fix) survive: the fix is what the Engineer acts on.
    A tail too long to keep next to a useful body is itself cut, last.
    """
    head, body, tail = (_WHITESPACE.sub(" ", part).strip() for part in (head, body, tail))
    head = f"{head} " if head else ""
    tail = f" {tail}" if tail else ""
    full = f"{head}{body}{tail}"
    if len(full) <= max_chars:
        return full
    room = max_chars - len(head) - len(tail) - len(_CUT)
    if room >= 40:
        return f"{head}{body[:room].rstrip()}{_CUT}{tail}"
    keep = max(0, max_chars - len(head) - 40 - len(_CUT))
    return f"{head}{body[:40].rstrip()}{_CUT}{tail[:keep].rstrip()}"[:max_chars]


def _as_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _clean(raw_items: Sequence[Any], max_chars: int) -> list[str]:
    """Short, single-line, de-duplicated items; long ones are cut with a visible marker."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in raw_items:
        text = _WHITESPACE.sub(" ", str(raw)).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        # The marker stays on the same line, so an item can never span lines.
        clipped = truncate_text(text, max_chars)[0]
        cleaned.append(clipped.replace("\n[truncated", " [truncated"))
    return cleaned
