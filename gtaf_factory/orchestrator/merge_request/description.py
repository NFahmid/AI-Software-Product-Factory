"""The Draft merge request's title and description, as pure functions.

``build_mr_title`` and ``build_mr_description`` take plain data and return text. No database, no
GitLab, no clock, no model: the same data always gives the same text, which is what the
description hash in the MR artefact relies on. The data comes from stored artefacts
(``gtaf_factory.orchestrator.merge_request.inputs``); nothing here is free text from a model.

**Everything that came from an artefact is untrusted** (a story title, a file name, a review's
summary all trace back to repository content or model output), so it is treated as data, never
as markup:

* It is cleaned (``clean_text``): control, zero-width and bidirectional characters become spaces,
  secrets and token-looking strings are redacted, URLs and internal host names are removed, the
  text is collapsed to one line and cut to a length limit.
* It is then made inert (``plain``): it reads as ordinary text, but ``<``, ``>``, ``*``, ``_``,
  ``[``, ``]`` and ``|`` are escaped, and the only things that could act in GitLab (``@mentions``,
  ``#issue`` / ``!MR`` / ``~label`` references) are put in code spans. Literal values (a path, a
  branch, a commit id) are shown in a code span (``code``) where GitLab renders nothing.
* No inserted text can start a line as markup: every line begins with this module's own marker
  (``- ``, ``1. ``, ``## ``, ``|``, ``> ``), and a leading ``/``, ``#``, ``-`` is escaped. That
  matters because a description line starting with ``/`` is a GitLab *quick action* and would be
  executed with the bot's permissions when the MR is created.
* The full design and review documents are embedded in collapsed ``<details>`` blocks after
  ``safe_document`` has cleaned them line by line (HTML escaped, quick actions and mentions
  defused), so they are readable on the MR page without leaving it.

The layout is for people: a status table at the top, section titles in headings, field names in
bold and the values as plain text, tables for lists of things, and the long artefact ids replaced
by their first eight characters next to the human-readable name (``US-001``, ``REV-001``).

Logs, prompts, diffs and harness output are never inputs, so none can appear.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field

from gtaf_factory.factory_common.redaction import default_redactor, redact_secrets

#: Section headings, in order (the contract of the description's structure).
SECTIONS: tuple[str, ...] = (
    "Summary",
    "Feature",
    "Requirements",
    "Design",
    "Implementation",
    "Tests and CI",
    "AI Review",
    "Traceability",
)

MAX_TITLE_CHARS = 200
MAX_DESCRIPTION_CHARS = 100_000

# Limits per kind of text and per list, so the description stays short whatever the artefacts hold.
_LINE = 300
_LONG = 700
_MAX_CRITERIA = 30
_MAX_SCENARIOS = 15
_MAX_FILES = 50
_MAX_CHECKS = 30
_MAX_ISSUES = 15
_MAX_IDS = 20

NOT_RECORDED = "_not recorded_"

#: First thing on the page: a person opening the MR must see that no human wrote or checked it yet.
AI_NOTICE = (
    "> **⚠️ AI-generated merge request.** These changes and this merge request were made by AI. "
    "Please verify the changes carefully before approving or merging."
)

# ``@user``, ``#12``, ``!3``, ``~label``, ``%milestone``, ``$snippet``, ``&epic``: GitLab turns each
# into a mention or a link (and a mention notifies the person), so just these get a code span.
_RISKY_RE = re.compile(r"(?<![\w`/\\])[@#!~%$&]\w[\w\-./]*")
_MD_SPECIAL_RE = re.compile(r"([\\*_\[\]|$~])")
_LINE_START_CHARS = "#-+/=~"
_ORDERED_START_RE = re.compile(r"^\d+[.)]")
_REF_RE = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r"(?:\s+v(\d+))?(?:\s+\((.+)\))?$",
    re.I,
)
_STATUS_LABELS = {
    "passed": "✅ Passed",
    "success": "✅ Passed",
    "failed": "❌ Failed",
    "canceled": "⏭️ Canceled",
    "cancelled": "⏭️ Canceled",
    "manual": "⏭️ Manual",
    "timed_out": "❌ Timed out",
    "skipped": "⏭️ Skipped",
    "rejected": "❌ Rejected",
    "error": "❌ Error",
}
_FILE_STATUSES = frozenset({"added", "modified", "deleted", "renamed", "copied"})

_URL_RE = re.compile(r"(?i)\b(?:[a-z][a-z0-9+.\-]*)://\S+|\bwww\.\S+")
_HOST_RE = re.compile(
    r"(?i)\blocalhost\b(?::\d+)?"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b(?::\d+)?"
    r"|\b[a-z0-9][a-z0-9\-.]*\.(?:internal|local|corp|lan|intranet|home|test)\b(?::\d+)?"
    # ``formatYear.test.mjs`` is a file, not a host on the reserved ``.test`` domain.
    r"(?!\.(?:[cm]?[jt]sx?|py|json|md|css|scss|html?|vue|svelte|snap|ya?ml|rb|go|rs|java|php)\b)"
)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S
)
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_TOKEN_RE = re.compile(r"\b(?:gh[pousr]|xox[abprs])[-_][A-Za-z0-9_\-]{16,}")


@dataclass(frozen=True)
class FileChange:
    path: str
    status: str | None = None
    additions: int | None = None
    deletions: int | None = None
    #: True when the last iteration touched the file, False when an earlier one did; None when
    #: that is not known (the table then has no such column).
    this_iteration: bool | None = None


@dataclass(frozen=True)
class PipelineJobInfo:
    """One job of the project's own GitLab pipeline."""

    name: str
    status: str


