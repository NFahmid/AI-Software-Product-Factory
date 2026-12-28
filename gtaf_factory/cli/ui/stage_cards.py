"""Cards for the delivery stages: engineering, CI, review, the Draft MR, the escalation report."""

from __future__ import annotations

from typing import Any

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.format import Glyphs, duration, tokens, usd
from gtaf_factory.schemas.review import describe_blocking

STATUS_STYLES = {
    "passed": "ok",
    "succeeded": "ok",
    "met": "ok",
    "failed": "err",
    "error": "err",
    "timed_out": "err",
    "rejected": "err",
    "changes_required": "warn",
    "skipped": "muted",
    "not_met": "err",
    "not_verifiable": "warn",
    "high": "err",
    "medium": "warn",
    "low": "muted",
}


def _status(value: object) -> Text:
    text = str(value)
    return Text(text, style=STATUS_STYLES.get(text.lower(), ""))


def _tests(summary: dict[str, Any] | None) -> str:
    if not summary:
        return "not run"
    verdict = "pass" if summary.get("passed") else "FAIL"

    def count(key: str) -> str:
        value = summary.get(key)
        return "unknown" if value is None else str(value)

    seconds = summary.get("duration_seconds")
    if summary.get("tests_passed") is None and summary.get("tests_failed") is None:
        # Only pytest's output is parsed; another runner (flutter, go) gives no counts, and
        # "unknown passed, unknown failed" says nothing the exit code does not.
        return f"{verdict} (exit {summary.get('exit_code')}, {seconds}s)"
    return (
        f"{verdict} (exit {summary.get('exit_code')}, {count('tests_passed')} passed, "
        f"{count('tests_failed')} failed, {seconds}s)"
    )


MAX_FILES = 8
MAX_MESSAGE_CHARS = 400


def _files(files: list[str]) -> str:
    """A few file names and how many more, never a screenful."""
    if not files:
        return "no files"
    shown = ", ".join(files[:MAX_FILES])
    return shown if len(files) <= MAX_FILES else f"{shown} (+{len(files) - MAX_FILES} more)"


def _short(text: object) -> str:
    value = " ".join(str(text).split())
    if len(value) <= MAX_MESSAGE_CHARS:
        return value
    return value[: MAX_MESSAGE_CHARS - 3] + "..."


def render_engineering(
    run: dict[str, Any], g: Glyphs, agent_message: str | None = None
) -> RenderableType:
    harness = run.get("harness") or {}
    spent = run.get("spent") or {}
    cost = spent.get("estimated_cost_usd")
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(overflow="fold")
    grid.add_row("Run", f"{run.get('run_id')} (iteration {run.get('iteration')})")
    grid.add_row("Branch", f"{run.get('branch')}  pushed={run.get('pushed')}")
    grid.add_row("Commit", str(run.get("commit_sha") or "none"))
    grid.add_row("Changed", _files(run.get("changed_files") or []))
    grid.add_row("Baseline tests", _tests(run.get("baseline_tests")))
    grid.add_row("Post-run tests", _tests(run.get("post_run_tests")))
    grid.add_row(
        "Harness",
        f"{harness.get('name', '?')} {g.dot} {harness.get('provider', '?')}/"
        f"{harness.get('model', '?')} {g.dot} {harness.get('status', '?')}",
    )
    grid.add_row(
        "Spent",
        f"tokens in {tokens(spent.get('input_tokens'))} / out {tokens(spent.get('output_tokens'))}"
        f" {g.dot} {usd(cost) if cost is not None else 'cost not reported'}",
    )
    parts: list[RenderableType] = [grid]
    if agent_message:
        parts.append(Text.assemble(("Agent said  ", "muted"), _short(agent_message)))
    if run.get("status") != "SUCCEEDED":
        parts.append(
            Text(
                f"Failed in '{run.get('failed_phase')}': [{run.get('error_category')}] "
                f"{_short(run.get('error_message'))}",
                style="err",
            )
        )
    status = str(run.get("status", "?"))
    return Panel(
        Group(*parts),
        title=Text.assemble(("Engineering ", "brand"), _status(status)),
        title_align="left",
        border_style="accent",
    )


