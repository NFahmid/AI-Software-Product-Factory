"""The runtime host check: scenarios on the head and the base code, judged (WS4, Phase 2).

For a repository whose validation config has a ``runtime`` section, the design's scenarios with
``runtime_steps`` are run by ``runner_script.py`` inside the sandbox (no network), first on the
change (head), then on the base production code (the change's production files put back, as in
``tests_on_base``). Findings:

* ``RT-01`` the program did not start, or a server exited during a scenario (a crash);
* ``RT-02`` a step did not finish within ``hang_seconds`` (a hang);
* ``RT-03`` a line matching ``error_patterns`` appeared in the program's output;
* ``RT-04`` an expectation of the scenario (``expect_text``, ``expect_absent``, ``expect_status``)
  was not met on the head;
* ``RT-10`` a ``preserved_behaviour`` scenario behaves differently on the head than on the base,
  and the story did not declare that change (an undeclared behaviour change: one MR removed
  navigation that had worked across chapters);
* ``RT-11`` a ``new_behaviour`` scenario behaves the same on the base: it does not show the change.

Advisory by default (``policies/quality_gates.yaml``: ``behaviour_diff``).
"""

from __future__ import annotations

import json
import re
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.schemas.ci_result import CheckKind, CheckStatus, CiFailureCategory
from gtaf_factory.validation_engine.checks.diff_hygiene import Finding
from gtaf_factory.validation_engine.checks.gates import GateMode
from gtaf_factory.validation_engine.models import CheckResult

logger = get_logger(__name__)

CHECK_NAME = "runtime"
COMMAND = "factory: the design's scenarios, run on the change and on the base code"
SCRIPT = Path(__file__).with_name("runner_script.py")
WORK_DIR = Path(".git") / "ai-factory"
BEGIN, END = "@@RUNTIME-TRACE-BEGIN@@", "@@RUNTIME-TRACE-END@@"

#: ``(argv, workspace) -> (exit_code, output)``, run by the caller in the sandbox.
RunInSandbox = Callable[[list[str], Path], tuple[int | None, str]]


