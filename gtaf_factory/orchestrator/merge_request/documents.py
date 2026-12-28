"""The full review report as markdown, for the merge request description.

The design document is rendered by ``gtaf_factory.orchestrator.design.markdown``; this is its counterpart for
a stored ``REVIEW_REPORT`` artefact (``review/2``, or a ``review/1`` of plain strings). The text is
the reviewer's, so it is untrusted: the description generator passes it through
``gtaf_factory.orchestrator.merge_request.description.safe_document`` before it reaches GitLab. Every value is
collapsed to one line here so it cannot start a block of its own.
"""

from __future__ import annotations

from typing import Any


def _one(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


def _cell(value: Any) -> str:
    return _one(value).replace("|", "\\|")


def _label(value: Any) -> str:
    return _one(value).replace("_", " ")


def _issue_lines(items: list[Any]) -> list[str]:
    lines: list[str] = []
    for item in items:
        if isinstance(item, str):  # review/1
            lines.append(f"- {_one(item)}")
            continue
        if not isinstance(item, dict):
            continue
        tags = " / ".join(_label(item[k]) for k in ("severity", "category") if item.get(k))
        head = f"- **{_one(item.get('id', ''))}**" + (f" ({tags})" if tags else "")
        lines.append(f"{head}: {_one(item.get('description', ''))}")
        if item.get("location"):
            lines.append(f"  - Where: `{_one(item['location'])}`")
        if item.get("suggested_fix"):
            lines.append(f"  - Suggested fix: {_one(item['suggested_fix'])}")
    return lines


def render_review_markdown(content: dict[str, Any], version: int | None = None) -> str:
    """The review's decision, summary, criterion verdicts and findings, in a fixed order."""
    label = _one(content.get("review_id", "")) or "report"
    suffix = f" (v{version})" if version is not None else ""
    lines = [f"# Review {label}{suffix}", ""]
    decision = _label(content.get("decision", ""))
    lines.append(f"- Decision: {decision or 'n/a'}")
    if content.get("iteration") is not None:
        lines.append(f"- Engineering iteration reviewed: {_one(content['iteration'])}")
    independence = content.get("independence")
    if isinstance(independence, dict) and independence.get("reviewer_model"):
        reviewer = _one(independence["reviewer_model"])
        if independence.get("reviewer_provider"):
            reviewer += f" ({_one(independence['reviewer_provider'])})"
        lines.append(f"- Reviewed by: {reviewer}")
        if independence.get("same_model") is not None:
            same = "the same model" if independence["same_model"] else "a different model"
            lines.append(f"- Compared with the engineering model: {same}")
    lines += ["", "## Summary", "", _one(content.get("summary", "")) or "Not recorded.", ""]

    criteria = [c for c in content.get("criteria_results") or [] if isinstance(c, dict)]
    if criteria:
        lines += ["## Acceptance criteria", ""]
        lines += ["| Criterion | Verdict | Evidence | Where |", "| --- | --- | --- | --- |"]
        for c in criteria:
            refs = ", ".join(f"`{_cell(r)}`" for r in c.get("evidence_refs") or [])
            lines.append(
                f"| {_cell(c.get('criterion_id', ''))} | {_cell(_label(c.get('verdict', '')))} "
                f"| {_cell(c.get('evidence', ''))} | {refs} |"
            )
        lines.append("")

    for key, title in (
        ("blocking_issues", "Blocking issues"),
        ("non_blocking_issues", "Non-blocking issues"),
    ):
        lines += [f"## {title}", ""]
        found = _issue_lines(content.get(key) or [])
        lines += found or ["None."]
        lines.append("")

    gaps = [g for g in content.get("test_gaps") or []]
    lines += ["## Test gaps", ""]
    if not gaps:
        lines += ["None."]
    for gap in gaps:
        if isinstance(gap, str):
            lines.append(f"- {_one(gap)}")
        elif isinstance(gap, dict):
            blocking = " (blocking)" if gap.get("blocking") else ""
            lines.append(
                f"- **{_one(gap.get('id', ''))}**{blocking}: {_one(gap.get('behaviour', ''))}"
            )
            if gap.get("suggested_test"):
                lines.append(f"  - Suggested test: {_one(gap['suggested_test'])}")
    lines.append("")

    concerns = [s for s in content.get("security_concerns") or []]
    lines += ["## Security concerns", ""]
    if not concerns:
        lines += ["None."]
    for concern in concerns:
        if isinstance(concern, str):
            lines.append(f"- {_one(concern)}")
        elif isinstance(concern, dict):
            blocking = " (blocking)" if concern.get("blocking") else ""
            ident, text = _one(concern.get("id", "")), _one(concern.get("description", ""))
            lines.append(f"- **{ident}**{blocking}: {text}")
            if concern.get("location"):
                lines.append(f"  - Where: `{_one(concern['location'])}`")
            if concern.get("suggested_fix"):
                lines.append(f"  - Suggested fix: {_one(concern['suggested_fix'])}")
    return "\n".join(lines).rstrip() + "\n"