def render_ci(ci: dict[str, Any], g: Glyphs) -> RenderableType:
    table = Table(expand=False)
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Time", justify="right")
    table.add_column("Exit", justify="right")
    table.add_column("Required", justify="center")
    for check in ci.get("checks") or []:
        exit_code = check.get("exit_code")
        table.add_row(
            str(check.get("name")),
            _status(check.get("status")),
            duration(check.get("duration_seconds")),
            "-" if exit_code is None else str(exit_code),
            g.ok if check.get("required") else "",
        )
    counts = ci.get("counts") or {}
    summary = (
        f"{counts.get('passed', 0)} passed, {counts.get('failed', 0)} failed, "
        f"{counts.get('skipped', 0)} skipped of {counts.get('total', 0)}"
    )
    return Group(
        Text.assemble(("CI ", "brand"), _status(ci.get("status")), (f"  {summary}", "muted")),
        table,
    )


def _issue_rows(issues: list[Any]) -> list[tuple[str, str, str, str]]:
    rows = []
    for index, issue in enumerate(issues, start=1):
        if isinstance(issue, dict):
            rows.append(
                (
                    str(issue.get("id", index)),
                    str(issue.get("severity", "")),
                    str(issue.get("location") or ""),
                    str(issue.get("description", "")),
                )
            )
        else:  # review/1 kept issues as plain strings
            rows.append((f"V1-{index}", "", "", str(issue)))
    return rows


def _issues_table(title: str, issues: list[Any], empty: str) -> RenderableType:
    if not issues:
        return Text(f"{title}: {empty}", style="muted")
    table = Table(title=title, title_justify="left", title_style="key", expand=False)
    table.add_column("ID", no_wrap=True)
    table.add_column("Severity")
    table.add_column("Where", overflow="fold", max_width=24)
    table.add_column("Issue", overflow="fold")
    for row in _issue_rows(issues):
        table.add_row(*row)
    return table


def _wrapped_table(title: str, columns: list[str]) -> Table:
    table = Table(title=title, title_justify="left", title_style="key", expand=False)
    for column in columns:
        table.add_column(column, overflow="fold")
    return table


def _issue_table(title: str, issues: list[Any], empty: str) -> RenderableType:
    """Each issue with everything the reviewer wrote: what, where, how serious, and the fix."""
    if not issues:
        return Text(f"{title}: {empty}", style="muted")
    table = _wrapped_table(title, ["ID", "Severity", "Kind", "Where", "What is wrong", "Fix"])
    for index, issue in enumerate(issues, start=1):
        if isinstance(issue, dict):
            table.add_row(
                str(issue.get("id", index)),
                _status(issue.get("severity", "")),
                str(issue.get("category", "")).replace("_", " "),
                str(issue.get("location") or ""),
                str(issue.get("description", "")),
                str(issue.get("suggested_fix", "")),
            )
        else:  # review/1 kept issues as plain strings
            table.add_row(f"V1-{index}", "", "", "", str(issue), "")
    return table


def _test_gap_table(gaps: list[Any]) -> RenderableType:
    if not gaps:
        return Text("Test gaps: none", style="muted")
    table = _wrapped_table("Test gaps", ["ID", "Blocks", "Criterion", "Untested behaviour", "Test"])
    for index, gap in enumerate(gaps, start=1):
        if isinstance(gap, dict):
            table.add_row(
                str(gap.get("id", index)),
                "yes" if gap.get("blocking") else "no",
                str(gap.get("criterion_id") or ""),
                str(gap.get("behaviour", "")),
                str(gap.get("suggested_test", "")),
            )
        else:
            table.add_row(f"V1-{index}", "", "", str(gap), "")
    return table


