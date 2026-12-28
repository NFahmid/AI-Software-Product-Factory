"""Engineering task template, version 9.

v8 plus a checklist the Engineer fills in before it finishes. The Reviewer asked for changes after
the first iteration in nearly every workflow of the factory's last batch, mostly for things the
Engineer could have found itself by walking the acceptance criteria once: a criterion with no code,
a test that did not exist, a screen that also uses what was changed. v9 does not add a model call;
it asks the Engineer to do that walk and write it down, and the factory checks what was written.

* the instructions list one row per acceptance criterion (``AC1``...) and per requirement of the
  user's request the story covers (``R1``...), see ``gtaf_factory.agents.engineer.context.render``;
* ``RULES_LEDGER`` gains a ``checklist`` array in the same ledger file the v8 rule already asks for
  (``.git/ai-factory/ledger.json``): per row, where the code is (``evidence``), which test proves
  it (``test``), or why there is none (``gap``);
* ``RULES_CHECKLIST`` says how to use the rows, including: other screens that use what you changed
  are part of the work, and a row with neither evidence nor a stated gap is a defect.

The diff-hygiene check reads the checklist (``DH-05``: a row that points at code that is not
there). Everything else is v8 unchanged.
"""

from typing import Final

from gtaf_factory.prompts.engineer import v8
from gtaf_factory.prompts.engineer.v8 import (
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
    RULES_BRANCH,
    RULES_COMMANDS,
    RULES_ELEMENT_SPECS,
    RULES_FEEDBACK,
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
)

TEMPLATE_VERSION: Final = "engineer-task-v9"

RULES_LEDGER: Final = (
    f"- Before you finish, write `{LEDGER_PATH}` (create the folder if needed; it is inside .git, "
    'so it is never committed): JSON {"files": [{"path", "reason"}], "behaviour_changes": '
    '[{"target", "before", "after"}], "tests": [{"file", "name", "intent": "new_behaviour" | '
    '"preserved_behaviour", "criterion"}], "checklist": [{"id", "evidence", "test", "gap"}]}, '
    "with one entry per file you changed and per test you added or changed. The CI checks read "
    "it: a changed file it does not explain, or a test whose intent its result on the old code "
    "contradicts, is reported."
)

RULES_CHECKLIST: Final = (
    "- The checklist: the list 'Checklist to fill in before you finish', at the end of these "
    "rules, lists every acceptance "
    "criterion (AC1, AC2, ...) and every requirement of the user's request that this story covers "
    "(R1, R2, ...). Before you finish, go through it one row at a time and write one entry per "
    'row in the ledger\'s "checklist": the row\'s "id", the "evidence" (the file and line in the '
    'code you changed that does it, as path:line) and the "test" (the test file and test name that '
    'proves it). If a row is not done, do it. If it cannot be done, leave "evidence" empty and say '
    'why in "gap"; a row with neither evidence nor a gap is a defect the reviewer will find. '
    "Where your change alters something other screens or features use, look at each of them (a "
    "different book, search, a highlight, settings) and make sure they still work; that is part of "
    "the task, not extra."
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
    "RULES_BRANCH",
    "RULES_CHECKLIST",
    "RULES_COMMANDS",
    "RULES_ELEMENT_SPECS",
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
    "v8",
]
