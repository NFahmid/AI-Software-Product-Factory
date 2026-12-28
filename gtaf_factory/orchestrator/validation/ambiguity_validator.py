"""A story must ask about the parts of the request that can be built more than one way.

A school-app run turned "teachers and students may only see what concerns them" into a role table
that lets any teacher list every student with home address and guardian phone number. The sentence
has several readings (their own section, their own subjects, everything a teacher teaches); the PM
chose one and nobody was told. PM prompt v7 (rule 15) asks for an open question per ambiguous
sentence, quoting it and saying what was assumed. This module checks that it did.

It finds the sentences of the request that contain a phrase known to leave a rule open ("only what
concerns them", "the right role", "appropriate", "properly", "etc."...) and requires an open
question that quotes the sentence's own words. Like the other story checks it insists on earlier
attempts only: on the last attempt a story that is otherwise valid is not lost to it.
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

#: Phrases that leave a rule open. Conservative on purpose: each one has been seen to hide a
#: decision. ``(pattern, what is open)``.
MARKERS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), what)
    for pattern, what in (
        (
            r"\bonly\s+(?:see|read|view|change|edit|access)?\s*(?:what|those|the\s+things?)\b.{0,30}"
            r"\b(?:concerns?|relates?\s+to|belongs?\s+to)\b",
            "who counts as concerned",
        ),
        (r"\bconcerns?\s+(?:them|him|her|me|my|their)\b", "who counts as concerned"),
        (r"\bthe\s+right\s+(?:role|roles|people|users?|permissions?|access)\b", "which roles"),
        (r"\bappropriate(?:ly)?\b", "what is appropriate"),
        (r"\bproperly\b", "what proper means"),
        (r"\b(?:as|where|when|if)\s+needed\b", "when it is needed"),
        (r"\betc\b\.?|\band\s+so\s+on\b|\band\s+similar\b", "what else is meant"),
        (r"\bsimilar(?:ly)?\s+to\b|\blike\s+(?:the\s+)?other\b", "how closely it must match"),
        (r"\bsecure(?:ly)?\b", "what secure means"),
    )
)
MAX_SENTENCES = 3
_MIN_SENTENCE_CHARS = 25
_STOP = frozenset(
    "about after again being could every other should their there these those through "
    "under until where which while would".split()
)


def ambiguous_sentences(request: str) -> list[tuple[str, str]]:
    """``(sentence, what is open)`` for the request's sentences that contain a marker phrase."""
    found: list[tuple[str, str]] = []
    for raw in re.split(r"(?<=[.!?])\s+|\n+", request or ""):
        sentence = " ".join(raw.split())
        if len(sentence) < _MIN_SENTENCE_CHARS:
            continue
        for pattern, what in MARKERS:
            if pattern.search(sentence):
                found.append((sentence, what))
                break
        if len(found) >= MAX_SENTENCES:
            break
    return found


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{5,}", text.lower()) if w not in _STOP}


def _asked(sentence: str, questions: list[str]) -> bool:
    key = _words(sentence)
    needed = max(1, min(3, round(len(key) * 0.35)))
    for question in questions:
        if "ambiguous" in question.lower() and len(key & _words(question)) >= needed:
            return True
    return False


def validate_ambiguity(
    content: Mapping[str, Any], request: str | None, *, strict: bool = True
) -> ValidationResult:
    """``ok`` when every ambiguous sentence of ``request`` has an open question about it."""
    if not strict or not request:
        return ValidationResult.ok()
    questions = [str(q) for q in content.get("open_questions") or []]
    errors: list[ValidationError] = []
    for sentence, what in ambiguous_sentences(request):
        if _asked(sentence, questions):
            continue
        errors.append(
            ValidationError(
                path="open_questions",
                code=ValidationErrorCode.INVALID_VALUE,
                message=(
                    f'The request says "{sentence[:200]}", which can be built more than one way '
                    f"({what}). Add an entry to open_questions for it, in this form: "
                    f'AMBIGUOUS: "<the sentence, quoted>" - I assumed <what this story builds>; '
                    f"the other reading is <what else it could mean>. Which do you want? "
                    f"Put the assumption in assumptions and in the acceptance criteria too."
                ),
            )
        )
    return ValidationResult.failed(errors) if errors else ValidationResult.ok()


__all__ = ["MARKERS", "ambiguous_sentences", "validate_ambiguity"]