def _security_table(concerns: list[Any]) -> RenderableType:
    if not concerns:
        return Text("Security concerns: none", style="muted")
    table = _wrapped_table("Security concerns", ["ID", "Blocks", "Where", "Concern", "Fix"])
    for index, concern in enumerate(concerns, start=1):
        if isinstance(concern, dict):
            table.add_row(
                str(concern.get("id", index)),
                "yes" if concern.get("blocking") else "no",
                str(concern.get("location") or ""),
                str(concern.get("description", "")),
                str(concern.get("suggested_fix", "")),
            )
        else:
            table.add_row(f"V1-{index}", "", "", str(concern), "")
    return table


def _criteria_table(results: list[dict[str, Any]], criteria: list[str] | None) -> RenderableType:
    """One row per acceptance criterion: the verdict and the evidence it rests on."""
    table = _wrapped_table(
        "Acceptance criteria", ["#", "Criterion", "Verdict", "Evidence", "Evidence in"]
    )
    for result in results:
        identifier = str(result.get("criterion_id", ""))
        number = "".join(c for c in identifier if c.isdigit())
        text = ""
        if criteria and number.isdigit() and 1 <= int(number) <= len(criteria):
            text = criteria[int(number) - 1]
        table.add_row(
            identifier,
            text,
            _status(result.get("verdict", "")),
            str(result.get("evidence", "")),
            ", ".join(str(r) for r in result.get("evidence_refs") or []),
        )
    return table


def _verdict_line(review: dict[str, Any]) -> str:
    """What the decision means for the workflow, from the review's own counts."""
    decision = str(review.get("decision"))
    if decision == "passed":
        return "The change meets the story; the workflow goes on to the Draft MR."
    if decision == "changes_required":
        return f"The change goes back to Engineering. Blocking: {describe_blocking(review)}."
    if decision == "failed":
        return "The Reviewer judged the change not worth another attempt and asks for a human."
    return ""


def _provenance(review: dict[str, Any], g: Glyphs) -> RenderableType | None:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(overflow="fold")
    rows = 0
    independence = review.get("independence")
    if isinstance(independence, dict):
        reviewer = f"{independence.get('reviewer_provider')}/{independence.get('reviewer_model')}"
        wrote = (
            f"{independence.get('engineering_provider')}/{independence.get('engineering_model')}"
            if independence.get("engineering_model")
            else "not recorded"
        )
        same = independence.get("same_model")
        verdict = "" if same is None else (" (same model)" if same else " (a different model)")
        grid.add_row("Reviewed by", f"{reviewer}{verdict}")
        grid.add_row("Code written by", wrote)
        grid.add_row("Independence policy", str(independence.get("policy")))
        rows += 3
    if review.get("iteration") is not None:
        grid.add_row("Iteration", str(review.get("iteration")))
        grid.add_row(
            "Judged",
            f"design v{review.get('source_design_version')} {g.dot} engineering run "
            f"v{review.get('source_engineering_run_version')} {g.dot} CI result "
            f"v{review.get('source_ci_result_version')}",
        )
        rows += 2
    return grid if rows else None


def render_review(
    review: dict[str, Any], g: Glyphs, criteria: list[str] | None = None
) -> RenderableType:
    """The Reviewer's whole judgement: what it decided and why, criterion by criterion, every
    issue with its fix, and who reviewed what. ``criteria`` are the story's acceptance criteria
    (so each verdict shows the criterion it is about)."""
    decision = str(review.get("decision", "?"))
    parts: list[RenderableType] = [
        Text.assemble(
            ("Review ", "brand"), _status(decision), (f"  {review.get('review_id', '')}", "muted")
        ),
        Text(_verdict_line(review), style="muted"),
        Text(),
        Text("Summary", style="key"),
        Text(str(review.get("summary", ""))),
        Text(),
    ]
    results = review.get("criteria_results") or []
    if results:
        parts += [_criteria_table(results, criteria), Text()]
    parts += [
        _issue_table("Blocking issues", review.get("blocking_issues") or [], "none"),
        _issue_table("Non-blocking issues", review.get("non_blocking_issues") or [], "none"),
        _test_gap_table(review.get("test_gaps") or []),
        _security_table(review.get("security_concerns") or []),
    ]
    provenance = _provenance(review, g)
    if provenance is not None:
        parts += [Text(), provenance]
    return Group(*parts)