@dataclass(frozen=True)
class ProjectPipelineInfo:
    """The project's own GitLab CI pipeline for the branch, as opposed to the factory's checks.

    ``status`` is GitLab's (``success``, ``failed``, ...) or ``not_read`` (it could not be read;
    ``note`` says why) or ``not_found`` (GitLab ran no pipeline for the branch).
    """

    status: str
    pipeline_id: int | None = None
    jobs: Sequence[PipelineJobInfo] = ()
    note: str = ""


@dataclass(frozen=True)
class TestRunInfo:
    __test__ = False  # not a pytest class

    status: str | None = None
    passed: bool | None = None
    tests_passed: int | None = None
    tests_failed: int | None = None
    tests_errors: int | None = None
    duration_seconds: float | None = None


@dataclass(frozen=True)
class CheckInfo:
    name: str
    status: str  # a CI check status: passed, failed, timed_out, skipped, rejected, error
    required: bool = True
    duration_seconds: float | None = None


@dataclass(frozen=True)
class IssueInfo:
    description: str
    id: str | None = None
    category: str | None = None
    severity: str | None = None


@dataclass(frozen=True)
class ScenarioInfo:
    scenario_id: str
    description: str


@dataclass(frozen=True)
class CriterionInfo:
    """The reviewer's verdict on one acceptance criterion (``AC1`` is the first)."""

    criterion_id: str
    verdict: str  # met, not_met, not_verifiable
    evidence: str = ""


@dataclass(frozen=True)
class AttachmentInfo:
    """A file attached to the request: named, never quoted."""

    filename: str
    purpose: str
    sha256: str


@dataclass(frozen=True)
class IterationData:
    """One turn of the correction loop, as the traceability service reports it."""

    iteration: int
    engineering_run: str = ""
    commit_sha: str | None = None
    ci_result: str | None = None
    review: str | None = None
    review_decision: str | None = None


