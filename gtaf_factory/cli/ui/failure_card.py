"""The failure report card: why a workflow failed, in the order a person reads it.

What failed and where, what was expected against what happened, the steps the run went through,
the attempts, the output and traceback that explain it, and what to do next. Built from the dict
``gtaf_factory.agents.engineer.failure_report`` makes; nothing here decides anything.
"""

from __future__ import annotations

from typing import Any

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.format import Glyphs, duration, tokens, usd

RESULT_STYLES = {"completed": "ok", "failed": "err", "not reached": "muted"}


def _grid() -> Table:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(overflow="fold")
    return grid


def _table(*columns: str) -> Table:
    table = Table(expand=False, show_lines=False)
    for column in columns:
        table.add_column(column, overflow="fold")
    return table


def _section(title: str, body: RenderableType) -> RenderableType:
    return Group(Text(), Text(title, style="key"), body)


def _bullets(lines: list[str], marker: str) -> RenderableType:
    return Group(*(Text(f"{marker} {line}") for line in lines))


def _numbered(lines: list[str]) -> RenderableType:
    return Group(*(Text(f"{i}. {line}") for i, line in enumerate(lines, start=1)))


def _mark(ok: bool, g: Glyphs) -> Text:
    return Text(g.ok, style="ok") if ok else Text(g.failed, style="err")


def _output_block(name: str, text: str) -> RenderableType:
    return Group(Text(name, style="muted"), Text(text, style="dim"))


def _traceback(text: str) -> RenderableType:
    body = Text(text, style="dim")
    last = text.rstrip().rsplit("\n", 1)[-1]
    start = len(text.rstrip()) - len(last)
    if last.strip():
        body.stylize("err", start, start + len(last))
    return body


def _what(report: dict[str, Any]) -> RenderableType:
    what = report["what"]
    grid = _grid()
    number = what.get("phase_number")
    where = what["phase_label"] + (f" (step {number} of {what['phase_total']})" if number else "")
    grid.add_row("Failed at", where)
    grid.add_row("Category", f"{what['category']}.{what['reason']}")
    if what.get("policy_rule_id"):
        grid.add_row("Policy rule", str(what["policy_rule_id"]))
    if what.get("cause"):
        grid.add_row("Raised as", str(what["cause"]))
    grid.add_row("Expected", Text(report["expected"], style="ok"))
    grid.add_row("What happened", Text(report["actual"], style="err"))
    grid.add_row(
        "Retry",
        ("retries ran out" if what["retries_exhausted"] else "retryable")
        if what["retryable"]
        else "not retryable",
    )
    grid.add_row(
        "Next",
        f"{what['recommended_action']}"
        + ("  (needs a human)" if what["needs_human_intervention"] else ""),
    )
    return grid


def _timeline(report: dict[str, Any], g: Glyphs) -> RenderableType:
    table = _table("#", "Step", "Result", "Detail")
    glyphs = {"completed": g.ok, "failed": g.failed, "not reached": g.pending}
    for index, row in enumerate(report["timeline"], start=1):
        style = RESULT_STYLES.get(row["result"], "")
        table.add_row(
            str(index),
            row["label"],
            Text(f"{glyphs.get(row['result'], '')} {row['result']}", style=style),
            row.get("note") or "",
        )
    return table


def _comparisons(report: dict[str, Any], g: Glyphs) -> RenderableType:
    table = _table("", "Check", "Expected", "Found")
    for row in report["comparisons"]:
        table.add_row(
            _mark(row["ok"], g),
            row["check"],
            row["expected"],
            Text(row["actual"], style="" if row["ok"] else "err"),
        )
    return table


def _attempts(report: dict[str, Any]) -> RenderableType:
    table = _table("Step", "Attempt", "Outcome", "Failure", "Wait", "Message")
    for a in (a for a in report["attempts"] if a.get("outcome") != "succeeded"):
        failure = f"{a.get('category')}.{a.get('reason')}" if a.get("category") else ""
        table.add_row(
            str(a.get("step")),
            str(a.get("attempt")),
            Text(str(a.get("outcome")), style="ok" if a.get("outcome") == "succeeded" else "err"),
            failure,
            duration(a.get("delay_seconds")) if a.get("will_retry") else "-",
            str(a.get("message") or "")[:200],
        )
    return table


