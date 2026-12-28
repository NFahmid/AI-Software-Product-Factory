"""Engineering task template, version 7.

v6 told the agent to "run these validation commands when you are done". Real runs show what it did
with that: in the three recent Flutter workflows the agent spent about half its session (and more)
inside commands it ran itself: the whole analyzer 3 to 4 times at 1 to 3 minutes each, and the
whole test suite several times, often the same command a second time only to pipe its output
through ``tail`` or ``grep`` a different way. CI runs the same checks on the pushed commit anyway,
so every extra full run is minutes of waiting that decides nothing.

v7 changes two things, both about not repeating slow commands:

* **Narrow while working, wide once** (``RULES_VALIDATION``): while editing, run only the narrowest
  check that covers the change (the one test file written or changed); run each project-wide
  command (analyzer, type checker, whole suite) at most once, when done. The commands are still
  listed, and CI still runs all of them.
* **Never run a command twice to see its output differently** (``RULES_COMMANDS``, always): send the
  output to a file inside the repository and read or search the file.

Everything else is v6, unchanged; changing any text here must bump ``TEMPLATE_VERSION``.
"""

from typing import Final

from gtaf_factory.prompts.engineer import v6
from gtaf_factory.prompts.engineer.v6 import (
    ACCEPTANCE_INTRO,
    BRANCH_DIFF_HEADING,
    FEEDBACK_HEADER,
    FEEDBACK_INTRO,
    FENCE_BEGIN,
    FENCE_END,
    NO_MATERIAL,
    PROJECT_CONTEXT_HEADING,
    REFERENCE_FILES_HEADING,
    RULES,
    RULES_BRANCH,
    RULES_ELEMENT_SPECS,
    RULES_FEEDBACK,
    RULES_NO_VALIDATION,
    RULES_PROJECT,
    RULES_REFERENCES,
    RULES_STYLE,
    RULES_UI_CHECK,
    RULES_WORKSPACE,
    SECTIONS,
    STYLE_GUIDE_HEADING,
    TASK,
    TITLE,
    UNTRUSTED_NOTICE,
)

TEMPLATE_VERSION: Final = "engineer-task-v7"

RULES_VALIDATION: Final = (
    "- These checks are run again on your change after you finish, so do not run all of them "
    "over and over yourself. While you work, run only the narrowest check that covers your "
    "change (for tests: the single test file you wrote or changed). Run each project-wide "
    "command below (the analyzer, the type checker, the whole test suite) at most once, when "
    "you are done, and fix what it reports. The commands:"
)

RULES_COMMANDS: Final = (
    "- Project-wide commands are slow. Never run one a second time only to see its output "
    "differently (another `tail`, another `grep`): send the output to a file inside the "
    "repository (`command > .ai-factory/out.txt 2>&1`) and read or search that file instead."
)

__all__ = [
    "ACCEPTANCE_INTRO",
    "BRANCH_DIFF_HEADING",
    "FEEDBACK_HEADER",
    "FEEDBACK_INTRO",
    "FENCE_BEGIN",
    "FENCE_END",
    "NO_MATERIAL",
    "PROJECT_CONTEXT_HEADING",
    "REFERENCE_FILES_HEADING",
    "RULES",
    "RULES_BRANCH",
    "RULES_COMMANDS",
    "RULES_ELEMENT_SPECS",
    "RULES_FEEDBACK",
    "RULES_NO_VALIDATION",
    "RULES_PROJECT",
    "RULES_REFERENCES",
    "RULES_STYLE",
    "RULES_UI_CHECK",
    "RULES_VALIDATION",
    "RULES_WORKSPACE",
    "SECTIONS",
    "STYLE_GUIDE_HEADING",
    "TASK",
    "TEMPLATE_VERSION",
    "TITLE",
    "UNTRUSTED_NOTICE",
    "v6",
]
