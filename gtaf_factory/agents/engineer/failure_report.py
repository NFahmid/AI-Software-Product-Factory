"""The failure report: a complete explanation of why an engineering run (or the CI gate after it)
failed, built only from what the run stored.

``build_failure_report`` takes the ``ENGINEERING_RUN`` record (and, when it is at hand, the run's
stored logs) and returns a JSON-safe dict that answers, in this order:

* what failed and where (the step, the category and reason, whether a retry or a human is next);
* what the run expected at that point, and what it found instead (``comparisons``: one row per
  check, ``differences``: the specifics, such as the files git saw and the agent did not report);
* the steps the run went through (``timeline``) and every attempt of a retried step;
* the output that explains it (test output, the agent's stderr) and the traceback of the exception
  that ended the run;
* what to do next, and what evidence is stored where.

It reads dicts only (no database, no I/O), so the same report is built right after a failure and
later from the stored artefacts (``/failure <id>``). Everything it reads is already redacted when
it was stored; ``format_traceback`` redacts the traceback before it is stored.
"""

from __future__ import annotations

import json
import re
import traceback
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from gtaf_factory.agents.engineer.failures import RULES
from gtaf_factory.factory_common.redaction import redact_secrets

SCHEMA = "engineering-failure-report/1"
CI_SCHEMA = "ci-failure-report/1"

MAX_TRACEBACK_CHARS = 12_000
MAX_OUTPUT_LINES = 60
MAX_OUTPUT_CHARS = 6_000
MAX_LIST_ITEMS = 20

#: The steps of an engineering run, in the order they run, with how a person would say them.
PHASES: tuple[tuple[str, str], ...] = (
    ("preflight", "Pre-flight checks"),
    ("workspace", "Prepare the workspace"),
    ("clone", "Clone the repository"),
    ("branch", "Create the feature branch"),
    ("setup", "Install the repository's dependencies"),
    ("baseline", "Run the repository's tests before the agent"),
    ("context", "Assemble the agent's context"),
    ("harness", "Run the coding agent"),
    ("policy_check", "Check what the agent changed against policy"),
    ("post_run_tests", "Run the tests after the agent's change"),
    ("commit", "Commit the change"),
    ("push", "Push the branch"),
    ("record", "Record the result"),
)
PHASE_LABELS = dict(PHASES)
_PHASE_ORDER = {name: index for index, (name, _) in enumerate(PHASES)}

