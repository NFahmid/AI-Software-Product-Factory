"""Engineering task template, version 15: version 12 (a round that answers MR comments) on top of
version 13 (or 14 with attachments).

The review-comments section and its rule are version 12's text unchanged; only the base rules
differ (version 13 adds the rule about ``.env`` files). Used only when a person asked the factory
to address the review comments on its open Draft MR.
"""

from __future__ import annotations

from typing import Final

from gtaf_factory.prompts.engineer.v12 import (
    MR_COMMENTS_HEADING,
    MR_COMMENTS_INTRO,
    RULES_MR_COMMENTS,
)

TEMPLATE_VERSION: Final = "engineer-task-v15"

__all__ = [
    "MR_COMMENTS_HEADING",
    "MR_COMMENTS_INTRO",
    "RULES_MR_COMMENTS",
    "TEMPLATE_VERSION",
]