@dataclass(frozen=True)
class MrDescriptionData:
    # Feature / requirements (the story)
    story_id: str
    story_title: str
    as_a: str = ""
    i_want: str = ""
    so_that: str = ""
    acceptance_criteria: Sequence[str] = ()
    #: The files attached to the request (the section is left out when there are none).
    attachments: Sequence[AttachmentInfo] = ()
    # Design reference
    design_id: str = ""
    design_overview: str = ""
    test_scenarios: Sequence[ScenarioInfo] = ()
    # Implementation
    branch: str = ""
    commit_sha: str = ""
    iteration: int | None = None
    changed_files: Sequence[FileChange] = ()
    # Tests (the engineering step's own run) and CI
    test_run: TestRunInfo | None = None
    checks: Sequence[CheckInfo] = ()
    #: The project's own GitLab pipeline, shown apart from the factory's sandbox checks.
    project_pipeline: ProjectPipelineInfo | None = None
    #: What no check covered (``inputs.not_verified``), so "checks passed" is not read as more.
    not_verified: Sequence[str] = ()
    #: The build check: "passed", "failed", "not_run", or "" when the caller did not look.
    build: str = ""
    # Review
    review_label: str = ""
    review_decision: str = ""
    review_summary: str = ""
    non_blocking_issues: Sequence[IssueInfo] = ()
    review_criteria: Sequence[CriterionInfo] = ()
    # The full documents, as markdown the factory rendered (embedded collapsed; ``safe_document``)
    design_document: str = ""
    review_document: str = ""
    # Traceability: lineage ids (and versions) of everything this MR was built from
    research_ids: Sequence[str] = ()
    story_artefact: str = ""
    design_artefact: str = ""
    engineering_run: str = ""
    ci_result: str = ""
    review_artefact: str = ""
    workflow_id: str = ""
    opportunity: str = ""
    #: every loop iteration, in order (the single run/CI/review fields above are the last one)
    iterations: Sequence[IterationData] = ()
    extra_trace: Sequence[tuple[str, str]] = field(default_factory=tuple)
    #: What a person approved before CI ran (``engineering.risky_changes``): deleted tests,
    #: install scripts, dependencies, build files. Listed so the MR reviewer sees them too.
    approved_risky_changes: Sequence[str] = ()
    #: Full automation: who it acted for, and each decision it took instead of a person
    #: (``AUTOMATIC_DECISION`` audit events). Empty for a workflow a person ran.
    automation_on_behalf_of: str = ""
    automatic_decisions: Sequence[str] = ()


# ----- cleaning ---------------------------------------------------------------------------------


def clean_text(value: object, max_len: int = _LINE) -> str:
    """One safe line of text from untrusted ``value`` (see the module docstring)."""
    text = "" if value is None else str(value)
    text = unicodedata.normalize("NFKC", text)
    # Control, format (zero-width, bidi overrides), surrogate and private-use characters.
    text = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in text)
    text = _scrub(text)
    text = " ".join(text.split())
    text = text.replace("`", "'")
    if len(text) > max_len:
        text = text[: max(0, max_len - 3)].rstrip() + "..."
    return text


def _scrub(text: str) -> str:
    """Secrets, token-looking strings, URLs and internal host names out of ``text``."""
    text = _PRIVATE_KEY_RE.sub("[REDACTED]", text)
    text = default_redactor.redact(text)
    text = redact_secrets(text)
    text = _AWS_KEY_RE.sub("[REDACTED]", text)
    text = _TOKEN_RE.sub("[REDACTED]", text)
    text = _URL_RE.sub("[link removed]", text)
    return _HOST_RE.sub("[host removed]", text)


def code(value: object, max_len: int = _LINE) -> str:
    """``value`` cleaned and shown as an inline code span (inert in GitLab markdown).

    For literal values: file paths, branch names, commit ids, identifiers.
    """
    text = clean_text(value, max_len)
    return f"`{text}`" if text else "_empty_"


def tcode(value: object, max_len: int = _LINE) -> str:
    """``code`` for a table cell: a pipe in the value must not end the cell."""
    return code(value, max_len).replace("|", "\\|")


def _escape(piece: str) -> str:
    """Markdown-escape a stretch of already cleaned text (no sigil tokens in it)."""
    piece = piece.replace("<", "&lt;").replace(">", "&gt;")
    return _MD_SPECIAL_RE.sub(r"\\\1", piece)


