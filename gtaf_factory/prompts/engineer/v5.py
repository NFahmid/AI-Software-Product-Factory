"""Engineering task template, version 5.

v4 gave the agent a generic style guide: the same four example files for every story and a list of
rules. A change could still come out "almost" right: a heading styled by guess, a link that is not
built the way this project builds links, a page without the shell every other page has.

v5 adds three things, each only when it is there:

* **Reference files** (section 8, first): the existing pages and components closest to this story,
  picked for it (``gtaf_factory.agents.common.ui_references``) and shown in full. The agent builds the change by
  copying their structure, not by reading a description of it.
* **The design's element specs**: the design now says, per visible element, which component or
  measured recipe builds it and which classes and tokens it uses (``ui_consistency`` in the design,
  section 4). The agent follows it and checks it against the files.
* **The UI self-check**: ``python .git/ai-factory/ui_check.py`` runs the same rules CI applies
  (classes the project never uses, broken tokens, raw controls where a component exists, a page
  without the shell, new dependencies, duplicate components) on the agent's own change. CI fails a
  change with blocking violations, so the agent runs it before it finishes.

Everything else is v4, unchanged; changing any text here must bump ``TEMPLATE_VERSION``.
"""

from typing import Final

from gtaf_factory.prompts.engineer.v4 import (
    ACCEPTANCE_INTRO,
    BRANCH_DIFF_HEADING,
    FEEDBACK_HEADER,
    FEEDBACK_INTRO,
    FENCE_BEGIN,
    FENCE_END,
    NO_MATERIAL,
    PROJECT_CONTEXT_HEADING,
    RULES,
    RULES_BRANCH,
    RULES_FEEDBACK,
    RULES_NO_VALIDATION,
    RULES_PROJECT,
    RULES_STYLE,
    RULES_VALIDATION,
    SECTIONS,
    STYLE_GUIDE_HEADING,
    TASK,
    TITLE,
    UNTRUSTED_NOTICE,
)

TEMPLATE_VERSION: Final = "engineer-task-v5"

REFERENCE_FILES_HEADING: Final = (
    "### Reference files: the existing code closest to this story (build the change like these)"
)

RULES_REFERENCES: Final = (
    "- Section 8 starts with reference files: the existing pages and components closest to this "
    "story. Before writing UI code, read them (and open them in the repository if they are cut "
    "short), then build the change the same way: the same page shell and wrapper, the same "
    "container and heading classes, the same way of building links and buttons, the same imports. "
    "Where the change has an element the reference files also have, copy that element's markup "
    "and classes and change only the content."
)

RULES_ELEMENT_SPECS: Final = (
    "- The design (section 4) lists, per visible element, what to build it with (an existing "
    "component or a measured recipe) and which classes and tokens it uses. Follow it. Check each "
    "named component and class in the files first; if the design and the files disagree, the "
    "files win: follow the files and say so in your summary."
)

RULES_UI_CHECK: Final = (
    "- Before you finish, run `python .git/ai-factory/ui_check.py` from the repository root. It "
    "applies the same UI consistency rules as CI to your change: a class the project never uses, "
    "a token that renders as nothing, a raw control where the project has a component, a page "
    "without the shell the other pages use, a new dependency or stylesheet, a duplicate "
    "component. Every BLOCKING line names the place and the fix taken from this project; fix them "
    "all and run it again until it exits 0. CI rejects the change otherwise. `--all` also shows "
    "advisory findings; fix those too when the fix is clear. Never edit, move or delete anything "
    "under `.git`."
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
    "SECTIONS",
    "STYLE_GUIDE_HEADING",
    "TASK",
    "TEMPLATE_VERSION",
    "TITLE",
    "UNTRUSTED_NOTICE",
]
