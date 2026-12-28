"""Engineering task template, version 8.

v7 plus the rules an audit of six factory merge requests on a Flutter app showed were missing.
Every check passed on those MRs while:

* tests used invented values (``-10``, ``5``) that encoded a wrong reading of the data;
* a test named "renders ... unchanged" asserted changed output;
* production code gained a catch-and-print so its tests could run without a database;
* a note was saved only when its screen closed, and a DB write was fired un-awaited on each
  navigation step.

v8 adds ``RULES_TESTS`` (real values, intents, no assertions changed silently),
``RULES_PRODUCTION`` (no error swallowing or test-only code; persistence and async) and
``RULES_LEDGER`` (a change ledger the CI checks read). Everything else is v7 unchanged.
"""

from typing import Final

from gtaf_factory.prompts.engineer import v7
from gtaf_factory.prompts.engineer.v7 import (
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
    RULES_COMMANDS,
    RULES_ELEMENT_SPECS,
    RULES_FEEDBACK,
    RULES_NO_VALIDATION,
    RULES_PROJECT,
    RULES_REFERENCES,
    RULES_STYLE,
    RULES_UI_CHECK,
    RULES_VALIDATION,
    RULES_WORKSPACE,
    SECTIONS,
    STYLE_GUIDE_HEADING,
    TASK,
    TITLE,
    UNTRUSTED_NOTICE,
)

TEMPLATE_VERSION: Final = "engineer-task-v8"

#: Where the change ledger is written: inside ``.git``, so outside the work tree (never committed),
#: like the UI self-check (``gtaf_factory.orchestrator.ui_check.service.SELF_CHECK_DIR``).
LEDGER_PATH: Final = ".git/ai-factory/ledger.json"

RULES_TESTS: Final = (
    "- Tests use real values: where the project context lists stored data or test scenarios list "
    "fixture_values, use those values and the boundaries (minimum, maximum, missing), never values "
    "you make up. A test that would also pass on the code before your change proves nothing: a "
    "test for new or changed behaviour must fail on the old code. A test that a behaviour stays "
    "the same must pass on the old code, and must not be named 'unchanged' if it asserts something "
    "new. Never change or delete an existing test's assertions unless the story declares that "
    "behaviour change."
)

RULES_PRODUCTION: Final = (
    "- Never catch an error in production code only to log or print it, and never add code that "
    "exists only so a test can run (test-only parameters, platform checks, swallowed failures): "
    "give the test a fake instead. Keep every existing use of what you change working (the "
    "project context lists them under Impact). Await every asynchronous storage or network call "
    "or handle its errors explicitly; save what the user enters when it is entered or when the app "
    "goes to the background, not only when a screen closes. Follow the checklist in the project "
    "context."
)

RULES_LEDGER: Final = (
    f"- Before you finish, write `{LEDGER_PATH}` (create the folder if needed; it is inside .git, "
    'so it is never committed): JSON {"files": [{"path", "reason"}], "behaviour_changes": '
    '[{"target", "before", "after"}], "tests": [{"file", "name", "intent": "new_behaviour" | '
    '"preserved_behaviour", "criterion"}]}, with one entry per file you changed and per test you '
    "added or changed. The CI checks read it: a changed file it does not explain, or a test whose "
    "intent its result on the old code contradicts, is reported."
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
    "v7",
]
