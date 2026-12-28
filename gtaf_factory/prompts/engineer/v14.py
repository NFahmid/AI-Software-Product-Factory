"""Engineering task template, version 14: version 11 (files attached to the request) on top of
version 13.

The attachments section and its rule are version 11's text unchanged; only the base rules differ
(version 13 adds the rule about ``.env`` files). Used only when the workflow has attachments.
"""

from __future__ import annotations

from typing import Final

from gtaf_factory.prompts.engineer.v11 import (
    ATTACHMENTS_HEADING,
    ATTACHMENTS_INTRO,
    RULES_ATTACHMENTS,
)

TEMPLATE_VERSION: Final = "engineer-task-v14"

__all__ = [
    "ATTACHMENTS_HEADING",
    "ATTACHMENTS_INTRO",
    "RULES_ATTACHMENTS",
    "TEMPLATE_VERSION",
]
