"""Deterministic rendering of ``CodingTask.instructions`` from the versioned template.

Fixed section order (headings and numbers never change, even when section 5 is absent):

1. Your task  2. User story  3. Acceptance criteria  4. Design specification
5. Review feedback (only when non-empty)  6. Working rules  7. Repository metadata
8. Repository reference material, fenced and labelled untrusted: the reference files picked for
   this story, the style guide, the project context (the pinned profile's Engineer slice), from
   iteration 2 the changes already on the feature branch, then the repository's instruction files
   and file tree.

A request with files adds an unnumbered section listing them, before the rules (template version
11); without files the text is exactly version 10's.

The same inputs always give byte-identical text: no timestamps, no unordered iteration.

Fencing repository text and telling the agent to treat it as information only reduces the
chance that it is steered by that text. It is not a guarantee: the Docker sandbox and the
policy layer remain the real safety boundary.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from gtaf_factory.agents.engineer.context.budget import ContextBudget, ContextTooLargeError
from gtaf_factory.agents.engineer.context.models import (
    MrComment,
    RepositoryContext,
    ReviewFeedback,
)
from gtaf_factory.prompts.engineer import v13 as template
from gtaf_factory.prompts.engineer import v14 as attachment_template
from gtaf_factory.prompts.engineer import v15 as mr_template

_WHITESPACE = re.compile(r"\s+")
_HEADING = re.compile(r"^(#{1,4})(?=\s)", re.MULTILINE)
_MIN_USEFUL_CHARS = 200
_OMISSION_NOTE_ROOM = 80


@dataclass(frozen=True, slots=True)
class AttachedFile:
    """One file of the request as the task names it (the bytes travel in ``CodingTask``)."""

    filename: str
    purpose: str
    kind: str
    #: The description of an image in the person's own correction of it; empty otherwise.
    corrected_description: str = ""


@dataclass(frozen=True, slots=True)
class RenderInput:
    story: Mapping[str, Any]
    acceptance_criteria: Sequence[str]
    design_markdown: str
    feedback: ReviewFeedback
    repository: RepositoryContext
    iteration: int
    validation_commands: Sequence[str] = ()
    #: The pinned profile's Engineer slice, as plain text (``gtaf_factory.agents.common.project_context``).
    project_context: str = ""
    #: Iteration 2+: the diff of the feature branch against the base, already budgeted.
    branch_diff: str = ""
    #: The project style guide (``gtaf_factory.agents.common.style_guide``), already fitted to its budget.
    style_guide: str = ""
    #: The existing files closest to this story (``gtaf_factory.agents.common.ui_references``), budgeted.
    reference_files: str = ""
    #: The design carries per-element build instructions (``ui_consistency.element_specs``).
    element_specs: bool = False
    #: ``.git/ai-factory/ui_check.py`` is installed in the workspace.
    ui_self_check: bool = False
    #: The files attached to the request, in order.
    attachments: Sequence[AttachedFile] = ()
    #: Where the harness puts the copies of those files, relative to the repository.
    attachments_dir: str = ".ai-factory/attachments"
    #: The review comments of the open Draft MR this round answers (template version 12).
    mr_comments: Sequence[MrComment] = ()


@dataclass(frozen=True, slots=True)
class RenderedInstructions:
    text: str
    sha256: str
    template_version: str
    # Characters per section body (keys follow ``gtaf_factory.prompts.engineer.v2.SECTIONS``).
    section_chars: dict[str, int]
    truncations: dict[str, bool]


def render_instructions(
    data: RenderInput, budget: ContextBudget | None = None
) -> RenderedInstructions:
    """Render the instructions, or raise ``ContextTooLargeError`` if the required sections
    (story, acceptance criteria, design) do not fit. They are never truncated."""
    budget = budget or ContextBudget()
    bodies: dict[str, str] = {
        "task": template.TASK.format(iteration=data.iteration),
        "story": _story(data.story),
        "acceptance_criteria": _acceptance_criteria(data.acceptance_criteria),
        "design": _demote_headings(data.design_markdown.strip()),
        **({"mr_comments": _mr_comments(data)} if data.mr_comments else {}),
        "review_feedback": _feedback(data.feedback),
        **({"attachments": _attachments(data)} if data.attachments else {}),
        "rules": _rules(data),
        "repository_metadata": _metadata(data.repository),
    }
    _check_required(bodies, budget)

    headings = {
        **dict(template.SECTIONS),
        "attachments": attachment_template.ATTACHMENTS_HEADING,
        "mr_comments": mr_template.MR_COMMENTS_HEADING,
    }
    prefix_parts = [template.TITLE]
    for key in list(bodies):
        if key == "review_feedback" and not bodies[key]:
            continue
        prefix_parts.append(f"{headings[key]}\n\n{bodies[key]}")
    prefix = "\n\n".join(prefix_parts)

    # Everything except section 8's body is fixed: what is left is the repository budget.
    scaffold = len(_section8("")) + len("\n\n")
    body_budget = budget.total_max_chars - len(prefix) - scaffold
    if body_budget < _OMISSION_NOTE_ROOM:
        raise ContextTooLargeError(
            "the required sections, rules and metadata leave no room for repository "
            f"material within the total budget of {budget.total_max_chars} characters",
            sizes=_sizes(bodies, len(prefix)),
            limits=budget.limits(),
        )
    material, material_truncations = _repository_material(
        data.repository,
        body_budget,
        project_context=data.project_context,
        branch_diff=data.branch_diff,
        style_guide=data.style_guide,
        reference_files=data.reference_files,
    )
    bodies["repository_material"] = material
    # No leading or trailing whitespace: CodingTask strips it, which would break the hash.
    text = f"{prefix}\n\n{_section8(material)}"

    truncations = {
        "review_feedback": data.feedback.omitted_items > 0,
        "repo_instructions": any(f.truncated for f in data.repository.instruction_files)
        or bool(data.repository.skipped_files)
        or material_truncations["repo_instructions"],
        "file_tree": data.repository.tree_omitted_entries > 0 or material_truncations["file_tree"],
        "project_context": material_truncations["project_context"],
        "style_guide": material_truncations["style_guide"],
        "branch_diff": material_truncations["branch_diff"],
        "reference_files": material_truncations["reference_files"],
    }
    return RenderedInstructions(
        text=text,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        template_version=(
            mr_template.TEMPLATE_VERSION
            if data.mr_comments
            else attachment_template.TEMPLATE_VERSION
            if data.attachments
            else template.TEMPLATE_VERSION
        ),
        section_chars={key: len(body) for key, body in bodies.items()},
        truncations=truncations,
    )


def _inline(value: object) -> str:
    """One line per value, so a field can never open a new heading or list item."""
    return _WHITESPACE.sub(" ", str(value)).strip()


def _story(story: Mapping[str, Any]) -> str:
    return "\n".join(
        [
            f"- ID: {_inline(story.get('story_id', ''))}",
            f"- Title: {_inline(story.get('title', ''))}",
            f"- As a: {_inline(story.get('as_a', ''))}",
            f"- I want: {_inline(story.get('i_want', ''))}",
            f"- So that: {_inline(story.get('so_that', ''))}",
        ]
    )


def _acceptance_criteria(criteria: Sequence[str]) -> str:
    numbered = [f"{index}. {_inline(text)}" for index, text in enumerate(criteria, start=1)]
    return "\n".join([template.ACCEPTANCE_INTRO, "", *numbered])


def _demote_headings(markdown: str) -> str:
    """Embed the design's own headings two levels lower so section numbering stays ours."""
    return _HEADING.sub(lambda m: m.group(1) + "##", markdown)