#: Per rule (``CATEGORY.REASON``): what the run expected at that point, and what to do about it.
#: Every rule in ``gtaf_factory.agents.engineer.failures.RULES`` has an entry (a test keeps it that way).
GUIDE: dict[str, tuple[str, tuple[str, ...]]] = {
    "MODEL_FAILURE.RATE_LIMIT": (
        "the model provider accepts the request",
        ("Wait a few minutes (the provider's limit resets), then resume.",),
    ),
    "MODEL_FAILURE.PROVIDER_UNAVAILABLE": (
        "the model provider answers with a normal response",
        ("Check the provider's status page, then resume.",),
    ),
    "MODEL_FAILURE.AUTH": (
        "the provider accepts the configured API key",
        ("Replace the API key in the environment (.env), then resume.",),
    ),
    "MODEL_FAILURE.MISSING_API_KEY": (
        "an API key for the chosen model provider is configured",
        ("Set the provider's API key in the environment (.env), then resume.",),
    ),
    "MODEL_FAILURE.INVALID_MODEL": (
        "the configured model name exists at the provider",
        ("Correct the model name (<provider>/<model>) in the configuration, then resume.",),
    ),
    "MODEL_FAILURE.QUOTA_EXHAUSTED": (
        "the provider account has quota or budget left",
        ("Top up the provider account or raise its budget, then resume.",),
    ),
    "MODEL_FAILURE.UNSPECIFIED": (
        "the model call completes",
        ("Read the agent output above for the provider's own error, then decide.",),
    ),
    "TIMEOUT.HARNESS_TIMEOUT": (
        "the coding agent finishes inside the timeout",
        (
            "Look at what the agent was doing when it was killed (above): slow commands such as "
            "a full analyzer or test run inside the sandbox use most of the time.",
            "Raise OPENCODE_TIMEOUT_SECONDS in .env (it is capped by timeouts_seconds."
            "sandbox_agent in policies/retry_policy.yaml), or narrow the task, then resume.",
        ),
    ),
    "TIMEOUT.STEP_TIMEOUT": (
        "the step finishes inside its timeout",
        ("Resume to try again; if it repeats, raise the step's timeout in the retry policy.",),
    ),
    "INVALID_RESULT.INCONSISTENT_RESULT": (
        "the agent's report of its own work agrees with what git shows",
        (
            "Compare the reported files with git's above; resume to run the agent again.",
            "If it repeats, review the agent output: it is reporting work it did not do.",
        ),
    ),
    "INVALID_RESULT.MALFORMED_RESULT": (
        "the agent's output can be parsed",
        ("Read the agent output above; resume to run the agent again.",),
    ),
    "DOCKER_FAILURE.DAEMON_UNAVAILABLE": (
        "the Docker daemon is running and reachable",
        ("Start Docker Desktop and wait for the engine, then resume.",),
    ),
    "DOCKER_FAILURE.IMAGE_MISSING": (
        "the sandbox image exists locally",
        ("Build or pull the sandbox image (see the sandbox README), then resume.",),
    ),
    "DOCKER_FAILURE.CONTAINER_CRASHED": (
        "the sandbox container runs to completion",
        ("Resume; if it repeats, check Docker's own logs for the container.",),
    ),
    "DOCKER_FAILURE.OOM_KILLED": (
        "the container stays inside its memory limit",
        ("Raise the sandbox memory limit in the sandbox configuration, then resume.",),
    ),
    "DOCKER_FAILURE.CLEANUP_FAILED": (
        "every container the run started is removed",
        ("Remove the leftover container by hand (docker ps -a), then resume.",),
    ),
    "GIT_CONFLICT.BRANCH_EXISTS": (
        "the feature branch does not exist yet on the remote",
        (
            "Delete or rename the existing branch on the remote, or continue from it "
            "deliberately; then resume with an override.",
        ),
    ),
    "GIT_CONFLICT.PUSH_REJECTED": (
        "the remote accepts the push",
        (
            "Compare the remote branch with the local commit (its sha is below); resolve the "
            "difference on the remote, then resume with an override.",
        ),
    ),
    "GIT_CONFLICT.CLONE_FAILED": (
        "the repository clones and the branch checks out",
        ("Check that the repository URL and base branch exist and are reachable, then resume.",),
    ),
    "GIT_CONFLICT.DIRTY_WORKSPACE": (
        "the workspace is clean before the step starts",
        ("Resume: a resume always starts from a fresh workspace.",),
    ),
    "GITLAB_AUTH.TOKEN_INVALID": (
        "GitLab accepts the configured token",
        ("Create a new GitLab token with the required scopes, put it in .env, then resume.",),
    ),
    "GITLAB_AUTH.PERMISSION_DENIED": (
        "the token's user may perform the operation",
        ("Give the token's user the needed role on the project, then resume.",),
    ),
    "GITLAB_AUTH.PROJECT_NOT_FOUND": (
        "the configured GitLab project exists and is visible to the token",
        ("Check the project path in the configuration and the token's access, then resume.",),
    ),
    "GITLAB_UNAVAILABLE.GITLAB_RATE_LIMITED": (
        "GitLab answers within its rate limit",
        ("Wait a minute, then resume.",),
    ),
    "GITLAB_UNAVAILABLE.NETWORK": (
        "GitLab is reachable",
        ("Check the network connection and GitLab's status, then resume.",),
    ),
    "NO_CHANGES.UNSPECIFIED": (
        "the agent changes at least one file",
        (
            "Read what the agent said (above): the task may already be done, or unclear.",
            "Clarify the story or design, or accept that no change is needed.",
        ),
    ),
    "COMMAND_FAILURE.SETUP_FAILING": (
        "the repository's dependencies install (exit code 0)",
        (
            "Fix the repository's setup command or its dependency files; the output above shows "
            "the installer's error.",
            "If it says the tool is not found, the sandbox image may lack the toolchain: /stacks "
            "lists what it supports, and docs/stack-onboarding.md says how a new stack is added.",
        ),
    ),
    "COMMAND_FAILURE.BASELINE_FAILING": (
        "the repository's own tests pass before the agent touches anything (exit code 0)",
        (
            "These tests fail without any change from the agent. Fix them in the repository, "
            "or correct the test command in the repository configuration, then resume.",
        ),
    ),
    "COMMAND_FAILURE.BASELINE_DIRTY": (
        "running the tests leaves the working tree unchanged",
        ("Ignore the files the tests write (.gitignore) or stop the tests writing them.",),
    ),
    "COMMAND_FAILURE.POST_RUN_TESTS_FAILING": (
        "the tests still pass after the agent's change (no more failures than the baseline)",
        (
            "The agent's change broke or did not satisfy the tests; the failing output is "
            "above. Resume to let the agent correct it, or fix the tests if they are wrong.",
        ),
    ),
    "COMMAND_FAILURE.HARNESS_COMMAND_FAILING": (
        "the coding command exits with code 0",
        ("Read the agent output above for the command that failed.",),
    ),
    "COMMAND_FAILURE.GIT_COMMAND": (
        "the git command succeeds",
        ("The git error is in the output above; fix the repository state, then resume.",),
    ),
    "POLICY_VIOLATION.FORBIDDEN_PATH": (
        "the agent changes only paths the change-path policy allows",
        (
            "The listed paths are outside policy. Do not widen the policy to fit the change; "
            "revise the story or design so the work stays in allowed paths.",
        ),
    ),
    "POLICY_VIOLATION.PROTECTED_BRANCH": (
        "the run targets a feature branch, never a protected one",
        ("Fix the branch configuration; protected branches are never pushed to.",),
    ),
    "POLICY_VIOLATION.INTEGRITY": (
        "the workspace passes the integrity check (no tampering, no forbidden files)",
        ("Review the findings above before doing anything else; treat the agent run as suspect.",),
    ),
    "POLICY_VIOLATION.SECURITY": (
        "the run stays inside the security policy",
        ("Review the violation above; this is never retried automatically.",),
    ),
    "INVALID_STATE.UNSPECIFIED": (
        "the workflow is in a state that allows this step",
        ("Check the workflow's state (/trace); the step was started at the wrong time.",),
    ),
    "INVALID_INPUT.UNSPECIFIED": (
        "every input and setting the step needs is valid",
        ("Correct the input or configuration named in the message, then resume.",),
    ),
    "INTERRUPTED.UNSPECIFIED": (
        "the run is allowed to finish",
        ("The process was stopped or crashed. Resume to run it again from the last checkpoint.",),
    ),
    "UNKNOWN.UNSPECIFIED": (
        "the step completes without an unexpected error",
        (
            "This failure is not classified. The traceback above is the best lead; "
            "please report it so it can get a rule of its own.",
        ),
    ),
}
DEFAULT_GUIDE: tuple[str, tuple[str, ...]] = (
    "the step completes",
    ("Read the message and output above, then decide whether to resume.",),
)