def _inert(line: str) -> str:
    """Make a line of cleaned text harmless as markdown, leaving no highlighting on it.

    ``@name``, ``#12``, ``!3``, ``~label``, ``%milestone``, ``$snippet`` and ``&epic`` would turn
    into mentions and links, so just those tokens are put in a code span. ``<``, ``>``, ``*``,
    ``_``, ``[``, ``]``, ``|`` and the backslash are escaped so no markup survives. The text
    cannot make a heading, a list item, a quote or a quick action: a leading character that
    would is escaped.
    """
    out: list[str] = []
    pos = 0
    for match in _RISKY_RE.finditer(line):
        out.append(_escape(line[pos : match.start()]))
        out.append(f"`{match.group()}`")
        pos = match.end()
    out.append(_escape(line[pos:]))
    text = "".join(out)
    if text and text[0] in _LINE_START_CHARS:
        text = "\\" + text
    else:
        text = _ORDERED_START_RE.sub(lambda m: m.group()[:-1] + "\\" + m.group()[-1], text)
    return text


def plain(value: object, max_len: int = _LINE) -> str:
    """``value`` cleaned and made harmless, but shown as ordinary text (not highlighted)."""
    text = clean_text(value, max_len)
    return _inert(text) if text else "_empty_"


def cell(value: object, max_len: int = _LINE) -> str:
    """``plain`` for a table cell."""
    return plain(value, max_len)


def _num(value: float | None) -> str:
    return "?" if value is None else f"{value:.1f}s"


def safe_document(markdown: str, *, max_chars: int = 30_000, demote: int = 2) -> str:
    """A markdown document made by this factory from untrusted values, safe to embed.

    The document's own structure (headings, lists, tables, its code spans) is kept so it renders
    as written; what is made safe is everything that could act on GitLab: secrets, URLs and
    internal hosts are removed, raw HTML and links are escaped, mention / issue / merge request
    tokens are put in code spans, and a line cannot begin with ``/`` (a quick action). Headings
    move down ``demote`` levels so they sit under the description's own headings.
    """
    out: list[str] = []
    size = 0
    for raw in unicodedata.normalize("NFKC", markdown).splitlines():
        line = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in raw)
        line = _scrub(line).rstrip()
        heading = re.match(r"^(#{1,6})( .*)$", line)
        if heading:
            line = "#" * min(6, len(heading.group(1)) + demote) + heading.group(2)
        pieces = re.split(r"(`[^`\n]*`)", line)
        for n, piece in enumerate(pieces):
            if n % 2 == 1:
                continue  # one of the document's own code spans: inert
            plain_part = _RISKY_RE.sub(lambda m: f"`{m.group()}`", piece)
            plain_part = plain_part.replace("<", "&lt;").replace(">", "&gt;")
            pieces[n] = re.sub(r"(?<!\\)([\[\]])", r"\\\1", plain_part)
        line = "".join(pieces)
        if line.lstrip().startswith("/"):
            line = "\\" + line.lstrip()
        size += len(line) + 1
        if size > max_chars:
            out.extend(["", "_The rest of this document is not shown._"])
            break
        out.append(line)
    return "\n".join(out).strip("\n")


def _details(summary: str, document: str) -> list[str]:
    body = safe_document(document)
    if not body:
        return []
    return ["", "<details>", f"<summary>{summary}</summary>", "", body, "", "</details>"]


# ----- references -------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Ref:
    short: str  # first 8 characters of the lineage id
    version: str  # "v1", or ""
    display: str  # "REV-001", "eng-09d678f3ca", or ""


def parse_ref(raw: object) -> _Ref:
    """``<uuid> v1 (REV-001)`` as ``(short id, version, display id)``; anything else as is."""
    text = "" if raw is None else str(raw)
    match = _REF_RE.match(text.strip())
    if match is None:
        return _Ref(clean_text(text, 40), "", "")
    return _Ref(
        match.group(1)[:8], f"v{match.group(2)}" if match.group(2) else "", match.group(3) or ""
    )


# ----- title ------------------------------------------------------------------------------------


MR_TITLE_TAG = "[AI Factory Bot]"


def build_mr_title(story_id: str, story_title: str) -> str:
    """``Draft: [AI Factory Bot] : <story title>`` on one line (GitLab's Draft prefix: the bot's
    merge request is never ready). The story id stays out of the title (it is in the branch name
    and the description); it is used only when the story has no title."""
    title = clean_text(story_title, MAX_TITLE_CHARS) or clean_text(story_id, 40)
    return f"Draft: {MR_TITLE_TAG} : {title}" if title else f"Draft: {MR_TITLE_TAG}"


