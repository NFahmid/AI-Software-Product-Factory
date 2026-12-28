"""The Reviewer Agent's context: a small, deterministic, DB-free value object.

``build_review_context`` turns already-fetched inputs into a ``ReviewContext`` holding exactly:

* a reference to the original problem/research artefact (id, version, short summary),
* the user story and its acceptance criteria,
* the design specification,
* the Git diff of the engineering change plus the list of changed files,
* the CI summary (check names, pass/fail, exit codes, truncated and redacted log tails),
* the iteration number,
* the project context: the Reviewer's slice of the repository profile pinned for the workflow
  (domain model, interfaces, error conventions, constraints, non-goals, conventions), the same
  snapshot the Design and Engineering agents were given,
* the full post-change text of the changed files (budgeted), so a finding can be judged against
  the code around the change, not only the diff hunks,
* from iteration 2, which files the correction itself changed,
* the files the person attached to the request (a text file as it is, an image through its
  description), which are part of what was asked,

and a manifest of which artefact ids and versions went in (NFR-08). Nothing else can be put in:
there is no free-form field, so the Engineering Agent's own reasoning, self-assessment, commit
message claims and raw harness logs cannot reach the Reviewer, and neither can unrelated workflow
history or repository files outside the change (NFR-07, narrowed on 2026-10-11: the Reviewer used
to see only diff hunks, which let it enforce design details that contradicted the repository).
The Reviewer forms its own judgement from the artefacts, the repository's facts and the code.

The diff is cut to a byte budget. A partial diff is never presented as a full one: the context
records ``truncated``, the files cut short and the files omitted, and the renderer says so in
words (``gtaf_factory.agents.reviewer.render``).

This module imports no database, orchestrator or integration code. Fetching the artefacts is the
job of ``gtaf_factory.orchestrator.review.assembler``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from gtaf_factory.agents.common.project_context import ProjectContext
from gtaf_factory.factory_common.redaction import default_redactor

CONTEXT_SCHEMA = "review-context/1"

# What the context deliberately never contains (recorded in the manifest, asserted by tests).
EXCLUDED_INPUTS: tuple[str, ...] = (
    "engineering_agent_reasoning",
    "engineering_agent_self_assessment",
    "commit_message_claims",
    "raw_harness_logs",
    "workflow_history",
    "repository_files_outside_the_change",
)

PROBLEM_SUMMARY_MAX_CHARS = 400
# The user's original request is shown in full (up to this), not as a short reference.
PROBLEM_REQUEST_MAX_CHARS = 6000
# A patch fragment shorter than this is not worth showing: the file is omitted instead.
MIN_USEFUL_PATCH_BYTES = 200

_WHITESPACE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class ArtefactRef:
    """One artefact version that went into the context."""

    role: str  # problem | story | design | engineering_run | ci_result
    artefact_id: str  # lineage id
    version: int
    content_hash: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "artefact_id": self.artefact_id,
            "version": self.version,
            "content_hash": self.content_hash,
        }


@dataclass(frozen=True, slots=True)
class ProblemReference:
    """The original problem/research artefact: a pointer and a short summary, not its history."""

    ref: ArtefactRef
    summary: str


@dataclass(frozen=True, slots=True)
class DiffFileInput:
    """One changed file as the diff source reported it."""

    path: str
    status: str  # added | modified | deleted | renamed
    additions: int = 0
    deletions: int = 0
    is_binary: bool = False
    patch: str = ""
    # True when the source cut the patch short or left it out entirely.
    patch_truncated: bool = False
    old_path: str | None = None


@dataclass(frozen=True, slots=True)
class DiffInput:
    """The diff of the engineering change, as retrieved (before the Reviewer's budget)."""

    base_sha: str
    head_sha: str
    files: Sequence[DiffFileInput]
    # The source had already cut or omitted something (its own budget).
    truncated: bool = False
    omitted_files: Sequence[str] = ()


@dataclass(frozen=True, slots=True)
class DiffFileView:
    """A file as shown to the Reviewer, after the budget was applied."""

    path: str
    status: str
    additions: int
    deletions: int
    is_binary: bool
    patch: str
    patch_truncated: bool  # the patch shown is partial
    old_path: str | None = None


@dataclass(frozen=True, slots=True)
class DiffSection:
    base_sha: str
    head_sha: str
    files: tuple[DiffFileView, ...]  # sorted by path; includes files whose patch is omitted
    changed_files: tuple[str, ...]  # every changed path, sorted: the complete list
    additions: int
    deletions: int
    truncated: bool  # anything is missing: partial patches or omitted files
    truncated_files: tuple[str, ...]  # patch shown but cut short
    omitted_files: tuple[str, ...]  # patch not shown at all (binary files are not "omitted")
    budget_bytes: int
    patch_bytes: int  # bytes of patch text actually included


@dataclass(frozen=True, slots=True)
class ChangedFileText:
    """The full text of one changed file after the change (redacted, possibly cut short)."""

    path: str
    text: str
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class CiInput:
    """The CI summary for the iteration, from ``gtaf_factory.validation_engine.review``."""

    artefact_id: str
    version: int
    iteration: int
    status: str  # passed | failed | error
    passed: bool
    headline: str
    # The summary rendered as text (failed checks, exit codes, redacted log tails).
    text: str
    failed_required: tuple[str, ...] = ()
    content_hash: str | None = None
    # Every check of the run as (name, status, required): the names a review may cite as evidence.
    checks: tuple[tuple[str, str, bool], ...] = ()

    @property
    def check_names(self) -> frozenset[str]:
        return frozenset(name for name, _status, _required in self.checks)


@dataclass(frozen=True, slots=True)
class PreviousIssue:
    """A blocking issue of the previous iteration's review, to be checked again (iteration 2+).

    This is the Reviewer's own earlier output, never the Engineering Agent's claims. Whether it
    was fixed is not known here: ``status`` is always ``unknown`` and the Reviewer decides, from
    the diff, which is why it is carried at all.
    """

    id: str  # the issue's id in the previous review (a review/1 issue gets ``V1-<n>``)
    description: str  # short, single line
    status: str = "unknown"


@dataclass(frozen=True, slots=True)
class ContextManifest:
    """Which artefacts and which diff went into one review context."""

    schema: str
    artefacts: tuple[ArtefactRef, ...]
    diff: Mapping[str, Any]
    ci: Mapping[str, Any]
    iteration: int
    excluded: tuple[str, ...] = EXCLUDED_INPUTS
    project_context: Mapping[str, str] | None = None
    full_files: Sequence[Mapping[str, Any]] = ()
    #: Name, purpose and hash of each file attached to the request.
    attachments: Sequence[Mapping[str, str]] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": self.schema,
            "iteration": self.iteration,
            "artefacts": [a.to_dict() for a in self.artefacts],
            "diff": dict(self.diff),
            "ci": dict(self.ci),
            "excluded": list(self.excluded),
        }
        if self.project_context is not None:
            out["project_context"] = dict(self.project_context)
        if self.full_files:
            out["full_files"] = [dict(f) for f in self.full_files]
        if self.attachments:
            out["attachments"] = [dict(a) for a in self.attachments]
        return out


