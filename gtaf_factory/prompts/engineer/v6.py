"""Engineering task template, version 6.

v5 sent the agent into a real run that ended with no change at all. It spent nine steps reading
the self-check's own source files and its vocabulary file, then tried to test a Node behaviour in a
scratch folder under ``/tmp``. OpenCode refuses anything outside the working directory, and in a
headless run a refused request ends the whole session: exit 0, nothing written.

v6 changes two things, both about where the agent's effort goes:

* **Stay inside the repository** (``RULES_WORKSPACE``, always): nothing is created or read outside
  it, a snippet is tried inline, and a refused request is not worked around.
* **Run the self-check, do not study it** (``RULES_UI_CHECK``): the checker's source is not part of
  the task. v5 already said to run it until it exits 0; v6 says not to read how it works.

The sandbox now also tells OpenCode to answer an outside-the-repository request with a refusal the
agent can read, instead of ending the session (``gtaf_factory.integrations.opencode.env``). Everything else is
v5, unchanged; changing any text here must bump ``TEMPLATE_VERSION``.
"""

from typing import Final

from gtaf_factory.prompts.engineer import v5
from gtaf_factory.prompts.engineer.v5 import (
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
    RULES_VALIDATION,
    SECTIONS,
    STYLE_GUIDE_HEADING,
    TASK,
    TITLE,
    UNTRUSTED_NOTICE,
)

TEMPLATE_VERSION: Final = "engineer-task-v6"

RULES_WORKSPACE: Final = (
    "- Work only inside the repository (`/workspace`). Reading, writing or running anything "
    "outside it (a scratch file in `/tmp`, your home folder, any other path) is refused, and you "
    "cannot "
    "work around the refusal. To try a snippet, run it inline (`node -e '...'`, "
    "`python -c '...'`) or use a file inside the repository that you delete afterwards. Start "
    "writing the change early: read the files you will change and the reference files, then edit; "
    "do not spend the session exploring."
)


def _replace_once(text: str, old: str, new: str) -> str:
    if old not in text:
        raise ValueError(f"v6 anchor missing from v5: {old[:60]!r}")
    return text.replace(old, new, 1)


RULES_UI_CHECK: Final = _replace_once(
    v5.RULES_UI_CHECK,
    "Never edit, move or delete anything under `.git`.",
    "Only run it: do not read its source or its data files, they are not part of the task. "
    "Never edit, move or delete anything under `.git`.",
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
]
