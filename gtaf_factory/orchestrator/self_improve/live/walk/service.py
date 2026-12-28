"""The acceptance walk: a model writes browser steps per acceptance criterion, a fixed runner walks
them on the running demo app, and failed criteria get one more try with what happened.

Ported from the earlier live check (attempts: write, re-write with feedback, last try) and wired to
the demo copy: the browser container reaches a local app through the host network (or
``host.docker.internal`` under Docker Desktop) and a remote app through an ssh tunnel. Every model
call is charged to the evaluation's ``CostBudget``.
"""

from __future__ import annotations

import socket
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMRole
from gtaf_factory.orchestrator.self_improve.budget import CostBudget
from gtaf_factory.orchestrator.self_improve.config import SelfImproveSettings
from gtaf_factory.orchestrator.self_improve.live.walk.executor import (
    CriterionOutcome,
    WalkExecutor,
    WalkOutcome,
    browser_base_url,
    docker_network_mode,
)
from gtaf_factory.orchestrator.self_improve.live.walk.plan import WalkPlan, parse_plan
from gtaf_factory.prompts.walk import (
    CURRENT_PROMPT_VERSION,
    render_system_prompt,
    render_user_prompt,
)

if TYPE_CHECKING:
    from gtaf_factory.orchestrator.self_improve.dossier import WorkflowDossier
    from gtaf_factory.orchestrator.self_improve.judge import CodeView
    from gtaf_factory.orchestrator.self_improve.live.demo_config import DemoConfig
    from gtaf_factory.orchestrator.self_improve.live.service import LiveSession

AGENT_TYPE = "live_walk"
MAX_ATTEMPTS = 3
MAX_CRITERIA = 12


@dataclass
class WalkCall:
    model: str
    ok: bool
    error: str = ""
    responses: list[LLMResponse] = field(default_factory=list)

    @property
    def cost_usd(self) -> float:
        return sum(r.estimated_cost_usd or 0.0 for r in self.responses)


@dataclass
class WalkResult:
    criteria: dict[int, CriterionOutcome] = field(default_factory=dict)
    not_walked: list[int] = field(default_factory=list)
    attempts: int = 0
    calls: list[WalkCall] = field(default_factory=list)
    error: str = ""
    prompt_version: str = CURRENT_PROMPT_VERSION

    @property
    def screenshots(self) -> list[Path]:
        return [s for c in self.criteria.values() for s in c.screenshots]

    @property
    def cost_usd(self) -> float:
        return sum(c.cost_usd for c in self.calls)


class WalkWriter:
    def __init__(
        self,
        llm_for: Callable[[str], LLMProvider],
        *,
        app_description: str = "a web app",
        budget: CostBudget | None = None,
        temperature: float = 0.0,
    ) -> None:
        self._llm_for = llm_for
        self._app = app_description
        self._budget = budget
        self._temperature = temperature

    def write(
        self,
        *,
        model: str,
        criteria: list[str],
        labels: list[str],
        routes: list[str],
        changed_files: list[str],
        diff_excerpt: str,
        feedback: str | None = None,
    ) -> tuple[WalkPlan | None, WalkCall]:
        messages = [
            LLMMessage(LLMRole.SYSTEM, render_system_prompt(app_description=self._app)),
            LLMMessage(
                LLMRole.USER,
                render_user_prompt(
                    criteria=criteria,
                    routes=routes,
                    changed_files=changed_files,
                    diff_excerpt=diff_excerpt,
                    feedback=feedback,
                    labels=labels,
                ),
            ),
        ]
        call = WalkCall(model=model, ok=False)
        llm = self._llm_for(model)
        for _ in range(2):
            if self._budget is not None:
                self._budget.check("writing browser steps")
            try:
                response = llm.complete(messages, model=model, temperature=self._temperature)
            except Exception as exc:  # noqa: BLE001 - a provider failure ends this attempt
                call.error = f"{type(exc).__name__}: {str(exc)[:300]}"
                return None, call
            if self._budget is not None:
                self._budget.add(response.estimated_cost_usd)
            call.responses.append(response)
            try:
                plan = parse_plan(response.content)
            except (ValueError, ValidationError) as exc:
                call.error = str(exc)[:400]
                messages = [
                    *messages,
                    LLMMessage(LLMRole.ASSISTANT, response.content),
                    LLMMessage(
                        LLMRole.USER,
                        f"That answer was not valid: {call.error}\n"
                        "Return only the corrected JSON object.",
                    ),
                ]
                continue
            known = set(range(1, len(criteria) + 1))
            plan = WalkPlan(criteria=[c for c in plan.criteria if c.index in known])
            call.ok, call.error = True, ""
            return plan, call
        return None, call