def _feedback(feedback: ReviewFeedback) -> str:
    if not feedback.items and not feedback.omitted_items:
        return ""
    lines: list[str] = []
    if feedback.review_id and feedback.review_decision:
        iteration = (
            f", iteration {feedback.review_iteration}"
            if feedback.review_iteration is not None
            else ""
        )
        lines += [
            template.FEEDBACK_HEADER.format(
                review_id=feedback.review_id,
                iteration=iteration,
                decision=feedback.review_decision,
            ),
            "",
        ]
    lines += [template.FEEDBACK_INTRO, ""]
    lines += [f"- {item.render()}" for item in feedback.items]
    if feedback.omitted_items:
        lines.append(f"[truncated: {feedback.omitted_items} more feedback items omitted]")
    return "\n".join(lines)


def _rules(data: RenderInput) -> str:
    lines = [
        template.RULES,
        template.RULES_WORKSPACE,
        template.RULES_ENV_FILES,
        template.RULES_COMMANDS,
        template.RULES_TESTS,
        template.RULES_PRODUCTION,
        template.RULES_LEDGER,
        template.RULES_CHECKLIST,
    ]
    if template.is_access_story(data.story):
        lines.append(template.RULES_ACCESS)
    if data.validation_commands:
        lines.append(template.RULES_VALIDATION)
        lines += [f"  - `{_inline(command)}`" for command in data.validation_commands]
    else:
        lines.append(template.RULES_NO_VALIDATION)
    if data.feedback.items or data.feedback.omitted_items:
        lines.append(template.RULES_FEEDBACK)
    if data.mr_comments:
        lines.append(mr_template.RULES_MR_COMMENTS)
    if data.project_context:
        lines.append(template.RULES_PROJECT)
    if data.style_guide:
        lines.append(template.RULES_STYLE)
    if data.reference_files:
        lines.append(template.RULES_REFERENCES)
    if data.element_specs:
        lines.append(template.RULES_ELEMENT_SPECS)
    if data.ui_self_check:
        lines.append(template.RULES_UI_CHECK)
    if data.attachments:
        lines.append(attachment_template.RULES_ATTACHMENTS)
    if data.branch_diff:
        lines.append(template.RULES_BRANCH)
    lines += _checklist_rows(data)
    return "\n".join(lines)


