"""Reviewer output checks that do not depend on the model behaving: parsing and cross-field rules.

Same split as the PM and Design agents: this module is pure (no database, no orchestrator), and
the JSON-Schema-level check is the existing validation layer
(``gtaf_factory.orchestrator.validation.ArtefactValidator``, invoked by
``gtaf_factory.orchestrator.review.service.ReviewService``). What lives here is what a schema cannot say:

* ``parse_review_output`` turns the raw completion into a dict (JSON only; a Markdown fence the
  model added despite the instructions is tolerated, like in ``gtaf_factory.orchestrator.pm.parsing``).
* ``check_review_guardrails``: the decision rules that protect the pipeline.
* ``check_review_consistency``: the review checked against its own review context.

A violation is an *invalid output*: the caller retries with the violations as correction
feedback. Nothing is silently fixed. The consistency check runs alongside the guardrails; it replaces nothing.

Decision rules (``check_review_guardrails``):

1. ``passed`` with a non-empty ``blocking_issues`` is a contradiction.
2. ``passed`` when the CI result does not show a pass (a required check failed, was skipped or
   could not run) is never accepted, whatever the model says: CI is authoritative (FR-10).
3. ``passed`` with an acceptance criterion ``not_met``, a blocking test gap or a blocking
   security concern is a contradiction.
4. ``changes_required`` and ``failed`` must give the Engineering Agent something to act on: a
   blocking issue, an unmet criterion, a blocking test gap or a blocking security concern.

Consistency rules (``check_review_consistency``), against the ``ReviewContext``:

5. ``criteria_results`` covers every acceptance criterion of the story exactly once: no missing,
   duplicate or unknown ``AC<n>``.
6. A ``met`` verdict cites at least one reference as evidence.
7. Every reference exists in the context: evidence references and issue locations must be a
   changed file (optionally ``path:line`` or ``path:start-end``) or, for evidence, a CI check name;
   a test gap's criterion must be one of the story's.
8. Finding ids are unique across blocking issues, non-blocking issues, test gaps and security
   concerns.
9. The model did not cite an artefact other than the ones in the context.

The decision values are the schema's (``gtaf_factory.schemas.enums.ReviewDecision``); none are invented.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from gtaf_factory.agents.reviewer.context import ReviewContext
from gtaf_factory.factory_common.json_repair import parse_model_json
from gtaf_factory.schemas.enums import ReviewDecision

_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")
_SHOWN = 8  # how many valid names an error message lists


class ReviewOutputParseError(Exception):
    """The raw completion is not a JSON object. Handled like a failed validation (retry)."""


def parse_review_output(raw_content: str) -> dict[str, Any]:
    """Parse ``raw_content`` into the review dict. Performs no schema validation."""
    try:
        parsed, _repaired = parse_model_json(raw_content)
    except json.JSONDecodeError as exc:
        raise ReviewOutputParseError(f"Reviewer response was not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ReviewOutputParseError("Reviewer response must be a JSON object.")
    return parsed


class GuardrailCode(StrEnum):
    # Decision rules.
    PASSED_WITH_BLOCKING_ISSUES = "passed_with_blocking_issues"
    PASSED_WITH_CI_NOT_PASSED = "passed_with_ci_not_passed"
    PASSED_WITH_UNMET_CRITERION = "passed_with_unmet_criterion"
    PASSED_WITH_BLOCKING_FINDING = "passed_with_blocking_finding"
    BLOCKING_ISSUE_MISSING = "blocking_issue_missing"  # nothing actionable for Engineering
    # Consistency with the review context.
    CRITERION_MISSING = "criterion_missing"
    CRITERION_DUPLICATE = "criterion_duplicate"
    CRITERION_UNKNOWN = "criterion_unknown"
    EVIDENCE_MISSING = "evidence_missing"
    UNKNOWN_REFERENCE = "unknown_reference"
    DUPLICATE_ID = "duplicate_id"
    # Strict evidence.
    EVIDENCE_CHECK_ONLY = "evidence_check_only"  # "met" on CI check names alone
    LINE_OUT_OF_RANGE = "line_out_of_range"  # path:line past the end of the changed file


@dataclass(frozen=True, slots=True)
class GuardrailViolation:
    code: GuardrailCode
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "code": self.code.value, "message": self.message}


def _as_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _blocking(entry: Any) -> bool:
    """A test gap or security concern that must be fixed (``review/1`` entries are strings)."""
    return isinstance(entry, Mapping) and entry.get("blocking") is True


def _real(issue: Any) -> bool:
    """A blocking issue with something in it (a string, or a structured issue's description)."""
    text = issue.get("description") if isinstance(issue, Mapping) else issue
    return bool(str(text or "").strip())


def check_review_guardrails(
    content: Mapping[str, Any],
    *,
    ci_passed: bool,
    ci_failed_required: Sequence[str] = (),
) -> list[GuardrailViolation]:
    """Decision-rule violations in the schema-valid review ``content`` (empty when consistent).

    ``ci_passed`` and ``ci_failed_required`` come from the CI result that went into the review
    context, never from the model's output.
    """
    decision = ReviewDecision(content["decision"])
    blocking = _as_list(content.get("blocking_issues"))
    unmet = [
        r
        for r in _as_list(content.get("criteria_results"))
        if isinstance(r, Mapping) and r.get("verdict") == "not_met"
    ]
    gaps = [g for g in _as_list(content.get("test_gaps")) if _blocking(g)]
    concerns = [c for c in _as_list(content.get("security_concerns")) if _blocking(c)]
    violations: list[GuardrailViolation] = []

    if decision is ReviewDecision.PASSED:
        if blocking:
            violations.append(
                GuardrailViolation(
                    GuardrailCode.PASSED_WITH_BLOCKING_ISSUES,
                    "decision",
                    f"decision is 'passed' but blocking_issues has {len(blocking)} entr"
                    f"{'y' if len(blocking) == 1 else 'ies'}. A review with blocking issues "
                    "cannot pass: use 'changes_required' (or 'failed'), or, if an issue is "
                    "not really blocking, move it to non_blocking_issues.",
                )
            )
        if unmet:
            ids = ", ".join(str(r.get("criterion_id")) for r in unmet)
            violations.append(
                GuardrailViolation(
                    GuardrailCode.PASSED_WITH_UNMET_CRITERION,
                    "decision",
                    f"decision is 'passed' but criteria_results has a 'not_met' verdict ({ids}). "
                    "A change that does not meet an acceptance criterion cannot pass.",
                )
            )
        if gaps or concerns:
            what = " and ".join(
                part
                for part in (
                    "a blocking test gap" if gaps else "",
                    "a blocking security concern" if concerns else "",
                )
                if part
            )
            violations.append(
                GuardrailViolation(
                    GuardrailCode.PASSED_WITH_BLOCKING_FINDING,
                    "decision",
                    f"decision is 'passed' but the review contains {what}. Either it does not "
                    "block (set blocking to false) or the decision cannot be 'passed'.",
                )
            )
        if not ci_passed:
            named = f" ({', '.join(ci_failed_required)})" if ci_failed_required else ""
            violations.append(
                GuardrailViolation(
                    GuardrailCode.PASSED_WITH_CI_NOT_PASSED,
                    "decision",
                    "decision is 'passed' but the CI results show that required checks did not "
                    f"pass{named}. CI is authoritative and cannot be argued away: the decision "
                    "cannot be 'passed'.",
                )
            )
    elif not (any(_real(i) for i in blocking) or unmet or gaps or concerns):
        violations.append(
            GuardrailViolation(
                GuardrailCode.BLOCKING_ISSUE_MISSING,
                "blocking_issues",
                f"decision is '{decision.value}' but there is nothing for the Engineering Agent "
                "to act on: no blocking issue, no 'not_met' criterion, no blocking test gap and "
                "no blocking security concern. List at least one blocking issue that says what "
                "must change, citing evidence.",
            )
        )
    return violations


def _file_ref(ref: str) -> str:
    """The path part of a file reference (``app.py:12-20`` -> ``app.py``)."""
    return _LINE_SUFFIX_RE.sub("", ref.strip())


def _resolves(ref: str, files: frozenset[str], checks: frozenset[str]) -> bool:
    """A changed file (optionally ``:line``, ``:a-b`` or ``:symbol``) or a CI check name.

    ``tests/test_cli.py:test_delete_keeps_others`` names a changed file just as clearly as
    ``tests/test_cli.py:40``; refusing it cost a whole regeneration (workflow f36cadcc).
    """
    cleaned = ref.strip()
    return (
        _file_ref(cleaned) in files
        or cleaned.split(":", 1)[0] in files
        or cleaned.split("::", 1)[0] in files
        or cleaned in checks
    )


def repair_references(content: dict[str, Any], context: ReviewContext) -> dict[str, Any]:
    """Drop references the model got wrong where nothing depends on them, instead of retrying.

    * An evidence reference that names neither a changed file nor a CI check is removed. A "met"
      verdict that is left with no reference at all is not repaired: the consistency check then
      asks the model for real evidence, as before.
    * A finding's ``location`` that is not a changed file becomes null (it is optional).

    Returns a repaired copy; ``content`` is not modified. Everything that decides the outcome
    (verdicts, findings, decision) is left exactly as the model wrote it, and a value of the wrong
    shape is left alone for the schema validation to report.
    """
    files = context.known_files
    checks = context.ci.check_names
    repaired = dict(content)
    if isinstance(content.get("criteria_results"), list):
        repaired["criteria_results"] = _repaired_results(content["criteria_results"], files, checks)
    for field in ("blocking_issues", "non_blocking_issues", "security_concerns"):
        if isinstance(content.get(field), list):
            repaired[field] = [_repaired_location(entry, files) for entry in content[field]]
    return repaired


def _repaired_results(
    results_in: list[Any], files: frozenset[str], checks: frozenset[str]
) -> list[Any]:
    results = []
    for result in results_in:
        if not isinstance(result, Mapping):
            results.append(result)
            continue
        refs = [str(r) for r in _as_list(result.get("evidence_refs"))]
        kept = [r for r in refs if _resolves(r, files, checks)]
        if result.get("verdict") == "met" and not kept:
            kept = refs  # leave it for the consistency check to reject
        if not isinstance(result.get("evidence_refs"), list):
            results.append(result)  # wrong shape: the schema check reports it
            continue
        results.append({**result, "evidence_refs": kept})
    return results


def _repaired_location(entry: Any, files: frozenset[str]) -> Any:
    location = entry.get("location") if isinstance(entry, Mapping) else None
    if (
        isinstance(location, str)
        and location.strip()
        and not _resolves(location, files, frozenset())
    ):
        return {**entry, "location": None}
    return entry


def _listing(names: Sequence[str] | frozenset[str]) -> str:
    ordered = sorted(names)
    shown = ", ".join(ordered[:_SHOWN])
    return shown + (f", ... ({len(ordered)} in all)" if len(ordered) > _SHOWN else "")


_LINE_REF_RE = re.compile(r"^(?P<path>.+?):(?P<start>\d+)(?:-(?P<end>\d+))?$")


def _line_problem(ref: str, line_counts: Mapping[str, int]) -> str | None:
    """Why ``path:line`` (or ``path:a-b``) cannot be right, or None.

    Only files whose whole text the review holds are checked (a cut file's length is unknown).
    """
    match = _LINE_REF_RE.match(ref.strip())
    if match is None or match["path"] not in line_counts:
        return None
    count = line_counts[match["path"]]
    last = int(match["end"] or match["start"])
    first = int(match["start"])
    if first < 1 or last < first:
        return f"'{ref}' is not a valid line range"
    if last > count:
        return f"'{ref}' points past the end of {match['path']} ({count} lines after the change)"
    return None


def _strict_evidence(
    results: Sequence[Mapping[str, Any]],
    context: ReviewContext,
    checks: frozenset[str],
    add: Any,
) -> None:
    """A "met" verdict must point at the changed code, at lines that exist.

    The audit of six Flutter merge requests found "met" verdicts backed by a bare check name
    ("test") or by a test that did not exist ("both views are covered by tests"). A check name
    says something passed, not which behaviour was tested, so it can support a verdict but not be
    its only evidence; and a line reference must be inside the file it names.
    """
    line_counts = {
        f.path: f.text.count("\n") + (0 if f.text.endswith("\n") else 1)
        for f in context.full_files
        if not f.truncated
    }
    for index, result in enumerate(results):
        refs = [str(r).strip() for r in _as_list(result.get("evidence_refs"))]
        where = f"criteria_results[{index}].evidence_refs"
        if result.get("verdict") == "met" and refs and all(r in checks for r in refs):
            add(
                GuardrailCode.EVIDENCE_CHECK_ONLY,
                where,
                f"{result.get('criterion_id')} is 'met' on CI check names alone "
                f"({', '.join(refs)}). Cite the changed file and line that implement it, and, "
                "when one exists, the test that exercises it; a check name only says that something "
                "passed, not what was tested.",
            )
        for ref in refs:
            problem = _line_problem(ref, line_counts)
            if problem is not None:
                add(
                    GuardrailCode.LINE_OUT_OF_RANGE,
                    where,
                    f"{problem}. Cite a line that exists in the changed file.",
                )


def check_review_consistency(
    content: Mapping[str, Any], context: ReviewContext, *, strict_evidence: bool = True
) -> list[GuardrailViolation]:
    """Violations of the rules that need the review context (coverage, references, ids).

    ``strict_evidence`` adds the evidence rules of ``_strict_evidence`` (turned off with the
    ``reviewer_strict_evidence`` setting).
    """
    violations: list[GuardrailViolation] = []

    def add(code: GuardrailCode, path: str, message: str) -> None:
        violations.append(GuardrailViolation(code, path, message))

    expected = [f"AC{n}" for n in range(1, len(context.acceptance_criteria) + 1)]
    results = [r for r in _as_list(content.get("criteria_results")) if isinstance(r, Mapping)]
    seen = Counter(str(r.get("criterion_id")) for r in results)
    for ident in expected:
        if seen[ident] == 0:
            add(
                GuardrailCode.CRITERION_MISSING,
                "criteria_results",
                f"{ident} has no entry. Give exactly one entry for each of the "
                f"{len(expected)} acceptance criteria ({expected[0]}..{expected[-1]}).",
            )
    for ident, count in seen.items():
        if ident not in expected:
            add(
                GuardrailCode.CRITERION_UNKNOWN,
                "criteria_results",
                f"'{ident}' is not an acceptance criterion of this story (valid: "
                f"{', '.join(expected)}).",
            )
        elif count > 1:
            add(
                GuardrailCode.CRITERION_DUPLICATE,
                "criteria_results",
                f"{ident} has {count} entries. Give exactly one entry per criterion.",
            )

    files = context.known_files
    checks = context.ci.check_names

    def resolves(ref: str, *, allow_check: bool) -> bool:
        return _resolves(ref, files, checks if allow_check else frozenset())

    for index, result in enumerate(results):
        refs = [str(r) for r in _as_list(result.get("evidence_refs"))]
        where = f"criteria_results[{index}]"
        if result.get("verdict") == "met" and not refs:
            add(
                GuardrailCode.EVIDENCE_MISSING,
                f"{where}.evidence_refs",
                f"{result.get('criterion_id')} is 'met' but cites no evidence. Name the changed "
                "file (with a line or range) or the CI check that shows it, or do not mark it met.",
            )
        for ref in refs:
            if not resolves(ref, allow_check=True):
                add(
                    GuardrailCode.UNKNOWN_REFERENCE,
                    f"{where}.evidence_refs",
                    f"'{ref}' is neither a changed file nor a CI check of this review. Changed "
                    f"files: {_listing(files) or '(none)'}. "
                    f"CI checks: {_listing(checks) or '(none)'}.",
                )
    if strict_evidence:
        _strict_evidence(results, context, checks, add)

    findings = (
        ("blocking_issues", "location"),
        ("non_blocking_issues", "location"),
        ("test_gaps", None),
        ("security_concerns", "location"),
    )
    ids: Counter[str] = Counter()
    for field, location_key in findings:
        for index, entry in enumerate(_as_list(content.get(field))):
            if not isinstance(entry, Mapping):
                continue
            ids[str(entry.get("id"))] += 1
            location = entry.get(location_key) if location_key else None
            if (
                isinstance(location, str)
                and location.strip()
                and not resolves(location, allow_check=False)
            ):
                add(
                    GuardrailCode.UNKNOWN_REFERENCE,
                    f"{field}[{index}].location",
                    f"'{location}' is not a file changed in this diff. Changed files: "
                    f"{_listing(files) or '(none)'}. Use one of them (optionally 'path:line') "
                    "or omit the location.",
                )
            criterion = entry.get("criterion_id")
            if field == "test_gaps" and criterion is not None and criterion not in expected:
                add(
                    GuardrailCode.UNKNOWN_REFERENCE,
                    f"test_gaps[{index}].criterion_id",
                    f"'{criterion}' is not an acceptance criterion of this story (valid: "
                    f"{', '.join(expected)}).",
                )
    for ident, count in ids.items():
        if count > 1:
            add(
                GuardrailCode.DUPLICATE_ID,
                "id",
                f"id '{ident}' is used {count} times across the review's issues, test gaps and "
                "security concerns. Every id must be unique.",
            )
    return violations


def check_artefact_citations(
    model_output: Mapping[str, Any], context: ReviewContext
) -> list[GuardrailViolation]:
    """Reject an artefact id in the model's output that is not one of the context's.

    The model is not asked for artefact ids (the orchestration layer stamps them), but one it
    volunteers must not name an artefact outside the review context. The ids it may name are
    the ones in the context's manifest.
    """
    known = {ref.artefact_id for ref in context.manifest.artefacts}
    violations: list[GuardrailViolation] = []
    for key, value in model_output.items():
        if key.startswith("source_") and key.endswith("_id") and str(value) not in known:
            violations.append(
                GuardrailViolation(
                    GuardrailCode.UNKNOWN_REFERENCE,
                    key,
                    f"'{value}' is not an artefact of this review. Do not write artefact ids: "
                    "they are added for you.",
                )
            )
    return violations