def _activity(activity: dict[str, Any]) -> RenderableType:
    """The agent's last tool calls with how long each took, then the last thing it said."""
    table = _table("At", "Tool", "Took", "What")
    for call in activity["tools"]:
        seconds = call.get("seconds")
        table.add_row(
            f"{call['at_seconds']}s",
            call["tool"],
            "-" if seconds is None else f"{seconds}s",
            call["target"],
        )
    parts: list[RenderableType] = [
        Text(
            f"{activity['tool_calls']} tool call(s) over {activity['span_seconds']}s "
            f"(counted from the first event stored); the last event was a "
            f"'{activity['last_event']}'.",
            style="muted",
        ),
        table,
    ]
    if activity.get("last_message"):
        parts.append(Text.assemble(("Last thing it said  ", "muted"), activity["last_message"]))
    return Group(*parts)


def _retry_line(report: dict[str, Any]) -> str:
    retries = report["retries"]
    limit = retries.get("budget_limit")
    text = f"{retries.get('total', 0)} automatic retr{'y' if retries.get('total') == 1 else 'ies'}"
    if limit is not None:
        text += f" (budget for this run: {limit})"
    if retries.get("stopped"):
        text += f"; stopped: {retries['stopped']}"
    return text


def _resume_line(report: dict[str, Any]) -> str:
    resume = report["resume"]
    used = resume["resumed_times"]
    limit = resume.get("limit")
    if limit is None:
        return f"resumed {used} time(s)"
    return f"resumed {used} of {limit} allowed time(s); {resume['remaining']} left"


def _evidence(report: dict[str, Any]) -> RenderableType:
    e = report["evidence"]
    spent = report.get("spent") or {}
    grid = _grid()
    grid.add_row("Branch", f"{e.get('branch') or 'none'}  pushed={e.get('pushed')}")
    grid.add_row("Commit", str(e.get("commit_sha") or "none"))
    if e.get("changed_files"):
        grid.add_row("Files changed", ", ".join(e["changed_files"]))
    grid.add_row("Patch kept", "yes (see /changes)" if e.get("patch_preserved") else "no")
    grid.add_row("Last valid state", str(e.get("last_valid_state") or "unknown"))
    grid.add_row("Retries", _retry_line(report))
    grid.add_row("Resumes", _resume_line(report))
    if e.get("model"):
        grid.add_row("Model", str(e["model"]))
    if e.get("test_command"):
        grid.add_row("Test command", " ".join(str(p) for p in e["test_command"]))
    cost = spent.get("estimated_cost_usd")
    grid.add_row(
        "Spent",
        f"tokens in {tokens(spent.get('input_tokens'))} / out {tokens(spent.get('output_tokens'))}"
        f" · {usd(cost) if cost is not None else 'cost not reported'}",
    )
    for label, key in (
        ("Run record", "run_artefact_id"),
        ("Story", "story_artefact_id"),
        ("Design", "design_artefact_id"),
        ("Context manifest", "context_manifest_id"),
        ("Agent execution", "agent_execution_id"),
    ):
        if e.get(key):
            grid.add_row(label, str(e[key]))
    return grid


def render_failure_report(report: dict[str, Any], g: Glyphs) -> RenderableType:
    """The card for any kind of report (an engineering run, the CI gate, or another stage)."""
    if report.get("kind") == "ci":
        return _render_ci(report, g)
    if report.get("kind") == "stage":
        return _render_stage(report, g)
    parts: list[RenderableType] = [Text(report["headline"], style="err"), Text(), _what(report)]
    if report["comparisons"]:
        parts.append(_section("Expected against found", _comparisons(report, g)))
    if report["differences"]:
        parts.append(_section("What is different", _bullets(report["differences"], g.arrow)))
    if report["timeline"]:
        parts.append(_section("How far the run got", _timeline(report, g)))
    if report.get("agent_activity"):
        parts.append(_section("What the agent was doing", _activity(report["agent_activity"])))
    if any(a.get("outcome") != "succeeded" for a in report["attempts"]):
        parts.append(_section("Failed attempts", _attempts(report)))
    for item in report["output"]:
        parts.append(_section(f"Output: {item['name']}", Text(item["text"], style="dim")))
    if report.get("traceback"):
        parts.append(_section("Traceback", _traceback(report["traceback"])))
    elif report.get("traceback_note"):
        parts.append(_section("Traceback", Text(report["traceback_note"], style="muted")))
    if report["recording_problems"]:
        parts.append(
            _section(
                "Problems while recording this failure",
                _bullets([str(p) for p in report["recording_problems"]], g.arrow),
            )
        )
    parts.append(_section("What to do next", _numbered(report["next_steps"])))
    parts.append(_section("Evidence", _evidence(report)))
    parts.append(Text())
    parts.append(
        Text(
            f"Run {report.get('run_id')} (iteration {report.get('iteration')}) · "
            "also available as /failure <id>",
            style="muted",
        )
    )
    return Panel(
        Group(*parts),
        title=Text("Why this workflow failed", style="err"),
        title_align="left",
        border_style="err",
    )