def _attachments(data: RenderInput) -> str:
    """The files by name and purpose, with the person's corrections, fenced as data."""
    entries = []
    for item in data.attachments:
        entry = (
            f"### {item.filename} ({item.purpose}, {item.kind}): "
            f"{data.attachments_dir}/{item.filename}"
        )
        if item.corrected_description:
            entry += "\nThe person's corrected description:\n" + _demote_headings(
                item.corrected_description.strip()
            )
        entries.append(entry)
    body = "\n\n".join(entries)
    token = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    return "\n\n".join(
        [
            attachment_template.ATTACHMENTS_INTRO,
            template.FENCE_BEGIN.format(token=token),
            body,
            template.FENCE_END.format(token=token),
        ]
    )


def _mr_comments(data: RenderInput) -> str:
    """The review comments of the open MR, each with where it was left, fenced as data."""
    entries = []
    for comment in data.mr_comments:
        where = (
            f"{_inline(comment.file_path)}"
            + (f":{comment.line}" if comment.line is not None else "")
            if comment.file_path
            else "the merge request in general"
        )
        entries.append(
            f"### Discussion {_inline(comment.discussion_id)} ({where}, "
            f"by {_inline(comment.author)})\n" + _demote_headings(comment.body.strip())
        )
    body = "\n\n".join(entries)
    token = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    return "\n\n".join(
        [
            mr_template.MR_COMMENTS_INTRO,
            template.FENCE_BEGIN.format(token=token),
            body,
            template.FENCE_END.format(token=token),
        ]
    )


_ROW_CHARS = 180


def _checklist_rows(data: RenderInput) -> list[str]:
    """The rows of the checklist: every acceptance criterion, and every requirement of the user's
    request that the story covers (the Engineer fills one ledger entry in per row)."""
    rows = ["", "Checklist to fill in before you finish:"]
    for number, criterion in enumerate(data.acceptance_criteria, start=1):
        rows.append(f"- AC{number}: {_inline(criterion)[:_ROW_CHARS]}")
    for requirement in data.story.get("requirements") or []:
        if isinstance(requirement, Mapping) and requirement.get("status") == "covered":
            rows.append(
                f"- {_inline(requirement.get('id', ''))}: "
                f"{_inline(requirement.get('text', ''))[:_ROW_CHARS]}"
            )
    return rows if len(rows) > 2 else []


def _metadata(repository: RepositoryContext) -> str:
    meta = repository.metadata
    stack = ", ".join(meta.languages) or "not detected"
    if repository.marker_files:
        stack += f" (from {', '.join(repository.marker_files)})"
    return "\n".join(
        [
            f"- Repository: {_inline(meta.name)}",
            f"- Base branch: {_inline(meta.base_branch or 'unknown')}",
            "- Feature branch (managed by the system): "
            f"{_inline(meta.feature_branch or 'unassigned')}",
            f"- Detected stack: {stack}",
        ]
    )