_FAILING_CI = frozenset({"failed", "error", "timed_out", "rejected"})


# ----- the traceback ------------------------------------------------------------------------


def format_traceback(
    exc: BaseException,
    scrub: Callable[[str], str] = redact_secrets,
    *,
    limit: int = MAX_TRACEBACK_CHARS,
) -> str:
    """The exception's full traceback with its cause chain, redacted and size-limited.

    The head (where the chain starts) and the tail (the exception that ended the run) are both
    kept; the middle is cut when the text is longer than ``limit``. Never raises.
    """
    try:
        text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
        text = scrub(text)
    except Exception:  # noqa: BLE001 - a report about a failure must not become a second one
        return f"{type(exc).__name__}: (the traceback could not be formatted)"
    if len(text) <= limit:
        return text
    head = limit // 3
    tail = limit - head
    return f"{text[:head]}\n... [{len(text) - limit} characters omitted] ...\n{text[-tail:]}"


# ----- small helpers --------------------------------------------------------------------------


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list | tuple) else []


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _tail(text: str, lines: int = MAX_OUTPUT_LINES, chars: int = MAX_OUTPUT_CHARS) -> str:
    """The end of ``text``: where a failing command says why."""
    stripped = text.strip("\n")
    kept = stripped.splitlines()
    omitted = max(0, len(kept) - lines)
    out = "\n".join(kept[-lines:])
    if len(out) > chars:
        out = out[-chars:]
        omitted = omitted or 1
    return f"... ({omitted} earlier lines not shown)\n{out}" if omitted else out