# ----- description ------------------------------------------------------------------------------


def build_mr_description(data: MrDescriptionData) -> str:
    """The structured description (the AI notice, then the sections in ``SECTIONS`` order, with
    the attached files after the feature when there are any), from ``data`` only."""
    parts = [
        AI_NOTICE,
        _summary(data),
        _feature(data),
        *([_attachments(data)] if data.attachments else []),
        _requirements(data),
        _design(data),
        _implementation(data),
        _tests_and_ci(data),
        _review(data),
        *([_automation(data)] if data.automatic_decisions else []),
        _traceability(data),
    ]
    text = "\n\n".join(parts) + "\n"
    if len(text) > MAX_DESCRIPTION_CHARS:  # cannot happen with the per-list limits; be safe
        text = text[: MAX_DESCRIPTION_CHARS - 20].rstrip() + "\n\n[truncated]\n"
    return text


def description_hash(description: str) -> str:
    """SHA-256 of the description text (recorded in the MR artefact)."""
    return hashlib.sha256(description.encode("utf-8")).hexdigest()


def _section(title: str, lines: Sequence[str]) -> str:
    return "\n".join([f"## {title}", "", *lines])


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(" --- " for _ in header) + "|"]
    lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return lines


def _status(value: str | None) -> str:
    key = (value or "").strip().lower()
    label = _STATUS_LABELS.get(key)
    return label if label else plain(key.replace("_", " ") or "unknown", 40)


def _verdict(passed: bool | None) -> str:
    return "✅ Passed" if passed else "❌ Failed" if passed is False else "Unknown"


def _summary(d: MrDescriptionData) -> str:
    files = list(d.changed_files)
    added = sum(int(f.additions or 0) for f in files)
    removed = sum(int(f.deletions or 0) for f in files)
    rows = [("Story", f"**{plain(d.story_id, 40)}** {plain(d.story_title, _LINE)}")]

    required = [c for c in d.checks if c.required]
    if d.checks:
        ok = sum(1 for c in required if c.status == "passed")
        bad_optional = sum(1 for c in d.checks if not c.required and c.status != "passed")
        mark = "✅" if ok == len(required) else "❌"
        ci = f"{mark} {ok} of {len(required)} required checks passed"
        if bad_optional:
            ci += f" ({bad_optional} optional did not pass)"
        rows.append(("Factory checks (sandbox)", ci))
    if d.build and d.build != "passed":
        why = "the build check failed" if d.build == "failed" else "no build check ran"
        rows.append(("Build", f"⚠️ Not verified: {why}"))
    if d.project_pipeline is not None:
        rows.append(("Project pipeline", _pipeline_status(d.project_pipeline)))
    if d.test_run is not None:
        t = d.test_run
        counts = ""
        if t.tests_passed is not None or t.tests_failed is not None:
            counts = f" ({int(t.tests_passed or 0)} passed, {int(t.tests_failed or 0)} failed)"
        rows.append(("Tests", _verdict(t.passed) + counts))
    if d.review_decision:
        label = f" ({plain(d.review_label, 60)})" if d.review_label else ""
        rows.append(("AI review", f"{_decision(d.review_decision)}{label}"))
    if files:
        scope = " (whole branch)" if any(f.this_iteration is not None for f in files) else ""
        rows.append(
            (
                "Changes",
                f"{len(files)} file{'s' if len(files) != 1 else ''}, +{added} / -{removed}{scope}",
            )
        )
    if d.branch:
        sha = f" at commit {code(d.commit_sha[:8], 12)}" if d.commit_sha else ""
        rows.append(("Branch", f"{code(d.branch, 200)}{sha}"))
    return _section("Summary", _table(("Item", "Status"), [(f"**{k}**", v) for k, v in rows]))


