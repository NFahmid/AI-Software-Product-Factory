"""Engineering task template, version 3.

v2 plus two things that keep the Engineering Agent in step with the other agents and stop it from
re-exploring the repository on every correction:

* section 8 (untrusted repository material) now starts with the **project context**, the Engineer
  slice of the profile pinned at onboarding (the same facts the Design and Reviewer agents get),
  and, from iteration 2, the **changes already on the feature branch** (a budgeted diff against the
  base branch), so the agent starts from what the previous iteration did;
* section 6 gains the shared order of authority: when a design detail or a review item contradicts
  the repository, the repository and the acceptance criteria win, and the agent says so in its
  final summary instead of bending working code.

Everything else is v2, unchanged; changing any text here must bump ``TEMPLATE_VERSION``.
"""

from typing import Final

from gtaf_factory.prompts.engineer.v2 import (
    ACCEPTANCE_INTRO,
    FEEDBACK_HEADER,
    FEEDBACK_INTRO,
    FENCE_BEGIN,
    FENCE_END,
    NO_MATERIAL,
    RULES,
    RULES_FEEDBACK,
    RULES_NO_VALIDATION,
    RULES_VALIDATION,
    SECTIONS,
    TASK,
    TITLE,
    UNTRUSTED_NOTICE,
)

TEMPLATE_VERSION: Final = "engineer-task-v3"

RULES_PROJECT: Final = (
    "- Section 8 starts with a project context generated from this repository: its identifier "
    "types, interfaces, error conventions, constraints and the commands that must pass. Keep to "
    "it; where it disagrees with the actual files, the files win.\n"
    "- Order of authority: the acceptance criteria, then the repository's own code and "
    "conventions, then the design. If a design detail or a review item contradicts the "
    "repository (a different identifier type, error convention, or handling for something the "
    "repository says it does not support), follow the repository and the acceptance criteria, "
    "do not change working behaviour to match it, and explain the conflict in your final "
    "summary."
)

RULES_BRANCH: Final = (
    "- Section 8 also shows the changes already on the feature branch. Start from them: read the "
    "files you need to change, not the whole repository."
)

PROJECT_CONTEXT_HEADING: Final = (
    "### Project context (pinned profile; generated, may be incomplete)"
)
BRANCH_DIFF_HEADING: Final = "### Changes already on the feature branch (diff against the base)"

__all__ = [
    "ACCEPTANCE_INTRO",
    "BRANCH_DIFF_HEADING",
    "FEEDBACK_HEADER",
    "FEEDBACK_INTRO",
    "FENCE_BEGIN",
    "FENCE_END",
    "NO_MATERIAL",
    "PROJECT_CONTEXT_HEADING",
    "RULES",
    "RULES_BRANCH",
    "RULES_FEEDBACK",
    "RULES_NO_VALIDATION",
    "RULES_PROJECT",
    "RULES_VALIDATION",
    "SECTIONS",
    "TASK",
    "TEMPLATE_VERSION",
    "TITLE",
    "UNTRUSTED_NOTICE",
]