def _feedback(outcome: WalkOutcome) -> str:
    if outcome.error:
        return outcome.error
    lines: list[str] = []
    for c in outcome.criteria:
        if c.status != "failed":
            continue
        lines.append(f"criterion {c.index}: step failed: {c.first_error or 'unknown'}")
        if c.console_errors:
            lines.append(f"  console errors: {'; '.join(c.console_errors[:3])}")
        if c.failed_requests:
            lines.append(f"  failed requests: {'; '.join(c.failed_requests[:3])}")
    return "\n".join(lines)


def run_walk(
    writer: WalkWriter,
    executor: WalkExecutor,
    *,
    criteria: list[str],
    labels: list[str],
    routes: list[str],
    changed_files: list[str],
    diff_excerpt: str,
    base_url: str,
    evidence_dir: Path,
    model: str,
    retry_model: str,
    progress: Callable[[str], None] = lambda _m: None,
) -> WalkResult:
    result = WalkResult()
    feedback: str | None = None
    models = [model, model, retry_model]
    todo = list(range(1, len(criteria) + 1))
    for attempt, current in enumerate(models[:MAX_ATTEMPTS], start=1):
        progress(f"Writing browser steps (try {attempt})...")
        plan, call = writer.write(
            model=current,
            criteria=criteria,
            labels=labels,
            routes=routes,
            changed_files=changed_files,
            diff_excerpt=diff_excerpt,
            feedback=feedback,
        )
        result.calls.append(call)
        result.attempts = attempt
        if plan is None:
            result.error = f"the walk steps could not be written: {call.error}"
            break
        if attempt == 1:
            walked = {c.index for c in plan.criteria if c.steps}
            result.not_walked = [i for i in range(1, len(criteria) + 1) if i not in walked]
            todo = sorted(walked)
            if not todo:
                break
        pending = WalkPlan(criteria=[c for c in plan.criteria if c.index in todo and c.steps])
        progress(f"Walking {len(pending.criteria)} criteria in the browser...")
        outcome = executor.run(pending, base_url, evidence_dir, tag=f"a{attempt}")
        if outcome.error:
            result.error = outcome.error
            feedback = outcome.error
            continue
        result.error = ""
        for c in outcome.criteria:
            previous = result.criteria.get(c.index)
            if previous is None or c.status == "passed" or previous.status != "passed":
                result.criteria[c.index] = c
        todo = [
            i
            for i in todo
            if result.criteria.get(i) is None or result.criteria[i].status != "passed"
        ]
        todo = [i for i in todo if i not in result.not_walked]
        if not todo:
            break
        feedback = _feedback(
            WalkOutcome(criteria=[result.criteria[i] for i in todo if i in result.criteria])
        )
    return result


# ----- evidence for the judge ----------------------------------------------------------------


@dataclass
class WalkEvidence:
    text: str
    refs: set[str]
    screenshots: list[Path]
    steps_run: int
    error: str
    cost_usd: float


def walk_evidence(result: WalkResult, labels: list[str]) -> WalkEvidence:
    lines = [f"Browser walk ({result.attempts} attempt(s), prompt {result.prompt_version}):"]
    refs: set[str] = set()
    shots: list[Path] = []
    steps_run = 0
    for index in sorted(result.criteria):
        c = result.criteria[index]
        label = labels[index - 1] if 0 < index <= len(labels) else f"criterion {index}"
        lines.append(f"{label} [{c.status}]")
        for n, step in enumerate(c.steps, 1):
            ref = f"{label}/step{n}"
            refs.add(ref)
            steps_run += 1
            lines.append(f"  {ref} {step.op}: {'ok' if step.ok else 'FAILED ' + step.error}")
        if c.console_errors:
            lines.append("  console errors: " + " | ".join(c.console_errors[:8]))
        if c.failed_requests:
            lines.append("  failed requests: " + " | ".join(c.failed_requests[:8]))
        for shot in c.screenshots:
            refs.add(f"shot:{shot.name}")
            shots.append(shot)
            lines.append(f"  shot:{shot.name}")
    for index in result.not_walked:
        label = labels[index - 1] if 0 < index <= len(labels) else f"criterion {index}"
        lines.append(f"{label}: not walked (the step writer found nothing to see in a browser)")
    if result.error:
        lines.append(f"Walk problem: {result.error}")
    return WalkEvidence(
        text="\n".join(lines),
        refs=refs,
        screenshots=shots,
        steps_run=steps_run,
        error=result.error,
        cost_usd=result.cost_usd,
    )