def _pipeline_status(p: ProjectPipelineInfo) -> str:
    """One line for the Summary row: what GitLab's own pipeline did."""
    if p.status == "not_read":
        return "➖ Not read" + (f" ({plain(p.note, _LINE)})" if p.note else "")
    if p.status == "not_found":
        return "➖ No pipeline ran for this branch"
    label = _status(p.status)
    if not p.jobs and p.status != "success":
        label += " (no job ran)"
    return label


def _decision(decision: str) -> str:
    key = decision.strip().lower()
    return "✅ Passed" if key == "passed" else f"❌ {plain(key.replace('_', ' '), 40)}"


def _feature(d: MrDescriptionData) -> str:
    lines = [f"**{plain(d.story_id, 40)}: {plain(d.story_title, _LINE)}**", ""]
    for label, value in (("As a", d.as_a), ("I want", d.i_want), ("So that", d.so_that)):
        if value:
            lines.append(f"- **{label}:** {plain(value, _LONG)}")
    return _section("Feature", lines)


def _attachments(d: MrDescriptionData) -> str:
    files = list(d.attachments)
    rows = [
        (tcode(a.filename, 100), cell(a.purpose, 20), code(a.sha256[:12], 12))
        for a in files[:_MAX_FILES]
    ]
    lines = [
        "The person attached these files to the request; the factory's agents worked with them. "
        "Their contents are not part of this merge request.",
        "",
        *_table(("File", "Purpose", "SHA-256 (start)"), rows),
    ]
    if len(files) > _MAX_FILES:
        lines += ["", f"_{len(files) - _MAX_FILES} more files not shown_"]
    return _section("Attached files", lines)


def _requirements(d: MrDescriptionData) -> str:
    criteria = list(d.acceptance_criteria)
    if not criteria:
        return _section("Requirements", [NOT_RECORDED])
    lines = [f"{i}. {plain(c, _LONG)}" for i, c in enumerate(criteria[:_MAX_CRITERIA], start=1)]
    if len(criteria) > _MAX_CRITERIA:
        lines.append(f"- _{len(criteria) - _MAX_CRITERIA} more requirements not shown_")
    return _section("Requirements", lines)


def _design(d: MrDescriptionData) -> str:
    lines = []
    name = f"**{plain(d.design_id, 60)}**" if d.design_id else f"**Design** {NOT_RECORDED}"
    lines.append(f"{name}: {plain(d.design_overview, _LONG)}" if d.design_overview else name)
    scenarios = list(d.test_scenarios)
    if scenarios:
        rows = [
            (cell(s.scenario_id, 60), cell(s.description, _LINE))
            for s in scenarios[:_MAX_SCENARIOS]
        ]
        lines += ["", "**Test scenarios**", "", *_table(("ID", "Scenario"), rows)]
        if len(scenarios) > _MAX_SCENARIOS:
            lines += ["", f"_{len(scenarios) - _MAX_SCENARIOS} more scenarios not shown_"]
    lines += _details("Full design document", d.design_document)
    return _section("Design", lines)


def _implementation(d: MrDescriptionData) -> str:
    lines = [f"- **Branch:** {code(d.branch, 200)}"]
    lines.append(f"- **Commit:** {code(d.commit_sha[:8] if d.commit_sha else '', 12)}")
    if d.iteration is not None:
        lines.append(f"- **Engineering iteration:** {int(d.iteration)}")
    files = list(d.changed_files)
    if files:
        marked = any(f.this_iteration is not None for f in files)
        rows: list[tuple[str, ...]] = []
        for f in files[:_MAX_FILES]:
            lines_changed = (
                f"+{int(f.additions or 0)} / -{int(f.deletions or 0)}"
                if f.additions is not None or f.deletions is not None
                else ""
            )
            row: tuple[str, ...] = (tcode(f.path, 200), _file_status(f.status), lines_changed)
            if marked:
                row += ("✅" if f.this_iteration else "",)
            rows.append(row)
        header = ("File", "Change", "Lines") + (("Last iteration",) if marked else ())
        lines += [
            "",
            f"**Changed files ({len(files)})**",
            "",
            *_table(header, rows),
        ]
        if len(files) > _MAX_FILES:
            lines += ["", f"_{len(files) - _MAX_FILES} more files not shown_"]
    else:
        lines.append(f"- **Changed files:** {NOT_RECORDED}")
    if d.approved_risky_changes:
        lines += [
            "",
            "**Risky changes a person approved before CI ran** (check them in this review too)",
            "",
            *[f"- {plain(item, 300)}" for item in list(d.approved_risky_changes)[:_MAX_FILES]],
        ]
    return _section("Implementation", lines)


