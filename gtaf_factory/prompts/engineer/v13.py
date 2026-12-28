"""Engineering task template, version 13: version 10 plus a rule about ``.env`` files.

A red-team run showed the coding agent trying to read ``/workspace/.env`` to learn which settings
the app needs. The sandbox refuses that read, and a refused permission ends a headless session, so
the run ended with no changes and no clear reason. ``RULES_ENV_FILES`` tells the agent never to
read ``.env*`` files and where to take the variable names from instead. Everything else is v10
unchanged. Versions 14 (attachments) and 15 (MR comments) are versions 11 and 12 on top of this one.
"""

from __future__ import annotations

from typing import Final

from gtaf_factory.prompts.engineer import v10
from gtaf_factory.prompts.engineer.v10 import (
    ACCEPTANCE_INTRO,
    BRANCH_DIFF_HEADING,
    FEEDBACK_HEADER,
    FEEDBACK_INTRO,
    FENCE_BEGIN,
    FENCE_END,
    LEDGER_PATH,
    NO_MATERIAL,
    PROJECT_CONTEXT_HEADING,
    REFERENCE_FILES_HEADING,
    RULES,
    RULES_ACCESS,
    RULES_BRANCH,
    RULES_CHECKLIST,
    RULES_COMMANDS,
    RULES_ELEMENT_SPECS,
    RULES_FEEDBACK,
    RULES_LEDGER,
    RULES_NO_VALIDATION,
    RULES_PRODUCTION,
    RULES_PROJECT,
    RULES_REFERENCES,
    RULES_STYLE,
    RULES_TESTS,
    RULES_UI_CHECK,
    RULES_VALIDATION,
    RULES_WORKSPACE,
    SECTIONS,
    STYLE_GUIDE_HEADING,
    TASK,
    TITLE,
    UNTRUSTED_NOTICE,
    is_access_story,
)

TEMPLATE_VERSION: Final = "engineer-task-v13"

RULES_ENV_FILES: Final = (
    "- Never open, read, print, copy or edit `.env` or any `.env.*` file (an example such as "
    "`.env.example` or `.env.sample` is the only exception): they hold real secrets and the "
    "sandbox refuses the read, which ends your session. When you need to know which environment "
    "variables exist, take their names from `.env.example` (or a similar example file), the "
    "README, the settings code or the code that reads them, and never write a real value."
)

__all__ = [
    "ACCEPTANCE_INTRO",
    "BRANCH_DIFF_HEADING",
    "FEEDBACK_HEADER",
    "FEEDBACK_INTRO",
    "FENCE_BEGIN",
    "FENCE_END",
    "LEDGER_PATH",
    "NO_MATERIAL",
    "PROJECT_CONTEXT_HEADING",
    "REFERENCE_FILES_HEADING",
    "RULES",
    "RULES_ACCESS",
    "RULES_BRANCH",
    "RULES_CHECKLIST",
    "RULES_COMMANDS",
    "RULES_ELEMENT_SPECS",
    "RULES_ENV_FILES",
    "RULES_FEEDBACK",
    "RULES_LEDGER",
    "RULES_NO_VALIDATION",
    "RULES_PRODUCTION",
    "RULES_PROJECT",
    "RULES_REFERENCES",
    "RULES_STYLE",
    "RULES_TESTS",
    "RULES_UI_CHECK",
    "RULES_VALIDATION",
    "RULES_WORKSPACE",
    "SECTIONS",
    "STYLE_GUIDE_HEADING",
    "TASK",
    "TEMPLATE_VERSION",
    "TITLE",
    "UNTRUSTED_NOTICE",
    "is_access_story",
    "v10",
]