@dataclass(frozen=True, slots=True)
class ReviewContextInputs:
    """Everything ``build_review_context`` may use, already fetched and validated."""

    workflow_id: str
    iteration: int
    review_id: str  # REV-NNN, assigned by the orchestration layer
    engineering_run: ArtefactRef
    story_ref: ArtefactRef
    story: Mapping[str, Any]  # UserStoryArtefact content
    design_ref: ArtefactRef
    design: Mapping[str, Any]  # DesignArtefact content
    diff: DiffInput
    ci: CiInput
    problem: ProblemReference | None = None
    # Iteration 2+: the blocking issues of the previous review, and which review that was.
    previous_review: ArtefactRef | None = None
    previous_review_id: str | None = None  # its human id, e.g. REV-001
    previous_issues: tuple[PreviousIssue, ...] = ()
    project_context: ProjectContext | None = None
    full_files: tuple[ChangedFileText, ...] = ()
    # Iteration 2+: the files the correction (this engineering run) changed.
    correction_files: tuple[str, ...] = ()
    # The existing files the change should look like (the design's choice or the closest ones).
    reference_files: str = ""
    # What the change puts at risk (impact, checklist, declared and removed behaviour).
    risk_notes: str = ""
    # The files attached to the request, as one data block, and their name, purpose and hash.
    attachments: str = ""
    attachment_files: tuple[Mapping[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewContext:
    workflow_id: str
    iteration: int
    review_id: str
    engineering_run_id: str  # the lineage id the review must cite
    problem: ProblemReference | None
    story: Mapping[str, Any]
    acceptance_criteria: tuple[str, ...]
    design: Mapping[str, Any]
    diff: DiffSection
    ci: CiInput
    manifest: ContextManifest = field(compare=False)
    previous_review_id: str | None = None
    previous_issues: tuple[PreviousIssue, ...] = ()
    project_context: ProjectContext | None = None
    full_files: tuple[ChangedFileText, ...] = ()
    correction_files: tuple[str, ...] = ()
    reference_files: str = ""
    risk_notes: str = ""
    attachments: str = ""

    @property
    def known_files(self) -> frozenset[str]:
        """Files a finding may cite: every changed file (shown in the diff and in full)."""
        return frozenset(self.diff.changed_files) | {f.path for f in self.full_files}


# Long enough for the issue and its suggested fix: a 160-char cut lost the point of an issue, and
# the Reviewer then re-raised it in other words (workflow f36cadcc).
PREVIOUS_ISSUE_MAX_CHARS = 600
MAX_PREVIOUS_ISSUES = 20


def summarize_issue(text: str, max_chars: int = PREVIOUS_ISSUE_MAX_CHARS) -> str:
    """One short line for a previous issue: whitespace collapsed, redacted, cut visibly."""
    return summarize_problem(text, max_chars)


def summarize_problem(text: str, max_chars: int = PROBLEM_SUMMARY_MAX_CHARS) -> str:
    """One short line: whitespace collapsed, redacted, cut with a visible marker."""
    collapsed = _WHITESPACE.sub(" ", default_redactor.redact(text)).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 1].rstrip() + "…"


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _cut_to_bytes(patch: str, limit: int) -> str:
    """The longest whole-line prefix of ``patch`` within ``limit`` bytes."""
    data = patch.encode("utf-8")[:limit]
    newline = data.rfind(b"\n")
    if newline > 0:
        data = data[: newline + 1]
    return data.decode("utf-8", "ignore")


def build_diff_section(diff: DiffInput, budget_bytes: int) -> DiffSection:
    """Apply the byte budget to ``diff``: smallest patches first, so most files survive.

    Deterministic: the same diff and budget always give the same section. Patch text is
    redacted. A binary file carries no patch by design and is not counted as omitted.
    """
    if budget_bytes <= 0:
        raise ValueError("budget_bytes must be positive")

    source_omitted = set(diff.omitted_files)
    patches = {f.path: default_redactor.redact(f.patch) for f in diff.files}
    order = sorted(
        (f for f in diff.files if not f.is_binary),
        key=lambda f: (_utf8_len(patches[f.path]), f.path),
    )
    remaining = budget_bytes
    shown: dict[str, tuple[str, bool]] = {}  # path -> (patch, partial)
    omitted: set[str] = set()
    for f in order:
        patch = patches[f.path]
        if not patch:
            # No patch at all: the source left it out (its budget) or the change is empty.
            if f.patch_truncated or f.path in source_omitted:
                omitted.add(f.path)
            shown[f.path] = ("", False)
            continue
        size = _utf8_len(patch)
        if size <= remaining:
            shown[f.path] = (patch, f.patch_truncated)  # partial if the source cut it
            remaining -= size
        elif remaining >= MIN_USEFUL_PATCH_BYTES:
            shown[f.path] = (_cut_to_bytes(patch, remaining), True)
            remaining = 0
        else:
            shown[f.path] = ("", True)
            omitted.add(f.path)

    views: list[DiffFileView] = []
    for f in sorted(diff.files, key=lambda x: x.path):
        patch, partial = shown.get(f.path, ("", False))
        views.append(
            DiffFileView(
                path=f.path,
                status=f.status,
                additions=f.additions,
                deletions=f.deletions,
                is_binary=f.is_binary,
                patch=patch,
                patch_truncated=partial,
                old_path=f.old_path,
            )
        )
    omitted |= source_omitted
    truncated_files = tuple(v.path for v in views if v.patch_truncated and v.path not in omitted)
    truncated = diff.truncated or bool(omitted) or bool(truncated_files)
    return DiffSection(
        base_sha=diff.base_sha,
        head_sha=diff.head_sha,
        files=tuple(views),
        changed_files=tuple(v.path for v in views),
        additions=sum(v.additions for v in views),
        deletions=sum(v.deletions for v in views),
        truncated=truncated,
        truncated_files=truncated_files,
        omitted_files=tuple(sorted(omitted)),
        budget_bytes=budget_bytes,
        patch_bytes=sum(_utf8_len(v.patch) for v in views),
    )


def build_review_context(inputs: ReviewContextInputs, *, diff_budget_bytes: int) -> ReviewContext:
    """Assemble the ``ReviewContext`` and its manifest from ``inputs``."""
    story = {
        key: inputs.story[key]
        for key in (
            "story_id",
            "title",
            "as_a",
            "i_want",
            "so_that",
            "acceptance_criteria",
            "dependencies",
            "assumptions",
        )
        if key in inputs.story
    }
    criteria = tuple(str(c) for c in story.get("acceptance_criteria", ()))
    diff = build_diff_section(inputs.diff, diff_budget_bytes)

    refs = [inputs.story_ref, inputs.design_ref, inputs.engineering_run]
    if inputs.problem is not None:
        refs.insert(0, inputs.problem.ref)
    if inputs.previous_review is not None:
        refs.append(inputs.previous_review)
    refs.append(
        ArtefactRef("ci_result", inputs.ci.artefact_id, inputs.ci.version, inputs.ci.content_hash)
    )
    manifest = ContextManifest(
        schema=CONTEXT_SCHEMA,
        iteration=inputs.iteration,
        artefacts=tuple(refs),
        diff={
            "base_sha": diff.base_sha,
            "head_sha": diff.head_sha,
            "files_changed": len(diff.changed_files),
            "budget_bytes": diff.budget_bytes,
            "patch_bytes": diff.patch_bytes,
            "truncated": diff.truncated,
            "truncated_files": list(diff.truncated_files),
            "omitted_files": list(diff.omitted_files),
        },
        ci={
            "artefact_id": inputs.ci.artefact_id,
            "version": inputs.ci.version,
            "iteration": inputs.ci.iteration,
            "status": inputs.ci.status,
        },
        project_context=(
            inputs.project_context.reference() if inputs.project_context is not None else None
        ),
        full_files=[
            {"path": f.path, "chars": len(f.text), "truncated": f.truncated}
            for f in inputs.full_files
        ],
        attachments=inputs.attachment_files,
    )
    return ReviewContext(
        workflow_id=inputs.workflow_id,
        iteration=inputs.iteration,
        review_id=inputs.review_id,
        engineering_run_id=inputs.engineering_run.artefact_id,
        problem=inputs.problem,
        story=story,
        acceptance_criteria=criteria,
        design=dict(inputs.design),
        diff=diff,
        ci=inputs.ci,
        manifest=manifest,
        previous_review_id=inputs.previous_review_id,
        previous_issues=inputs.previous_issues,
        project_context=inputs.project_context,
        full_files=inputs.full_files,
        correction_files=inputs.correction_files,
        reference_files=inputs.reference_files,
        risk_notes=inputs.risk_notes,
        attachments=default_redactor.redact(inputs.attachments),
    )
