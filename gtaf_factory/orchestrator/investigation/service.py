"""The investigation before Design: read the code the story is about and say what it does today.

A read-only, shallow clone of the repository (deleted afterwards) is searched with the story's own
words (``select``), the best-matching files are read as numbered excerpts, and one model call
(``gtaf_factory.agents.investigator``) answers what the code does today: the routes and screens the story touches
and those beside them, who may use each, the helpers the project already has for the job, and the
other code that creates the same objects or calls the same endpoints. Every place the model names is
checked against the clone; one that does not exist is marked, never passed on as fact. Nor is a
claim that something is missing from a file the model was shown only in part (``absence``).

It is advisory and fails open: a repository that cannot be cloned, a model that cannot be reached
or an answer that cannot be read leaves the Design stage exactly as it was before, with a step in
the panel saying why. It never changes the repository or the story.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from gtaf_factory.agents.investigator import (
    InvestigationParseError,
    InvestigatorAgent,
    InvestigatorOutput,
    parse_investigation,
)
from gtaf_factory.agents.repo_profile.grounding import _all_files
from gtaf_factory.factory_common.progress import ProgressSink, reported_step, short_reason
from gtaf_factory.factory_common.redaction import get_logger, scrub
from gtaf_factory.integrations.gitlab.workspace import Workspace, WorkspaceManager
from gtaf_factory.orchestrator.investigation.absence import hold_back_absences
from gtaf_factory.orchestrator.investigation.select import (
    Coverage,
    Excerpts,
    build_excerpts,
    choose_files,
    line_ranges,
    path_of,
    terms_of,
)
from gtaf_factory.schemas.investigation import Investigation

logger = get_logger(__name__)

STAGE = "investigation"
MAX_ATTEMPTS = 2
MAX_FACTS_CHARS = 14_000
MAX_REPORT_CHARS = 9_000


class GitLabForInvestigation(Protocol):
    """The read-only part of ``GitLabService`` the investigation uses."""

    def verify_repository(self, workflow_id: str, *, force_refresh: bool = False) -> Any: ...
    def clone_repository(self, workspace: Workspace, *, depth: int | None = None) -> Any: ...


@dataclass(frozen=True, slots=True)
class InvestigationResult:
    report: Investigation
    text: str
    files: list[str]
    commit_sha: str
    unverified: int
    model: str
    prompt_version: str
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    attempts: int
    partial_files: tuple[str, ...] = ()
    unconfirmed: int = 0

    def run_metadata(self) -> dict[str, Any]:
        """What a Design run records about the investigation it was given."""
        return {
            "commit_sha": self.commit_sha,
            "files": self.files,
            "chars": len(self.text),
            "unverified_places": self.unverified,
            "partial_files": list(self.partial_files),
            "unconfirmed_claims": self.unconfirmed,
            "model": self.model,
            "prompt_version": self.prompt_version,
            "attempts": self.attempts,
        }


def _place(text: str, where: str, verdict: dict[str, int], root: Path) -> str:
    """``where`` as written when it is a file of the clone, else marked as not found."""
    if not where:
        return ""
    path = path_of(where)
    if path and (root / path).is_file():
        return where
    verdict["bad"] += 1
    return f"{where} (not found in the repository)" if path else where


def verify(report: Investigation, root: Path) -> tuple[Investigation, int]:
    """The report with every place that is not a file of the checkout marked; and how many."""
    verdict = {"bad": 0}
    checked = report.model_copy(
        update={
            "current_behaviour": [
                b.model_copy(update={"where": _place(b.what, b.where, verdict, root)})
                for b in report.current_behaviour
            ],
            "entry_points": [
                e.model_copy(update={"where": _place(e.name, e.where, verdict, root)})
                for e in report.entry_points
            ],
            "existing_mechanisms": [
                m.model_copy(update={"where": _place(m.name, m.where, verdict, root)})
                for m in report.existing_mechanisms
            ],
            "siblings_and_callers": [
                s.model_copy(update={"where": _place(s.what, s.where, verdict, root)})
                for s in report.siblings_and_callers
            ],
        }
    )
    return checked, verdict["bad"]


def render_investigation(
    report: Investigation,
    files: list[str],
    commit_sha: str,
    *,
    coverage: Mapping[str, Coverage] | None = None,
    unconfirmed: Sequence[str] = (),
) -> str:
    """The report as the text the Design Agent reads (short, one line per finding)."""
    out = [
        f"Read-only look at {len(files)} files of the repository at commit {commit_sha[:8]}: "
        + ", ".join(files[:20])
        + (f" (+{len(files) - 20} more)" if len(files) > 20 else "")
    ]
    partial = [(path, seen) for path, seen in (coverage or {}).items() if not seen.complete]
    if partial:
        out.append(
            "Read only in part (nothing here shows that something is missing from the other "
            "lines): "
            + "; ".join(f"{path} (not seen: {line_ranges(seen.unread)})" for path, seen in partial)
        )
    if report.summary:
        out += ["", f"What the code does today: {report.summary}"]
    if report.current_behaviour:
        out += ["", "Current behaviour:"]
        out += [
            f"- {b.what}" + (f" ({b.where})" if b.where else "") for b in report.current_behaviour
        ]
    if report.entry_points:
        out += ["", "Routes, screens and commands this story touches or that sit beside them:"]
        out += [
            f"- [{e.relevance}] {e.name}"
            + (f" ({e.where})" if e.where else "")
            + (f": {e.today}" if e.today else "")
            for e in report.entry_points
        ]
    if report.existing_mechanisms:
        out += ["", "What the project already has for this (use it; do not write a second one):"]
        out += [
            f"- {m.name}"
            + (f" ({m.where})" if m.where else "")
            + (f": {m.use_for}" if m.use_for else "")
            for m in report.existing_mechanisms
        ]
    if report.siblings_and_callers:
        out += [
            "",
            "Other code that is affected (what is missed if only the obvious place changes):",
        ]
        out += [
            f"- {s.what}" + (f" ({s.where})" if s.where else "") + (f": {s.risk}" if s.risk else "")
            for s in report.siblings_and_callers
        ]
    if unconfirmed:
        # After the findings: a report too long to fit loses warnings before it loses facts.
        out += [
            "",
            "Not settled by the code: said to be missing or not done, but not all of that code "
            "was seen. These are NOT facts; read the file before relying on one:",
        ]
        out += [f"- {u}" for u in unconfirmed]
    if report.open_points:
        out += ["", "Not settled by the code:"]
        out += [f"- {p}" for p in report.open_points]
    text = "\n".join(out)
    if len(text) > MAX_REPORT_CHARS:
        text = text[: MAX_REPORT_CHARS - 40].rstrip() + "\n... (report cut to fit)"
    return text


class InvestigationService:
    def __init__(
        self,
        gitlab: GitLabForInvestigation,
        workspaces: WorkspaceManager,
        agent: InvestigatorAgent,
        *,
        progress: ProgressSink | None = None,
        model: str | None = None,
        file_lister: Callable[[Path], list[str]] = _all_files,
    ) -> None:
        self._gitlab = gitlab
        self._workspaces = workspaces
        self._agent = agent
        self._progress = progress
        self._model = model
        self._list_files = file_lister

    def investigate(
        self,
        workflow_id: uuid.UUID,
        story: dict[str, Any],
        *,
        request_text: str = "",
        facts_text: str = "",
    ) -> InvestigationResult | None:
        """The report for ``story``, or ``None`` when it could not be made (never raises)."""
        try:
            return self._investigate(workflow_id, story, request_text, facts_text)
        except Exception as exc:  # noqa: BLE001 - advisory: Design carries on without it
            logger.warning("investigation failed: %s", scrub(str(exc)))
            return None

    def _step(self, text: str) -> Any:
        return reported_step(self._progress, STAGE, text)

    def _investigate(
        self, workflow_id: uuid.UUID, story: dict[str, Any], request_text: str, facts_text: str
    ) -> InvestigationResult | None:
        wf = str(workflow_id)
        with self._step("Verifying read access to the repository on GitLab") as step:
            verification = self._gitlab.verify_repository(wf)
            step.result = (
                f"{verification.path_with_namespace}, base branch '{verification.base_branch}'"
            )
        with self._workspaces.create(wf, f"investigate-{uuid.uuid4().hex[:12]}") as ws:
            with self._step(
                "Cloning the repository (latest commit only) into a temporary folder to read it"
            ) as step:
                clone = self._gitlab.clone_repository(ws, depth=1)
                step.result = f"commit {clone.base_commit_sha[:8]}"
            root = Path(clone.repo_path)
            with self._step("Finding the files that matter for this story") as step:
                terms = terms_of(
                    str(story.get("title") or ""),
                    str(story.get("i_want") or ""),
                    str(story.get("so_that") or ""),
                    " ".join(str(c) for c in story.get("acceptance_criteria") or []),
                    request_text,
                )
                names = self._list_files(root)
                chosen = choose_files(root, names, terms)
                excerpts = build_excerpts(root, chosen, terms)
                files = excerpts.files
                cut = sum(not seen.complete for seen in excerpts.coverage.values())
                step.ok = bool(files)
                step.result = (
                    f"{len(files)} of {len(names)} files, searched for {len(terms)} words from "
                    "the story and your request"
                    + (f"; {cut} too long to read whole" if cut else "")
                    if files
                    else "no file matches the story's words"
                )
            if not files:
                return None
            return self._ask(story, request_text, facts_text, excerpts, clone, root)

    def _ask(
        self,
        story: dict[str, Any],
        request_text: str,
        facts_text: str,
        excerpts: Excerpts,
        clone: Any,
        root: Path,
    ) -> InvestigationResult | None:
        files = excerpts.files
        feedback: str | None = None
        previous: str | None = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if self._progress is not None:
                self._progress.attempt_started(STAGE, attempt, MAX_ATTEMPTS, self._model)
            output: InvestigatorOutput = self._agent.generate(
                story,
                request_text,
                facts_text[:MAX_FACTS_CHARS],
                excerpts.text,
                files,
                model=self._model,
                correction_feedback=feedback,
                previous_response=previous,
                on_token=self._progress.token if self._progress is not None else None,
                on_thinking=self._progress.thinking if self._progress is not None else None,
            )
            previous = output.raw_content
            with self._step(f"Checking the answer of attempt {attempt}") as step:
                try:
                    report = parse_investigation(output.raw_content)
                except InvestigationParseError as exc:
                    feedback = str(exc)
                    step.ok = False
                    step.result = short_reason(feedback)
                    if self._progress is not None:
                        self._progress.attempt_failed(STAGE, attempt, MAX_ATTEMPTS, step.result)
                    continue
                checked, bad = verify(report, root)
                checked, held = hold_back_absences(checked, excerpts.coverage, root)
                step.result = (
                    f"{len(checked.entry_points)} routes or screens, "
                    f"{len(checked.existing_mechanisms)} existing helpers, "
                    f"{len(checked.siblings_and_callers)} other places"
                    + (f"; {bad} place(s) it named are not in the repository" if bad else "")
                    + (
                        f"; {len(held)} claim(s) that something is missing are unconfirmed "
                        "(not all of that code was read)"
                        if held
                        else ""
                    )
                )
            usage = output.response
            return InvestigationResult(
                report=checked,
                text=render_investigation(
                    checked,
                    files,
                    str(clone.base_commit_sha),
                    coverage=excerpts.coverage,
                    unconfirmed=held,
                ),
                files=files,
                commit_sha=str(clone.base_commit_sha),
                unverified=bad,
                model=output.model,
                prompt_version=output.prompt_version,
                input_tokens=usage.usage.input_tokens,
                output_tokens=usage.usage.output_tokens,
                cost_usd=usage.estimated_cost_usd,
                attempts=attempt,
                partial_files=tuple(p for p, c in excerpts.coverage.items() if not c.complete),
                unconfirmed=len(held),
            )
        return None
