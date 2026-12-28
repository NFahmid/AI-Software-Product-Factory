"""The failure report for a workflow that stopped outside engineering and the CI checks.

The engineering report (``gtaf_factory.agents.engineer.failure_report``) explains a failed coding
run, and the CI report explains checks that blocked the gate. A workflow can also stop in a stage
after those (review, Draft MR, the correction-loop limit) or before them (PM, Design). Before this
report existed the card fell back to the CI result, so a review that could not download the diff
was shown as "CI failed" because an *optional* check had a warning. This report names the stage
that really stopped, its category and reason, the evidence stored with it (the git command, its
exit code and the end of its error output), what earlier stages already settled (the CI gate
passed; which optional checks only warned) and what to do next.

Pure: built from what the stage stored (its FAILED checkpoint or, for stages that write none, the
audit trail), never recomputed. ``gtaf_factory.cli.stages.failure_report`` does the reading.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

SCHEMA = "stage-failure-report/1"

STAGE_LABELS = {
    "pm": "Product manager (stories)",
    "design": "Design",
    "engineering": "Engineering",
    "ci": "CI gate",
    "review": "Review",
    "escalation": "Correction loop",
    "merge_request": "Draft merge request",
}

#: The workflow state a stage runs in, for a failure the stage recorded only on the audit trail.
STAGE_OF_STATE = {
    "PM_RUNNING": "pm",
    "DESIGN_RUNNING": "design",
    "ENGINEERING_RUNNING": "engineering",
    "CI_RUNNING": "ci",
    "REVIEW_RUNNING": "review",
    "CHANGES_REQUIRED": "escalation",
    "REVIEW_PASSED": "merge_request",
}

_ERROR_OUTPUT_LINES = 30


def stage_of_state(state: str | None) -> str | None:
    if not state:
        return None
    return STAGE_OF_STATE.get(str(state).rsplit(".", 1)[-1])


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _command(value: Any) -> str | None:
    if isinstance(value, (list, tuple)):
        return " ".join(str(part) for part in value)
    return _text(value) or None


def _tail_lines(text: str, lines: int = _ERROR_OUTPUT_LINES) -> str:
    kept = text.strip().splitlines()
    if len(kept) <= lines:
        return "\n".join(kept)
    return "...\n" + "\n".join(kept[-lines:])


def _diagnostics(context: Mapping[str, Any]) -> dict[str, Any]:
    raw = context.get("diagnostics")
    if not isinstance(raw, Mapping):
        raw = {}
    found: dict[str, Any] = {}
    command = _command(raw.get("command"))
    if command:
        found["command"] = command
    if raw.get("returncode") is not None:
        found["exit_code"] = raw.get("returncode")
    if raw.get("status_code") is not None:
        found["http_status"] = raw.get("status_code")
    if raw.get("gitlab_category"):
        found["gitlab_category"] = raw.get("gitlab_category")
    stderr = raw.get("stderr")
    if isinstance(stderr, str) and stderr.strip():
        found["error_output"] = _tail_lines(stderr)
    message = raw.get("message")
    if isinstance(message, str) and message.strip() and raw.get("exception"):
        found["exception"] = f"{raw.get('exception')}: {message.strip()}"
    return found


def ci_summary(ci: Mapping[str, Any] | None) -> list[str]:
    """What the CI result settled, in plain lines: the gate passed, which optional checks only
    warned. Empty when there is no CI result."""
    if not ci:
        return []
    checks = [c for c in ci.get("checks") or [] if isinstance(c, Mapping)]
    required = [c for c in checks if c.get("required")]
    required_ok = [c for c in required if c.get("status") in ("passed", "skipped")]
    lines: list[str] = []
    if required and len(required_ok) == len(required):
        lines.append(f"CI gate passed: all {len(required)} required check(s) passed.")
    elif required:
        failed = [_text(c.get("name")) for c in required if c not in required_ok]
        lines.append(f"Required CI check(s) that did not pass: {', '.join(failed)}.")
    warned = [
        _text(c.get("name"))
        for c in checks
        if not c.get("required") and c.get("status") not in ("passed", "skipped")
    ]
    if warned:
        lines.append(
            f"Optional check(s) that failed, a warning only (they did not stop the workflow): "
            f"{', '.join(warned)}."
        )
    return lines


def _next_steps(
    stage: str,
    category: str,
    reason: str,
    retryable: bool | None,
    code: Mapping[str, Any],
    has_output: bool = False,
) -> list[str]:
    where = ""
    if code.get("branch"):
        where = f" The pushed code is safe on branch {code['branch']}"
        where += f" at commit {str(code['commit'])[:12]}." if code.get("commit") else "."
    if stage == "review" and category == "DIFF_UNAVAILABLE":
        if reason == "HEAD_MISMATCH":
            return [
                "The branch on GitLab is no longer at the commit CI checked: something pushed "
                "to it after the engineering run. The factory refuses to review code CI did "
                "not check.",
                "Find out who or what pushed to the branch; do not push to factory branches "
                "by hand.",
            ]
        if reason in ("PERMISSION_DENIED", "REPOSITORY_NOT_FOUND", "BRANCH_NOT_FOUND"):
            return [
                "The factory's GitLab account could not read the repository or the branch. "
                "Check the bot account still has Developer access and the branch still exists.",
                "Run the repository check from the Repositories menu to confirm access." + where,
            ]
        steps = [
            "The factory could not download the pushed change from GitLab to review it. The "
            "code itself was not judged: this is about reaching GitLab, not about the change."
            + where,
            "Check GitLab is reachable from this machine (open the repository in a browser).",
        ]
        if has_output:
            steps.insert(
                1,
                "Read the error output above: 'could not resolve host', 'connection reset', "
                "'early EOF' or 'unable to access' mean the network or GitLab dropped the "
                "connection.",
            )
        if retryable:
            steps.append(
                "The cause looked temporary, so it was retried with growing waits; it failed "
                "every time."
            )
        steps.append(
            "Resume the workflow (menu → Resume, Resume Review): the review runs again for the "
            "same commit; nothing before it is redone."
        )
        return steps
    if stage == "review":
        return [
            "The Reviewer could not produce a review. Read the category and the error above.",
            "Model or provider errors (rate limit, timeout, API error) are usually temporary.",
            "Resume the workflow (menu → Resume, Resume Review) to run the review again.",
        ]
    if stage in ("pm", "design"):
        return [
            "The agent could not finish. Read the category and the error above: a provider "
            "error (rate limit, timeout, API error) is usually temporary; a rejected key needs "
            "OPENROUTER_API_KEY checked.",
            f"Resume the workflow (menu → Resume) to run {STAGE_LABELS[stage]} again from there.",
        ]
    if stage == "merge_request":
        return [
            "The review passed but the Draft merge request could not be created." + where,
            "Check the factory's GitLab account can open merge requests on this repository.",
        ]
    if stage == "escalation":
        return [
            "The correction loop reached its limit: Engineering and Review did not agree "
            "within the allowed rounds. Read the escalation report in the workflow details.",
        ]
    return ["Read the category and the error above; they are what the stage recorded."]


def build_stage_failure_report(
    *,
    stage: str,
    category: str | None,
    message: str | None,
    context: Mapping[str, Any] | None = None,
    iteration: int | None = None,
    workflow_id: str | None = None,
    ci: Mapping[str, Any] | None = None,
    code: Mapping[str, Any] | None = None,
    paused: bool = False,
) -> dict[str, Any]:
    """The report for a workflow that stopped in ``stage`` (see ``STAGE_LABELS``)."""
    context = context or {}
    code = code or {}
    label = STAGE_LABELS.get(stage, stage.replace("_", " ").capitalize())
    category = _text(category or context.get("failure_category") or context.get("category"))
    category = category or "UNKNOWN"
    reason = _text(context.get("reason"))
    retryable = context.get("retryable")
    message = _text(message).strip() or "no message was stored"
    verb = "paused in" if paused else "stopped in"
    earlier = ci_summary(ci) if stage not in ("pm", "design", "engineering") else []
    diagnostics = _diagnostics(context)
    return {
        "schema": SCHEMA,
        "kind": "stage",
        "workflow_id": workflow_id,
        "iteration": iteration if iteration is not None else context.get("iteration"),
        "stage": stage,
        "stage_label": label,
        "paused": paused,
        "headline": f"The workflow {verb} {label}: {message}",
        "what": {
            "stage": label,
            "category": category,
            "reason": reason or None,
            "retryable": retryable if isinstance(retryable, bool) else None,
            "attempts": context.get("attempts"),
            "last_valid_state": _text(context.get("last_valid_state")).rsplit(".", 1)[-1] or None,
            "message": message,
        },
        "diagnostics": diagnostics,
        "earlier": earlier,
        "code": {k: v for k, v in code.items() if v},
        "next_steps": _next_steps(
            stage, category, reason, retryable, code, has_output="error_output" in diagnostics
        ),
    }