def scenarios_from_design(design: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The design's scenarios that have runtime steps: ``{id, intent, steps}``."""
    out: list[dict[str, Any]] = []
    for scenario in (design or {}).get("test_scenarios") or []:
        if isinstance(scenario, Mapping) and scenario.get("runtime_steps"):
            out.append(
                {
                    "id": str(scenario.get("scenario_id") or f"S{len(out) + 1}"),
                    "intent": scenario.get("intent"),
                    "steps": [dict(s) for s in scenario["runtime_steps"] if isinstance(s, Mapping)],
                }
            )
    return out


def parse_trace(output: str) -> dict[str, Any] | None:
    start, end = output.find(BEGIN), output.find(END)
    if start < 0 or end < start:
        return None
    try:
        trace = json.loads(output[start + len(BEGIN) : end])
    except ValueError:
        return None
    return trace if isinstance(trace, dict) else None


def _finding(
    rule: str, path: str, message: str, fix: str, blocking: bool, snippet: str = ""
) -> Finding:
    return Finding(
        rule=rule,
        blocking=blocking,
        path=path,
        line=0,
        message=message,
        fix=fix,
        snippet=snippet[:160],
    )


def evaluate(
    trace: Mapping[str, Any] | None,
    error_patterns: Sequence[str],
    *,
    blocking: bool,
) -> list[Finding]:
    """RT-01..RT-04 for one trace (the head run)."""
    if trace is None:
        return [
            _finding(
                "RT-01",
                "runtime",
                "the scenario runner produced no trace",
                "Check the runtime section of the validation config.",
                blocking,
            )
        ]
    findings: list[Finding] = []
    if not trace.get("started"):
        findings.append(
            _finding(
                "RT-01",
                "runtime",
                "the program did not start (port never opened)",
                "Make the start command work offline in the sandbox.",
                blocking,
                str(trace.get("server_log") or "")[-160:],
            )
        )
    patterns = [re.compile(p) for p in error_patterns]
    logs = [str(trace.get("server_log") or "")]
    for scenario in trace.get("scenarios") or []:
        sid = str(scenario.get("id"))
        last_status: Any = None
        last_text = ""
        for step in scenario.get("steps") or []:
            if "server_exited" in step:
                findings.append(
                    _finding(
                        "RT-01",
                        sid,
                        f"the server exited during the scenario (code {step['server_exited']})",
                        "Fix the crash; the server log is in the check output.",
                        blocking,
                    )
                )
            if step.get("timed_out"):
                findings.append(
                    _finding(
                        "RT-02",
                        sid,
                        f"step '{step.get('action')} {step.get('target')}' did not finish "
                        "in time (hang)",
                        "Find what blocks (an un-awaited write, a lock, an endless load) "
                        "and fix it.",
                        blocking,
                    )
                )
            if step.get("action") in {"request", "run"}:
                last_status = step.get("status", step.get("exit_code"))
                last_text = str(step.get("text") or "")
                logs.append(last_text)
            elif step.get("action") == "expect_text" and str(step.get("value")) not in last_text:
                findings.append(
                    _finding(
                        "RT-04",
                        sid,
                        f"expected text {step.get('value')!r} is not in the response",
                        "Make the scenario's expectation hold.",
                        blocking,
                        last_text,
                    )
                )
            elif (
                step.get("action") == "expect_absent"
                and str(step.get("value"))
                and str(step.get("value")) in last_text
            ):
                findings.append(
                    _finding(
                        "RT-04",
                        sid,
                        f"text {step.get('value')!r} should not be in the response",
                        "Make the scenario's expectation hold.",
                        blocking,
                        last_text,
                    )
                )
            elif step.get("action") == "expect_status" and str(last_status) != str(
                step.get("value")
            ):
                findings.append(
                    _finding(
                        "RT-04",
                        sid,
                        f"expected status {step.get('value')}, got {last_status}",
                        "Make the scenario's expectation hold.",
                        blocking,
                    )
                )
    for text in logs:
        for pattern in patterns:
            match = pattern.search(text)
            if match:
                findings.append(
                    _finding(
                        "RT-03",
                        "runtime",
                        f"error output matched {pattern.pattern!r}",
                        "Fix the error the program logs.",
                        blocking,
                        match.group(0),
                    )
                )
                break
    return findings


def _signature(scenario: Mapping[str, Any]) -> list[tuple[Any, str]]:
    """What a scenario showed, step by step (status and normalised text), to compare two runs."""
    out = []
    for step in scenario.get("steps") or []:
        if step.get("action") in {"request", "run"}:
            text = re.sub(r"\s+", " ", str(step.get("text") or "")).strip()
            text = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+Z?", "<time>", text)
            out.append((step.get("status", step.get("exit_code")), text[:500]))
    return out


def behaviour_diff(
    head: Mapping[str, Any] | None,
    base: Mapping[str, Any] | None,
    scenarios: Sequence[Mapping[str, Any]],
    declared_targets: Sequence[str],
    *,
    blocking: bool,
) -> list[Finding]:
    """RT-10/RT-11 from the head and base traces of the same scenarios."""
    if head is None or base is None:
        return []
    head_by = {str(s.get("id")): s for s in head.get("scenarios") or []}
    base_by = {str(s.get("id")): s for s in base.get("scenarios") or []}
    declared = " ".join(declared_targets).lower()
    findings: list[Finding] = []
    for scenario in scenarios:
        sid = str(scenario["id"])
        if sid not in head_by or sid not in base_by:
            continue
        same = _signature(head_by[sid]) == _signature(base_by[sid])
        if (
            scenario.get("intent") == "preserved_behaviour"
            and not same
            and sid.lower() not in declared
        ):
            findings.append(
                _finding(
                    "RT-10",
                    sid,
                    "behaves differently on the change than on the base code, and the story "
                    "declares no such change",
                    "Keep the existing behaviour, or declare the change in the story's "
                    "behaviour_changes.",
                    blocking,
                )
            )
        if scenario.get("intent") == "new_behaviour" and same:
            findings.append(
                _finding(
                    "RT-11",
                    sid,
                    "behaves the same on the base code: the scenario does not show the change",
                    "Make the scenario exercise what the story adds.",
                    blocking,
                )
            )
    return findings


def run_scenarios(
    repo: Path,
    spec: Mapping[str, Any],
    run_in_sandbox: RunInSandbox,
) -> dict[str, Any] | None:
    """Copy the runner and the scenario spec into the checkout's ``.git`` and run them."""
    work = repo / WORK_DIR
    work.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SCRIPT, work / "runtime_runner.py")
    (work / "runtime_spec.json").write_text(json.dumps(spec), encoding="utf-8")
    _, output = run_in_sandbox(
        [
            "python3",
            f"{WORK_DIR.as_posix()}/runtime_runner.py",
            f"{WORK_DIR.as_posix()}/runtime_spec.json",
        ],
        repo,
    )
    return parse_trace(output)