def _count(value: Any) -> str:
    return "unknown" if value is None else str(value)


def _tests_text(tests: Mapping[str, Any]) -> str:
    verdict = "passed" if tests.get("passed") else "FAILED"
    status = tests.get("status")
    extra = "" if status in (None, "COMPLETED") else f", sandbox status {status}"
    head = f"{verdict} (exit code {_count(tests.get('exit_code'))}{extra}"
    counts = [tests.get("tests_passed"), tests.get("tests_failed"), tests.get("tests_errors")]
    if all(c is None for c in counts):  # only pytest output is parsed: other runners give none
        return head + ")"
    return (
        f"{head}; {_count(counts[0])} passed, {_count(counts[1])} failed, "
        f"{_count(counts[2])} errors)"
    )


def _row(check: str, expected: str, actual: str, ok: bool) -> dict[str, Any]:
    return {"check": check, "expected": expected, "actual": actual, "ok": ok}


def _capped(items: Sequence[Any]) -> list[str]:
    shown = [str(i) for i in items[:MAX_LIST_ITEMS]]
    if len(items) > MAX_LIST_ITEMS:
        shown.append(f"... and {len(items) - MAX_LIST_ITEMS} more")
    return shown


# ----- the builder: an engineering run ----------------------------------------------------------


def build_failure_report(
    run: Mapping[str, Any],
    *,
    logs: Mapping[str, Any] | None = None,
    max_resumes: int | None = None,
    workflow_id: str | None = None,
    run_artefact_id: str | None = None,
) -> dict[str, Any] | None:
    """The report for a failed ``ENGINEERING_RUN`` record; ``None`` when the run did not fail."""
    if run.get("status") != "FAILED":
        return None
    failure = _mapping(run.get("failure"))
    diagnostics = _mapping(failure.get("diagnostics")) or _mapping(run.get("error_details"))
    phase = _text(run.get("failed_phase") or failure.get("step")) or "unknown"
    category = _text(failure.get("category") or run.get("error_category")) or "UNKNOWN"
    reason = _text(failure.get("reason")) or "UNSPECIFIED"
    rule = f"{category}.{reason}"
    expected_text, guide_steps = GUIDE.get(rule, DEFAULT_GUIDE)
    message = _text(failure.get("message") or run.get("error_message")) or "no message was stored"
    action = _text(failure.get("recommended_action")) or "HUMAN_INTERVENTION"

    activity = _agent_activity(logs)
    comparisons = _comparisons(run, phase, category, diagnostics, message)
    differences = _differences(run, diagnostics)
    differences += _timeout_differences(run, category, message, diagnostics, activity)
    harness = _mapping(run.get("harness"))
    retries = _mapping(run.get("retries"))
    resume = _mapping(run.get("resume"))

    report: dict[str, Any] = {
        "schema": SCHEMA,
        "kind": "engineering",
        "workflow_id": workflow_id,
        "run_id": run.get("run_id"),
        "iteration": run.get("iteration"),
        "headline": (
            f"Engineering failed at '{PHASE_LABELS.get(phase, phase)}': "
            f"{_rule_summary(category, reason, message)}"
        ),
        "what": {
            "phase": phase,
            "phase_label": PHASE_LABELS.get(phase, phase),
            "phase_number": _PHASE_ORDER[phase] + 1 if phase in _PHASE_ORDER else None,
            "phase_total": len(PHASES),
            "category": category,
            "reason": reason,
            "rule": rule,
            "policy_rule_id": failure.get("rule_id") or run.get("error_rule_id"),
            "source_category": failure.get("source_category") or run.get("error_category"),
            "cause": failure.get("cause"),
            "message": message,
            "retryable": bool(failure.get("retryable")),
            "retries_exhausted": bool(failure.get("retries_exhausted")),
            "recommended_action": action,
            "needs_human_intervention": bool(failure.get("needs_human_intervention")),
        },
        "expected": expected_text,
        "actual": message,
        "timeline": _timeline(run, phase),
        "comparisons": comparisons,
        "differences": differences,
        "attempts": _attempts(run, failure),
        "retries": {
            "total": retries.get("total", 0),
            "budget_limit": retries.get("budget_limit"),
            "budget_used": retries.get("budget_used"),
            "stopped": diagnostics.get("retry_stopped"),
        },
        "resume": _resume_info(resume, max_resumes),
        "agent_activity": activity,
        "output": _outputs(run, logs, phase, diagnostics, skip_stdout=activity is not None),
        "traceback": run.get("error_traceback") or None,
        "traceback_note": _traceback_note(run, category),
        "next_steps": _next_steps(
            guide_steps, action, failure, resume, max_resumes, diagnostics.get("retry_stopped")
        ),
        "evidence": _evidence(run, harness, run_artefact_id),
        "spent": dict(_mapping(run.get("spent"))),
        "recording_problems": _sequence(run.get("handler_errors")),
    }
    return report


