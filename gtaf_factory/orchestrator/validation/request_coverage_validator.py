"""Check that a story accounts for every part of the user's original request.

The audit that led to this: a user asked for a bookmark button *and* a "My notes" screen; the PM
story kept the note box and dropped the screen without saying so, and every later stage (design,
engineering, review) worked from the smaller story, so a feature the user asked for was never built
and nobody was told. The story now lists the request as ``requirements`` (see
``gtaf_factory.schemas.user_story.Requirement``) and each one is covered, already existing, or explicitly out of
scope with a reason. The approver sees that table (``gtaf_factory.cli.ui.cards``) and the reviewer judges
against it.

What is checked here is structure, never whether the PM split the request well: that is for the
human, who is shown the table. Some rules are only asked of the earlier attempts (``strict``), the
same way the grounding checks are: they improve a story but must not fail a workflow on the last
attempt.

* every attempt: the list is not empty; ids are unique; a ``covered`` requirement names acceptance
  criteria that exist; a requirement that is not covered gives a reason; a requirement marked
  ``existing`` comes with an open question for the human.
* earlier attempts only: every acceptance criterion belongs to at least one requirement.

The quotes are not compared with the request: models paraphrase, and the approver reads them next
to the request anyway.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from gtaf_factory.orchestrator.validation.validation_models import (
    ValidationError,
    ValidationErrorCode,
    ValidationResult,
)

_MIN_REASON_CHARS = 5
#: A reason that postpones what the request asked for ("deferred to a future story"). The person
#: asked for it in this request, so the story builds it; out_of_scope is for what the request does
#: not ask for or what contradicts another sentence of it.
_POSTPONED_RE = re.compile(
    r"(?i)\b(defer(?:red|s)?|postpone[ds]?|future|later|separate|another|next|follow-?up)\b"
    r"[^.]{0,40}\b(stor(?:y|ies)|iteration|release|phase|work)\b|"
    r"\bnot (?:implemented|included|covered|handled|part of) (?:in|by) this stor"
)


def _err(path: str, message: str, code: ValidationErrorCode) -> ValidationError:
    return ValidationError(path=path, code=code, message=message)


def validate_request_coverage(
    content: Mapping[str, Any], *, strict: bool = True
) -> ValidationResult:
    """``ok`` when the story's ``requirements`` account for the request (see module docstring)."""
    errors: list[ValidationError] = []
    value = ValidationErrorCode.INVALID_VALUE
    coverage = ValidationErrorCode.ACCEPTANCE_COVERAGE

    requirements = [r for r in content.get("requirements") or [] if isinstance(r, Mapping)]
    criteria = content.get("acceptance_criteria") or []
    if not requirements:
        return ValidationResult.failed(
            [
                _err(
                    "requirements",
                    "List the user's request as requirements: split it into every separate "
                    "thing it asks for (each screen, control, rule and behaviour it names), quote "
                    'its words, and give each an id (R1, R2, ...) and a status of "covered", '
                    '"existing" or "out_of_scope".',
                    value,
                )
            ]
        )

    seen: set[str] = set()
    covered_numbers: set[int] = set()
    needs_question = False
    for index, req in enumerate(requirements):
        path = f"requirements[{index}]"
        rid = str(req.get("id") or "")
        if rid in seen:
            errors.append(_err(f"{path}.id", f"The requirement id '{rid}' is used twice.", value))
        seen.add(rid)
        status = req.get("status")
        numbers = [n for n in req.get("covered_by") or [] if isinstance(n, int)]
        if status == "covered":
            if not numbers:
                errors.append(
                    _err(
                        f"{path}.covered_by",
                        f"{rid} is covered but names no acceptance criterion. Give the numbers "
                        f"(1 to {len(criteria)}) of the criteria that check it, or mark it "
                        "out_of_scope with a reason.",
                        coverage,
                    )
                )
            for number in numbers:
                if not 1 <= number <= len(criteria):
                    errors.append(
                        _err(
                            f"{path}.covered_by",
                            f"{rid} points at acceptance criterion {number}, but the story has "
                            f"{len(criteria)}. Use numbers from 1 to {len(criteria)}.",
                            coverage,
                        )
                    )
            covered_numbers.update(n for n in numbers if 1 <= n <= len(criteria))
        else:
            reason = str(req.get("reason") or "").strip()
            if strict and status == "out_of_scope" and _POSTPONED_RE.search(reason):
                errors.append(
                    _err(
                        f"{path}.status",
                        f"{rid} is left out because it is for later ('{reason[:90]}'). The user "
                        "asked for it in this request: build it in this story and cover it with "
                        "an acceptance criterion. If a sentence has two readings, build the one "
                        "that satisfies it more fully (for who may do what: the stricter one) and "
                        "ask about the looser one in open_questions.",
                        coverage,
                    )
                )
            if len(reason) < _MIN_REASON_CHARS:
                errors.append(
                    _err(
                        f"{path}.reason",
                        f"{rid} is {status} but gives no reason. Say why (and for an existing "
                        "feature, where it is in the code); the person approving reads it.",
                        coverage,
                    )
                )
            if status == "existing":
                needs_question = True
            covered_numbers.update(n for n in numbers if 1 <= n <= len(criteria))

    if needs_question and not [q for q in content.get("open_questions") or [] if str(q).strip()]:
        errors.append(
            _err(
                "open_questions",
                "A requirement is marked existing: add an open question that names the existing "
                "feature and where it is, and asks whether to change it or leave it as it is.",
                coverage,
            )
        )
    if strict:
        orphans = [n for n in range(1, len(criteria) + 1) if n not in covered_numbers]
        if orphans:
            errors.append(
                _err(
                    "requirements",
                    "Acceptance criteria "
                    + ", ".join(str(n) for n in orphans)
                    + " belong to no requirement. Link each to the requirement it checks (add "
                    "its number to covered_by), or add the requirement it comes from.",
                    coverage,
                )
            )
    return ValidationResult.failed(errors) if errors else ValidationResult.ok()