def _render_ci(report: dict[str, Any], g: Glyphs) -> RenderableType:
    parts: list[RenderableType] = [Text(report["headline"], style="err")]
    table = _table("Check", "Required", "Expected", "Found", "Time")
    for check in report["failing_checks"]:
        table.add_row(
            check["name"],
            g.ok if check["required"] else "",
            check["expected"],
            Text(check["actual"], style="err"),
            duration(check.get("duration_seconds")),
        )
    parts.append(_section("Expected against found", table))
    for check in report["failing_checks"]:
        if check.get("reason"):
            parts.append(_section(f"{check['name']}: reason", Text(check["reason"])))
        for stream in check["output"]:
            parts.append(
                _section(f"{check['name']}: {stream['name']}", Text(stream["text"], style="dim"))
            )
    parts.append(_section("What to do next", _numbered(report["next_steps"])))
    parts.append(Text())
    parts.append(
        Text(
            f"Iteration {report.get('iteration')} · also available as /failure <id>", style="muted"
        )
    )
    return Panel(
        Group(*parts),
        title=Text("Why this workflow failed", style="err"),
        title_align="left",
        border_style="err",
    )


def _render_stage(report: dict[str, Any], g: Glyphs) -> RenderableType:
    """A workflow that stopped in review, the Draft MR step, the correction loop, PM or Design."""
    what = report.get("what") or {}
    paused = bool(report.get("paused"))
    style = "warn" if paused else "err"
    parts: list[RenderableType] = [Text(report["headline"], style=style), Text()]
    grid = _grid()
    grid.add_row("Stage", str(what.get("stage") or report.get("stage")))
    grid.add_row("Category", str(what.get("category")))
    if what.get("reason"):
        grid.add_row("Reason", str(what["reason"]))
    if what.get("retryable") is not None:
        grid.add_row(
            "Temporary cause",
            "yes: a retry could succeed" if what["retryable"] else "no: retrying will not help",
        )
    if what.get("attempts"):
        grid.add_row("Attempts", str(what["attempts"]))
    if what.get("last_valid_state"):
        grid.add_row("Last good state", str(what["last_valid_state"]))
    code = report.get("code") or {}
    if code.get("branch"):
        commit = str(code.get("commit") or "")[:12]
        grid.add_row("Code", f"{code['branch']}" + (f" @ {commit}" if commit else ""))
    parts.append(grid)
    if report.get("earlier"):
        parts.append(_section("Earlier stages", _bullets(report["earlier"], g.arrow)))
    diagnostics = report.get("diagnostics") or {}
    if diagnostics:
        evidence = _grid()
        for label, key in (
            ("Command", "command"),
            ("Exit code", "exit_code"),
            ("HTTP status", "http_status"),
            ("GitLab category", "gitlab_category"),
            ("Exception", "exception"),
        ):
            if diagnostics.get(key) is not None:
                evidence.add_row(label, str(diagnostics[key]))
        parts.append(_section("Evidence", evidence))
        if diagnostics.get("error_output"):
            parts.append(
                _section("Error output", Text(str(diagnostics["error_output"]), style="dim"))
            )
    else:
        parts.append(
            _section(
                "Evidence",
                Text(
                    "No command output was stored with this failure (recorded before the "
                    "factory kept it).",
                    style="muted",
                ),
            )
        )
    parts.append(_section("What to do next", _numbered(report["next_steps"])))
    parts.append(Text())
    parts.append(
        Text(
            f"Iteration {report.get('iteration')} · also available as /failure <id>", style="muted"
        )
    )
    title = "Why this workflow paused" if paused else "Why this workflow failed"
    return Panel(
        Group(*parts),
        title=Text(title, style=style),
        title_align="left",
        border_style=style,
    )