# ----- reaching the app ----------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def tunnel_to(host: str, remote_port: int, *, timeout: float = 20.0) -> Iterator[int]:
    """``ssh -L`` from a free local port to ``127.0.0.1:<remote_port>`` on ``host``."""
    local = _free_port()
    proc = subprocess.Popen(  # noqa: S603 - argv list
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-N",
            "-L",
            f"127.0.0.1:{local}:127.0.0.1:{remote_port}",
            host,
        ],  # fmt: skip
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace")
                raise RuntimeError(f"ssh tunnel to {host} failed: {err.strip()[:300]}")
            with socket.socket() as s:
                s.settimeout(1)
                if s.connect_ex(("127.0.0.1", local)) == 0:
                    break
            time.sleep(0.3)
        else:
            raise RuntimeError(f"ssh tunnel to {host} did not open in {timeout:.0f}s")
        yield local
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _app_description(dossier: WorkflowDossier, demo: DemoConfig) -> str:
    profile = (
        dossier.repo_profile_summary.split(": ", 1)[-1][:200]
        if dossier.repo_profile_summary
        else ""
    )
    return f"a {demo.kind} app from the repository {demo.project}" + (
        f" (profile: {profile})" if profile else ""
    )


def run_walk_on_app(
    *,
    dossier: WorkflowDossier,
    demo: DemoConfig,
    session: LiveSession,
    code: CodeView,
    out_dir: Path,
    budget: CostBudget,
    settings: SelfImproveSettings,
    progress: Callable[[str], None] = lambda _m: None,
    executor: WalkExecutor | None = None,
    llm_for: Callable[[str], LLMProvider] | None = None,
) -> WalkEvidence | None:
    """Walk the running demo app through the workflow's acceptance criteria."""
    pairs = dossier.acceptance_criteria[:MAX_CRITERIA]
    if not pairs:
        progress("No acceptance criteria to walk.")
        return None
    labels = [label for label, _ in pairs]
    criteria = [text for _, text in pairs]
    if llm_for is None:
        from gtaf_factory.orchestrator.self_improve.evaluate import build_sonnet_provider

        def llm_for(model: str) -> LLMProvider:
            return build_sonnet_provider(model)

    network = docker_network_mode() if executor is None else "host"
    walker = executor or WalkExecutor(
        image=settings.self_improve_walk_image,
        network=network,
        work_root=settings.data_dir / "walk-work",
    )
    writer = WalkWriter(llm_for, app_description=_app_description(dossier, demo), budget=budget)
    routes = [f"{r} (HTTP {s})" for r, s in session.route_statuses] or [demo.health_path]

    def walk(base_url: str) -> WalkResult:
        return run_walk(
            writer,
            walker,
            criteria=criteria,
            labels=labels,
            routes=routes,
            changed_files=dossier.changed_files or list(code.line_counts),
            diff_excerpt=code.diff_text[:12_000],
            base_url=base_url,
            evidence_dir=out_dir,
            model=settings.self_improve_walk_model,
            retry_model=settings.self_improve_judge_model,
            progress=progress,
        )

    if demo.location == "ssh":
        assert demo.host is not None
        with tunnel_to(demo.host, demo.port) as local_port:
            result = walk(browser_base_url(f"http://127.0.0.1:{local_port}", network))
    else:
        result = walk(browser_base_url(demo.url, network))
    evidence = walk_evidence(result, labels)
    (out_dir / "walk.txt").write_text(evidence.text, encoding="utf-8")
    return evidence