def _rule_summary(category: str, reason: str, message: str) -> str:
    rule = RULES.get(f"{category}.{reason}")
    return rule.summary if rule is not None else message[:120]


def _timeline(run: Mapping[str, Any], failed_phase: str) -> list[dict[str, Any]]:
    if failed_phase not in _PHASE_ORDER:
        return []
    failed_at = _PHASE_ORDER[failed_phase]
    details = {
        "baseline": _mapping(run.get("baseline_tests")),
        "post_run_tests": _mapping(run.get("post_run_tests")),
    }
    rows = []
    for name, label in PHASES:
        index = _PHASE_ORDER[name]
        if index < failed_at:
            result = "completed"
            tests = details.get(name)
            note = _tests_text(tests) if tests else ""
        elif index == failed_at:
            result, note = "failed", _text(run.get("error_message"))[:200]
        else:
            result, note = "not reached", ""
        rows.append({"phase": name, "label": label, "result": result, "note": note})
    return rows


_TIMEOUT_LIMIT = re.compile(r"exceeded the (\d+)s timeout")


def _timeout_limit(message: str) -> int | None:
    found = _TIMEOUT_LIMIT.search(message)
    return int(found.group(1)) if found else None


def _agent_activity(logs: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """What the coding agent did, from its stored event stream (OpenCode's JSON lines).

    The stream is kept from its end when it was too long, so the first events may be missing;
    times are counted from the first event that is there. ``None`` when the log is not an
    event stream (another harness, or nothing stored).
    """
    stdout = _text(_mapping(logs).get("harness_stdout"))
    events: list[Mapping[str, Any]] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("timestamp"), int | float):
            events.append(event)
    if not events:
        return None
    start = events[0]["timestamp"]
    tools: list[dict[str, Any]] = []
    last_message = ""
    for event in events:
        part = _mapping(event.get("part"))
        if event.get("type") == "tool_use":
            state = _mapping(part.get("state"))
            args = _mapping(state.get("input"))
            took = _mapping(state.get("time"))
            seconds = (took.get("end", 0) - took.get("start", 0)) / 1000 if took else None
            target = args.get("command") or args.get("filePath") or args.get("pattern") or ""
            tools.append(
                {
                    "at_seconds": round((event["timestamp"] - start) / 1000, 1),
                    "tool": _text(part.get("tool")),
                    "status": _text(state.get("status")),
                    "seconds": None if seconds is None else round(seconds, 1),
                    "target": " ".join(_text(target).split())[:140],
                }
            )
        elif event.get("type") == "text" and _text(part.get("text")).strip():
            last_message = _text(part["text"]).strip()
    return {
        "events": len(events),
        "span_seconds": round((events[-1]["timestamp"] - start) / 1000, 1),
        "last_event": _text(events[-1].get("type")),
        "tool_calls": len(tools),
        "tools": tools[-MAX_LIST_ITEMS:],
        "slowest": sorted(
            (t for t in tools if t["seconds"] is not None), key=lambda t: -t["seconds"]
        )[:3],
        "last_message": last_message[:600],
    }


def _timeout_differences(
    run: Mapping[str, Any],
    category: str,
    message: str,
    diagnostics: Mapping[str, Any],
    activity: Mapping[str, Any] | None,
) -> list[str]:
    out: list[str] = []
    if category == "TIMEOUT":
        limit = _timeout_limit(message)
        took = diagnostics.get("duration_seconds") or _mapping(run.get("harness")).get(
            "duration_seconds"
        )
        if limit and took:
            out.append(f"The agent was allowed {limit}s and was still working after {took}s.")
        slow = [t for t in _sequence(_mapping(activity).get("slowest")) if t["seconds"] >= 30]
        if slow:
            out.append(
                "Slowest commands the agent ran: "
                + "; ".join(f"{t['target'] or t['tool']} ({t['seconds']}s)" for t in slow)
            )
    stopped = diagnostics.get("retry_stopped")
    if stopped:
        out.append(f"No automatic retry was made: {stopped}.")
    written = sorted(
        {
            t["target"]
            for t in _sequence(_mapping(activity).get("tools"))
            if t["tool"] in ("edit", "write") and t["target"]
        }
    )
    if written and not run.get("patch_preserved"):
        out.append(
            f"The agent edited {', '.join(_capped(written))} but no patch of its work was kept, "
            "so those edits cannot be recovered from this record."
        )
    return out


