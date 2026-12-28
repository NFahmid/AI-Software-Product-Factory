"""Engineering task template, version 2.

v1 plus what the correction loop needs in section 5: the feedback now says which review it comes
from (its id, iteration and decision) and how each kind of item reads, because from this version
the items are built from the structured ``review/2`` findings (unmet criteria, blocking issues,
blocking test gaps and security concerns, each with where it is and how to fix it). Everything
else is v1, unchanged; changing any text here must bump ``TEMPLATE_VERSION``.
"""

from typing import Final

from gtaf_factory.prompts.engineer.v1 import (
    ACCEPTANCE_INTRO,
    FENCE_BEGIN,
    FENCE_END,
    NO_MATERIAL,
    RULES,
    RULES_NO_VALIDATION,
    RULES_VALIDATION,
    SECTIONS,
    TASK,
    TITLE,
    UNTRUSTED_NOTICE,
)

TEMPLATE_VERSION: Final = "engineer-task-v2"

# ``iteration`` is ", iteration N" or empty (a review/1 does not say which iteration it judged).
FEEDBACK_HEADER: Final = "Review {review_id}{iteration}: decision {decision}."

FEEDBACK_INTRO: Final = (
    "The latest review requested changes. Address every item below; each is tagged with its "
    "kind: [criterion] an acceptance criterion that is not met, [blocking] a defect to fix, "
    "[test_gap] a test to add, [security] a security problem to fix, [ci_check] a CI check "
    "that failed."
)

RULES_FEEDBACK: Final = (
    "- Address every item in section 5 without undoing work the review did not criticise. "
    "Commit on top of the existing branch: it already holds the earlier iteration's work."
)

__all__ = [
    "ACCEPTANCE_INTRO",
    "FEEDBACK_HEADER",
    "FEEDBACK_INTRO",
    "FENCE_BEGIN",
    "FENCE_END",
    "NO_MATERIAL",
    "RULES",
    "RULES_FEEDBACK",
    "RULES_NO_VALIDATION",
    "RULES_VALIDATION",
    "SECTIONS",
    "TASK",
    "TEMPLATE_VERSION",
    "TITLE",
    "UNTRUSTED_NOTICE",
]