def render_going_back(iteration: int, allowed: int, g: Glyphs) -> RenderableType:
    return Text(
        f"{g.arrow} Changes required: back to Engineering for iteration {iteration + 1} "
        f"of {allowed} allowed.",
        style="warn",
    )


def render_end_screen(mr: dict[str, Any], state: str, g: Glyphs) -> RenderableType:
    url = str(mr.get("mr_url", ""))
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(overflow="fold")
    link = Text(url, style="accent underline")
    if url.startswith(("https://", "http://")):
        link.stylize(f"link {url}")
    grid.add_row("Draft MR", Text.assemble((f"!{mr.get('mr_iid')} ", "key"), link))
    grid.add_row("Title", str(mr.get("title", "")))
    grid.add_row("Branch", f"{mr.get('source_branch')} {g.arrow} {mr.get('target_branch')}")
    grid.add_row("Commit", str(mr.get("commit_sha", "")))
    grid.add_row("Project", str(mr.get("repository", "")))
    grid.add_row("State", state)
    note = Text(
        "Final review happens in GitLab. This tool never merges or approves anything.",
        style="muted",
    )
    return Panel(
        Group(grid, Text(), note),
        title=Text(f"{g.ok} Draft merge request created", style="ok"),
        title_align="left",
        border_style="ok",
    )


def render_escalation(report: dict[str, Any], g: Glyphs) -> RenderableType:
    reasons = {
        "iteration_limit_reached": "the correction loop reached its limit",
        "reviewer_requested_intervention": "the Reviewer asked for a human",
    }
    head = Table.grid(padding=(0, 2))
    head.add_column(style="muted", no_wrap=True)
    head.add_column(overflow="fold")
    head.add_row("Why", reasons.get(str(report.get("reason")), str(report.get("reason"))))
    head.add_row(
        "Loop",
        f"{report.get('iteration_count')} sent back; {report.get('allowed_iterations')} runs "
        f"allowed ({report.get('max_engineering_iterations')} by policy + "
        f"{report.get('granted_iterations')} granted)",
    )
    head.add_row("Branch", str(report.get("branch") or "none"))
    table = Table(title="Iterations", title_justify="left", title_style="key", expand=False)
    for column in ("#", "Run", "Commit", "CI", "Review", "Blocking", "Cost"):
        table.add_column(column, overflow="fold")
    for entry in report.get("iterations") or []:
        cost = entry.get("estimated_cost_usd")
        table.add_row(
            str(entry.get("iteration")),
            str(entry.get("engineering_run_status")),
            str(entry.get("commit_sha") or "-")[:10],
            str(entry.get("ci_outcome") or "-"),
            str(entry.get("review_decision") or "-"),
            str(len(entry.get("blocking_issues") or [])),
            usd(cost) if cost is not None else "not reported",
        )
    totals = report.get("totals") or {}
    total_cost = totals.get("estimated_cost_usd")
    parts: list[RenderableType] = [
        head,
        table,
        Text(
            f"Total: {totals.get('executions')} runs {g.dot} tokens in "
            f"{tokens(totals.get('input_tokens'))} / out {tokens(totals.get('output_tokens'))} "
            f"{g.dot} {usd(total_cost) if total_cost is not None else 'cost not reported'}",
            style="muted",
        ),
    ]
    issues = report.get("unresolved_blocking_issues") or []
    parts.append(_issues_table("Unresolved blocking issues", issues, "none"))
    return Panel(
        Group(*parts),
        title=Text("Human intervention required", style="err"),
        title_align="left",
        border_style="err",
    )
