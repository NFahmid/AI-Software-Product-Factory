"""Engineering task template, version 10.

v9 plus rules for stories about who may see or change something (login, roles, ownership). The
factory's run on a school app showed the same misses in four merge requests that each *looked* right:

* a rule written for the actions the story named (publish, archive, delete) and not for the class
  that serves them, so a sibling action (``create_draft_copy``) stayed open to everyone;
* an owner rule that needs an owner field, while another code path created objects with none, so
  the owner was locked out of their own copy;
* an endpoint protected without checking who calls it;
* a second helper written where the story asked for what other pages already do.

``RULES_ACCESS`` is added to the task only when the story is about access (``is_access_story``), so
other stories' instructions do not grow. Everything else is v9 unchanged.
"""

from __future__ import annotations

from typing import Final

from gtaf_factory.factory_common.story_kinds import is_access_story
from gtaf_factory.prompts.engineer import v9
from gtaf_factory.prompts.engineer.v9 import (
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
)

TEMPLATE_VERSION: Final = "engineer-task-v10"

RULES_ACCESS: Final = (
    "- Access rules (this story is about who may see or change something):\n"
    "  1. Put the rule on the whole class, module or route group that serves the thing, strictest "
    "first, and open up only what the story allows. Do not protect a list of the actions the "
    "story names: every action, route and HTTP method of that class is covered, including the "
    "extra ones (copy, duplicate, export, import, restore, reorder, bulk, upload, download). "
    "Read the code (or list the router) and write one checklist row per sibling action saying who "
    "may call it now.\n"
    "  2. Say who owns what. If the rule uses an owner field (created_by, owner, user), find every "
    "place that creates that kind of object (views, services, copy or clone actions, scripts, "
    "management commands) and set the owner there. An object nobody owns is unreachable once the "
    "rule is on, including for the person who made it.\n"
    "  3. Check the other side. Find who calls what you protect (other screens, the app's API "
    "client files, background jobs, tests) and make each of them send credentials and keep "
    "working.\n"
    "  4. Test every role: not logged in, logged in but not allowed, the owner, an administrator; "
    "reading and changing. Add one test that the owner's normal flow still works from start to "
    "finish (create, copy, edit, publish, delete).\n"
    "  5. When the story says it should work like other pages or endpoints, find the helper, "
    "permission class or wrapper that already does that and use it; do not write a second one. "
    "Name it in the ledger."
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
    "v9",
]