def _comparisons(
    run: Mapping[str, Any],
    phase: str,
    category: str,
    diagnostics: Mapping[str, Any],
    message: str = "",
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    baseline = _mapping(run.get("baseline_tests"))
    if baseline:
        rows.append(
            _row(
                "Repository tests before the agent",
                "passed: exit code 0",
                _tests_text(baseline),
                bool(baseline.get("passed")),
            )
        )
    harness = _mapping(run.get("harness"))
    if harness:
        status, exit_code = harness.get("status"), harness.get("exit_code")
        actual = f"status {_text(status)}, exit code {_count(exit_code)}"
        if harness.get("failure_reason"):
            actual += f", reason: {_text(harness['failure_reason'])[:200]}"
        rows.append(
            _row(
                "Coding agent",
                "status SUCCESS, exit code 0",
                actual,
                status == "SUCCESS" and exit_code in (0, None),
            )
        )
    reported = _sequence(harness.get("changed_files"))
    git = _sequence(run.get("changed_files"))
    if "only_in_git" in diagnostics or "only_reported" in diagnostics:
        rows.append(
            _row(
                "Files the agent reported vs files git shows",
                "the same set of files",
                f"{len(reported)} reported, {len(git)} in git",
                False,
            )
        )
    if category == "NO_CHANGES":
        rows.append(_row("Files changed", "at least one file", "no file was changed", False))
    limit_seconds = _timeout_limit(message)
    if category == "TIMEOUT" and limit_seconds:
        took = diagnostics.get("duration_seconds") or harness.get("duration_seconds")
        rows.append(
            _row(
                "Time the agent needed",
                f"done within {limit_seconds}s (OPENCODE_TIMEOUT_SECONDS)",
                f"killed after {took}s, still working" if took else "killed at the limit",
                False,
            )
        )
    if diagnostics.get("retry_stopped"):
        rows.append(
            _row(
                "Automatic retry",
                "the failed attempt is undone and the agent runs again",
                f"not done: {diagnostics['retry_stopped']}",
                False,
            )
        )
    for check in _sequence(run.get("policy_checks")):
        check = _mapping(check)
        violations = _sequence(check.get("violations"))
        rows.append(
            _row(
                f"Policy check ({_text(check.get('stage')) or 'after the agent'})",
                "no forbidden path touched, workspace integrity intact",
                "passed"
                if check.get("passed")
                else f"{len(violations)} violation(s), {check.get('integrity_findings') or 0} "
                "integrity finding(s)",
                bool(check.get("passed")),
            )
        )
    post = _mapping(run.get("post_run_tests"))
    if post:
        base_failed = baseline.get("tests_failed") if baseline else None
        limit = (
            f"no more than {base_failed} failed (the baseline)" if base_failed else "none failed"
        )
        rows.append(
            _row(
                "Repository tests after the agent",
                f"passed: exit code 0, {limit}",
                _tests_text(post),
                bool(post.get("passed")),
            )
        )
    if phase in ("commit", "push"):
        rows.append(
            _row(
                "Commit",
                "the change is committed on the feature branch",
                f"commit {run.get('commit_sha') or 'none'}",
                bool(run.get("commit_sha")),
            )
        )
    if phase == "push":
        rows.append(
            _row(
                "Push",
                "the branch is on the remote at the commit",
                f"pushed={bool(run.get('pushed'))}, "
                f"remote sha {run.get('remote_branch_sha') or 'none'}",
                bool(run.get("pushed")),
            )
        )
    return rows


def _differences(run: Mapping[str, Any], diagnostics: Mapping[str, Any]) -> list[str]:
    """The specifics behind the rows that did not match: the files, paths and numbers."""
    out: list[str] = []
    only_git = _sequence(diagnostics.get("only_in_git"))
    only_reported = _sequence(diagnostics.get("only_reported"))
    if only_git:
        out.append(f"Changed in git but not reported by the agent: {', '.join(_capped(only_git))}")
    if only_reported:
        out.append(
            f"Reported by the agent but not changed in git: {', '.join(_capped(only_reported))}"
        )
    reported_exit = diagnostics.get("reported_exit_code")
    if reported_exit not in (None, 0):
        out.append(f"The agent reported success but its exit code was {reported_exit}.")
    for problem in _sequence(diagnostics.get("problems")):
        if not (only_git or only_reported) or "exit code" in str(problem):
            out.append(str(problem))
    for check in _sequence(run.get("policy_checks")):
        for violation in _sequence(_mapping(check).get("violations")):
            out.append(f"Policy violation: {violation}")
    violations = _sequence(diagnostics.get("violations"))
    shown = {line for line in out}
    for violation in violations:
        line = f"Policy violation: {violation}"
        if line not in shown:
            out.append(line)
    baseline, post = _mapping(run.get("baseline_tests")), _mapping(run.get("post_run_tests"))
    if baseline and post:
        for key, label in (("tests_failed", "failing"), ("tests_passed", "passing")):
            before, after = baseline.get(key), post.get(key)
            if before is not None and after is not None and before != after:
                out.append(f"Tests {label}: {before} before the agent, {after} after.")
    return out


def _attempts(run: Mapping[str, Any], failure: Mapping[str, Any]) -> list[dict[str, Any]]:
    attempts = _sequence(_mapping(run.get("retries")).get("attempts")) or _sequence(
        failure.get("attempts")
    )
    return [dict(_mapping(a)) for a in attempts]


def _resume_info(resume: Mapping[str, Any], max_resumes: int | None) -> dict[str, Any]:
    number = int(resume.get("number") or 0)
    return {
        "resumed_times": number,
        "limit": max_resumes,
        "remaining": None if max_resumes is None else max(0, max_resumes - number),
        "previous_run_artefact_id": resume.get("previous_run_artefact_id"),
    }


def _outputs(
    run: Mapping[str, Any],
    logs: Mapping[str, Any] | None,
    phase: str,
    diagnostics: Mapping[str, Any],
    *,
    skip_stdout: bool = False,
) -> list[dict[str, str]]:
    """The output that explains the failure: the failing step's own log first."""
    stored = _mapping(logs)
    found: list[dict[str, str]] = []

    def add(name: str, text: Any) -> None:
        body = _text(text).strip()
        if body and all(item["name"] != name for item in found):
            found.append({"name": name, "text": _tail(body)})

    wanted = {
        "setup": ("setup",),
        "baseline": ("baseline",),
        "post_run_tests": ("post_run_tests",),
        "harness": ("harness_stderr", "harness_stdout"),
        "policy_check": ("harness_stderr",),
    }.get(phase, ())
    for key in wanted:
        if skip_stdout and key == "harness_stdout":
            continue  # an event stream: "what the agent was doing" shows it in readable form
        add(f"{key} (stored log)", stored.get(key))
    if (
        found or skip_stdout
    ):  # the stored log is the full output; the short tails below would only repeat it
        return found
    if phase == "baseline":
        add("baseline test output", _mapping(run.get("baseline_tests")).get("output_tail"))
    if phase == "post_run_tests":
        add("post-run test output", _mapping(run.get("post_run_tests")).get("output_tail"))
    add("stderr (end)", diagnostics.get("stderr_tail"))
    add("stdout (end)", diagnostics.get("stdout_tail"))
    return found


def _traceback_note(run: Mapping[str, Any], category: str) -> str | None:
    if run.get("error_traceback"):
        return None
    if category == "INTERRUPTED":
        return "No traceback: the process was stopped or crashed before it could record one."
    if run.get("secret_scan_hit"):
        return "The traceback was dropped because the secret scan found a credential in it."
    return "No traceback was stored: this run was recorded before tracebacks were kept."


def _next_steps(
    guide_steps: Sequence[str],
    action: str,
    failure: Mapping[str, Any],
    resume: Mapping[str, Any],
    max_resumes: int | None,
    retry_stopped: Any = None,
) -> list[str]:
    steps = list(guide_steps)
    if retry_stopped:
        steps.append(
            f"The run did not start the agent again by itself ({retry_stopped}). Resuming does: "
            "it starts from a fresh clone, so nothing of the failed attempt is carried over."
        )
    number = int(resume.get("number") or 0)
    if max_resumes is not None and number >= max_resumes:
        steps.append(
            f"This iteration was already resumed {number} time(s); the limit is {max_resumes} "
            "(engineering.max_resumes in policies/retry_policy.yaml). It cannot be resumed again: "
            "fix the cause and start a new run, or ask for the limit to be raised."
        )
    elif action == "RETRY" and not failure.get("retries_exhausted"):
        steps.append("A plain resume should be enough: the failure is transient.")
    elif action == "RETRY":
        steps.append("The automatic retries ran out. A human decides whether to resume.")
    elif action in ("HUMAN_INTERVENTION", "ABORT"):
        steps.append(
            "This failure needs a human: resuming asks for your name and a reason, "
            "which are recorded on the resume."
        )
    return steps


def _evidence(
    run: Mapping[str, Any], harness: Mapping[str, Any], run_artefact_id: str | None
) -> dict[str, Any]:
    trace = _mapping(run.get("traceability"))
    return {
        "branch": run.get("branch"),
        "commit_sha": run.get("commit_sha"),
        "pushed": run.get("pushed"),
        "changed_files": _capped(_sequence(run.get("changed_files"))),
        "patch_preserved": bool(run.get("patch_preserved")),
        "last_valid_state": run.get("last_valid_state"),
        "run_artefact_id": run_artefact_id,
        "story_artefact_id": trace.get("story_artefact_id"),
        "design_artefact_id": trace.get("design_artefact_id"),
        "context_manifest_id": trace.get("context_manifest_id"),
        "agent_execution_id": trace.get("agent_execution_id"),
        "model": f"{harness.get('provider')}/{harness.get('model')}" if harness else None,
        "test_command": _sequence(_mapping(run.get("repository")).get("test_command")),
    }


# ----- the builder: the CI gate -------------------------------------------------------------


def build_ci_failure_report(
    ci: Mapping[str, Any], *, run: Mapping[str, Any] | None = None, workflow_id: str | None = None
) -> dict[str, Any] | None:
    """The report for a CI result whose required checks did not pass; ``None`` when they all
    passed (failed optional checks are warnings, not a CI failure)."""
    failing = []
    for check in _sequence(ci.get("checks")):
        check = _mapping(check)
        if check.get("status") in ("passed", "skipped"):
            continue
        output = []
        for stream in ("stdout", "stderr"):
            text = _text(_mapping(check.get(stream)).get("text")).strip()
            if text:
                output.append({"name": stream, "text": _tail(text)})
        exit_code = check.get("exit_code")
        failing.append(
            {
                "name": _text(check.get("name")),
                "required": bool(check.get("required")),
                "status": _text(check.get("status")),
                "expected": "status passed, exit code 0",
                "actual": f"status {_text(check.get('status'))}, exit code {_count(exit_code)}",
                "reason": _text(check.get("failure_reason")) or None,
                "duration_seconds": check.get("duration_seconds"),
                "output": output,
            }
        )
    required = [str(c["name"]) for c in failing if c["required"]]
    # Optional checks that failed are warnings: they never stop the gate, so a result whose
    # required checks all passed is not a CI failure, however many optional ones warned.
    if not required and ci.get("status") not in _FAILING_CI:
        return None
    counts = _mapping(ci.get("counts"))
    return {
        "schema": CI_SCHEMA,
        "kind": "ci",
        "workflow_id": workflow_id,
        "run_id": (run or {}).get("run_id"),
        "iteration": ci.get("iteration"),
        "headline": (
            f"CI failed: {len(failing)} of {_count(counts.get('total'))} check(s) did not pass"
            + (f" ({', '.join(required)} required)" if required else "")
        ),
        "failing_checks": failing,
        "counts": dict(counts),
        "differences": [
            f"{c['name']}: expected {c['expected']}; got {c['actual']}" for c in failing
        ],
        "next_steps": [
            "Read each failing check's output above; the commands are the repository's own.",
            "If the code is wrong, the correction loop sends it back to Engineering; if the "
            "check is wrong or the sandbox cannot run it, fix the validation configuration.",
        ],
    }