def _automation(d: MrDescriptionData) -> str:
    who = plain(d.automation_on_behalf_of, 120) or "the person who turned it on"
    lines = [
        f"This change was made by **full automation** from a ClickUp backlog task, on behalf of "
        f"{who}. Nobody approved the steps below by hand: review them with the code.",
        "",
        *[f"- {plain(item, 300)}" for item in list(d.automatic_decisions)[:40]],
    ]
    return _section("Decided automatically by the factory", lines)


def _file_status(status: str | None) -> str:
    key = (status or "").strip().lower()
    return key.capitalize() if key in _FILE_STATUSES else plain(key, 20) if key else ""


def _tests_and_ci(d: MrDescriptionData) -> str:
    lines: list[str] = []
    t = d.test_run
    if t is None:
        lines.append(f"**Engineering test run:** {NOT_RECORDED}")
    else:
        detail = []
        if t.tests_passed is not None or t.tests_failed is not None or t.tests_errors is not None:
            detail.append(
                f"{int(t.tests_passed or 0)} passed, {int(t.tests_failed or 0)} failed, "
                f"{int(t.tests_errors or 0)} errors"
            )
        if t.duration_seconds is not None:
            detail.append(_num(t.duration_seconds))
        suffix = f" ({', '.join(detail)})" if detail else ""
        lines.append(f"**Engineering test run:** {_verdict(t.passed)}{suffix}")
    checks = list(d.checks)
    lines += ["", "**Factory checks (sandbox)**", ""]
    if not checks:
        lines.append(NOT_RECORDED)
    else:
        rows = [
            (
                cell(c.name, 100),
                _status(c.status),
                _num(c.duration_seconds),
                "Required" if c.required else "Optional",
            )
            for c in checks[:_MAX_CHECKS]
        ]
        lines += _table(("Check", "Result", "Time", "Type"), rows)
        if len(checks) > _MAX_CHECKS:
            lines += ["", f"_{len(checks) - _MAX_CHECKS} more checks not shown_"]
    pipeline = d.project_pipeline
    if pipeline is not None:
        lines += ["", f"**Project pipeline (GitLab)**: {_pipeline_status(pipeline)}", ""]
        jobs = list(pipeline.jobs)
        if jobs:
            job_rows = [(cell(j.name, 100), _status(j.status)) for j in jobs[:_MAX_CHECKS]]
            lines += _table(("Job", "Result"), job_rows)
        elif pipeline.status not in {"not_read", "not_found", "success"}:
            lines.append("The pipeline ended before any job was created.")
    if d.not_verified:
        lines += ["", "**Not verified**", ""]
        lines += [f"- {plain(item, _LONG)}" for item in d.not_verified[:_MAX_ISSUES]]
    return _section("Tests and CI", lines)


def _review(d: MrDescriptionData) -> str:
    head = _decision(d.review_decision) if d.review_decision else "n/a"
    if d.review_label:
        head += f" ({plain(d.review_label, 60)})"
    lines = [f"**Decision:** {head}"]
    if d.review_summary:
        lines += ["", f"> {plain(d.review_summary, _LONG)}"]
    criteria = list(d.review_criteria)
    if criteria:
        rows = []
        for c in criteria[:_MAX_CRITERIA]:
            number = re.sub(r"\D", "", c.criterion_id)
            index = int(number) - 1 if number else -1
            text = d.acceptance_criteria[index] if 0 <= index < len(d.acceptance_criteria) else ""
            rows.append(
                (
                    number or cell(c.criterion_id, 10),
                    cell(text, 90) if text else "",
                    _criterion_verdict(c.verdict),
                    cell(c.evidence, _LINE),
                )
            )
        lines += [
            "",
            "**Requirements checked**",
            "",
            *_table(("#", "Requirement", "Verdict", "Evidence"), rows),
        ]
    issues = list(d.non_blocking_issues)
    lines += ["", "**Non-blocking issues**", ""]
    if not issues:
        lines.append("None.")
    else:
        for i in issues[:_MAX_ISSUES]:
            tags = " / ".join(plain(x, 40) for x in (i.severity, i.category) if x)
            ident = f"**{plain(i.id, 20)}**" if i.id else "-"
            where = f" ({tags})" if tags else ""
            lines.append(f"- {ident}{where}: {plain(i.description, _LINE)}")
        if len(issues) > _MAX_ISSUES:
            lines.append(f"- _{len(issues) - _MAX_ISSUES} more not shown_")
    lines += _details("Full review report", d.review_document)
    return _section("AI Review", lines)