def _section8(body: str) -> str:
    token = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    heading = dict(template.SECTIONS)["repository_material"]
    return "\n\n".join(
        [
            heading,
            template.UNTRUSTED_NOTICE,
            template.FENCE_BEGIN.format(token=token),
            body or template.NO_MATERIAL,
            template.FENCE_END.format(token=token),
        ]
    )


def _repository_material(
    repository: RepositoryContext,
    budget_chars: int,
    *,
    project_context: str = "",
    branch_diff: str = "",
    style_guide: str = "",
    reference_files: str = "",
) -> tuple[str, dict[str, bool]]:
    """Reference files, style guide, project context, branch diff, instruction files, then the
    tree, as the budget allows."""
    parts: list[tuple[str, str, str]] = []  # (kind, label, text)
    if reference_files:
        parts.append(
            (
                "reference_files",
                "reference files",
                f"{template.REFERENCE_FILES_HEADING}\n{reference_files}",
            )
        )
    if style_guide:
        parts.append(
            ("style_guide", "style guide", f"{template.STYLE_GUIDE_HEADING}\n{style_guide}")
        )
    if project_context:
        parts.append(
            (
                "project_context",
                "project context",
                f"{template.PROJECT_CONTEXT_HEADING}\n{project_context}",
            )
        )
    if branch_diff:
        parts.append(
            ("branch_diff", "branch diff", f"{template.BRANCH_DIFF_HEADING}\n{branch_diff}")
        )
    for item in repository.instruction_files:
        parts.append(("repo_instructions", item.path, f"### File: {item.path}\n{item.text}"))
    if repository.skipped_files:
        notes = "\n".join(f"- {note}" for note in repository.skipped_files)
        parts.append(("repo_instructions", "skipped files", f"### Files not loaded\n{notes}"))
    if repository.file_tree:
        tree = "\n".join(repository.file_tree)
        if repository.tree_omitted_entries:
            tree += f"\n[truncated: {repository.tree_omitted_entries} more entries omitted]"
        parts.append(("file_tree", "file tree", f"### File tree (partial listing)\n{tree}"))

    truncations = {
        "repo_instructions": False,
        "file_tree": False,
        "project_context": False,
        "style_guide": False,
        "branch_diff": False,
        "reference_files": False,
    }
    chunks: list[str] = []
    omitted: list[str] = []
    used = 0
    room = budget_chars - _OMISSION_NOTE_ROOM
    for kind, label, text in parts:
        separator = 2 if chunks else 0
        available = room - used - separator
        if len(text) <= available:
            chunks.append(text)
            used += len(text) + separator
        elif available >= _MIN_USEFUL_CHARS:
            keep = text[: available - 48]
            cut = len(text.encode("utf-8")) - len(keep.encode("utf-8"))
            chunks.append(f"{keep.rstrip()}\n[truncated: {cut} bytes omitted]")
            used = room
            truncations[kind] = True
        else:
            omitted.append(label)
            truncations[kind] = True
    if omitted:
        chunks.append(f"[omitted (context budget): {len(omitted)} item(s) not included]")
    return "\n\n".join(chunks), truncations


def _check_required(bodies: Mapping[str, str], budget: ContextBudget) -> None:
    limits = {
        "story": budget.story_max_chars,
        "acceptance_criteria": budget.acceptance_criteria_max_chars,
        "design": budget.design_max_chars,
    }
    if "attachments" in bodies:
        limits["attachments"] = budget.attachments_max_chars
    sizes = {key: len(bodies[key]) for key in limits}
    over = [
        f"{key} is {sizes[key]} chars (limit {limit})"
        for key, limit in limits.items()
        if sizes[key] > limit
    ]
    if over:
        raise ContextTooLargeError(
            "required section(s) exceed their size limit and are never truncated: "
            + "; ".join(over),
            sizes=sizes,
            limits=limits,
        )


def _sizes(bodies: Mapping[str, str], prefix_chars: int) -> dict[str, int]:
    return {**{key: len(body) for key, body in bodies.items()}, "prefix_total": prefix_chars}