def _result(
    status: CheckStatus,
    *,
    required: bool,
    started: datetime,
    clock: float,
    stdout: str = "",
    reason: str | None = None,
) -> CheckResult:
    failed = status is CheckStatus.FAILED
    return CheckResult(
        name=CHECK_NAME,
        kind=CheckKind.TEST,
        command=COMMAND,
        required=required,
        timeout_seconds=600,
        status=status,
        exit_code=None if status is CheckStatus.SKIPPED else (1 if failed else 0),
        started_at=started,
        ended_at=datetime.now(UTC),
        duration_seconds=time.monotonic() - clock,
        stdout=stdout,
        failure_category=CiFailureCategory.TEST_FAILURE if failed else None,
        failure_reason=reason,
    )


def runtime_check(
    *,
    mode: GateMode,
    runtime: Mapping[str, Any] | None,
    design: Mapping[str, Any] | None,
    story: Mapping[str, Any] | None,
    run_in_sandbox: RunInSandbox | None,
    base_branch: str | None,
    base_candidates: Sequence[str | None] = (),
):  # -> HostCheck | None
    """The runtime host check, or ``None`` when off, not configured or without a runner."""
    if mode is GateMode.OFF or not runtime or run_in_sandbox is None:
        return None
    required = mode is GateMode.BLOCKING
    scenarios = scenarios_from_design(design)
    declared = [str(c.get("target") or "") for c in (story or {}).get("behaviour_changes") or []]

    def host_check(repo: Path) -> tuple[CheckResult, list[dict[str, Any]]] | None:
        from gtaf_factory.orchestrator.ui_check.service import resolve_base
        from gtaf_factory.validation_engine.checks.tests_on_base import _BaseProduction, _changes

        started, clock = datetime.now(UTC), time.monotonic()
        if not scenarios:
            return _result(
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason="skipped: the design has no scenario with runtime_steps",
            ), []
        spec = {**dict(runtime), "scenarios": scenarios}
        try:
            head = run_scenarios(repo, spec, run_in_sandbox)
            base_trace = None
            base = resolve_base(repo, list(base_candidates), base_branch)
            if base is not None:
                with _BaseProduction(repo, base, _changes(repo, base)):
                    base_trace = run_scenarios(repo, spec, run_in_sandbox)
        except Exception as exc:  # noqa: BLE001 - a broken runner must not fail CI on its own
            logger.exception("runtime check could not run")
            return _result(
                CheckStatus.SKIPPED,
                required=False,
                started=started,
                clock=clock,
                reason=f"skipped: the scenarios could not run ({type(exc).__name__})",
            ), []
        findings = evaluate(head, list(runtime.get("error_patterns") or []), blocking=required)
        findings += behaviour_diff(head, base_trace, scenarios, declared, blocking=required)
        lines = [f"{f.rule} {f.path}: {f.message}" for f in findings]
        lines.append(
            f"runtime: {len(scenarios)} scenario(s), base compared: {base_trace is not None}"
        )
        status = CheckStatus.FAILED if findings else CheckStatus.PASSED
        reason = (
            f"{len(findings)} runtime finding(s)"
            + ("" if required else " (advisory: reported, not blocking)")
            if findings
            else None
        )
        return _result(
            status,
            required=required,
            started=started,
            clock=clock,
            stdout="\n".join(lines),
            reason=reason,
        ), [f.as_dict() for f in findings]

    return host_check