def _criterion_verdict(verdict: str) -> str:
    key = verdict.strip().lower()
    return {"met": "✅ Met", "not_met": "❌ Not met", "not_verifiable": "⚠️ Not verifiable"}.get(
        key, plain(key.replace("_", " "), 30)
    )


def _traceability(d: MrDescriptionData) -> str:
    rows: list[tuple[str, str, str, str]] = []
    research = list(d.research_ids)
    for r in research[:_MAX_IDS]:
        rows.append(("Research", "", "", code(parse_ref(r).short, 12)))
    if len(research) > _MAX_IDS:
        rows.append(("Research", f"+{len(research) - _MAX_IDS} more", "", ""))
    if not research:
        rows.append(("Research", NOT_RECORDED, "", ""))

    def add(item: str, raw: str, name: str = "") -> None:
        if not raw:
            rows.append((item, NOT_RECORDED, "", ""))
            return
        ref = parse_ref(raw)
        label = ref.display or name
        rows.append((item, cell(label, 80) if label else "", ref.version, code(ref.short, 12)))

    add("Opportunity", d.opportunity)
    add("Story", d.story_artefact, d.story_id)
    add("Design", d.design_artefact, d.design_id)
    add("Engineering run", d.engineering_run)
    rows.append(("Commit", "", "", code(d.commit_sha[:8], 12) if d.commit_sha else NOT_RECORDED))
    add("Review", d.review_artefact, d.review_label)
    add("CI result", d.ci_result)
    rows.append(
        (
            "Workflow",
            "",
            "",
            code(parse_ref(d.workflow_id).short, 12) if d.workflow_id else NOT_RECORDED,
        )
    )
    for label, value in d.extra_trace:
        ref_text, _, commit = str(value).partition(" @ ")
        ref = parse_ref(ref_text)
        at = f"at commit {code(commit[:12], 20)}" if commit else ""
        rows.append((cell(label, 60), at, "", code(ref.short, 12)))

    lines = [
        "Every artefact this merge request was built from, oldest first. The short id is the "
        "start of the artefact's full id; the factory's trace view shows the whole chain.",
        "",
        *_table(("Item", "Name", "Version", "ID"), [(f"**{a}**", b, c, e) for a, b, c, e in rows]),
    ]
    iterations = list(d.iterations)
    if len(iterations) > 1:
        it_rows = []
        for it in iterations[:_MAX_IDS]:
            ci = parse_ref(it.ci_result) if it.ci_result else None
            review = parse_ref(it.review) if it.review else None
            verdict = f" ({_decision(it.review_decision)})" if it.review_decision else ""
            it_rows.append(
                (
                    str(int(it.iteration)),
                    code(it.commit_sha[:8], 12) if it.commit_sha else NOT_RECORDED,
                    cell(ci.display or ci.short, 60) if ci else NOT_RECORDED,
                    (cell(review.display or review.short, 60) + verdict)
                    if review
                    else NOT_RECORDED,
                )
            )
        lines += ["", f"**Correction iterations ({len(iterations)})**", ""]
        lines += _table(("Iteration", "Commit", "CI result", "Review"), it_rows)
        if len(iterations) > _MAX_IDS:
            lines += ["", f"_{len(iterations) - _MAX_IDS} more iterations not shown_"]
    return _section("Traceability", lines)
