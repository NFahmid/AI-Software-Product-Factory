"""Reviewer Agent prompt, version 9.

Version 8 plus two rules from a school-app evaluation of the factory's merge requests, each of
which the reviewer passed:

* **Access changes.** Four stories were about who may see or change something. The change protected
  the actions the story named and left a sibling action (copy) open, locked the owner out of
  objects that another code path created with no owner, and in one case added a second session
  mechanism beside the helper the project already had. The reviewer now walks the routes of the
  changed class (the project context lists them with who may call each), the owner rule and the
  places that create the object, the callers of the changed endpoints, and the project's own helper.
* **Try to break it.** Three concrete attempts that would defeat the change, answered from the
  code. Any that succeeds is a blocking issue.

Built from v8 by exact replacement (the anchor is asserted).
"""

import json
from typing import Final

from gtaf_factory.prompts.reviewer import v8

PROMPT_VERSION: Final = "reviewer-v9"
EXAMPLE_OUTPUT = v8.EXAMPLE_OUTPUT

_BASE: Final = v8._SYSTEM_PROMPT
_ANCHOR: Final = "check the change did not break it, remove it or build a second copy.\n"
_ACCESS_RULES: Final = (
    "check the change did not break it, remove it or build a second copy.\n"
    "- Access changes. When the story or the change is about who may see or change something "
    "(login, roles, owners), the project context lists the routes with who may call each "
    '("endpoints"), the owner rules ("inv:owner:") with the places that create the object without '
    'an owner, and the shared helper ("inv:helper:") with the files that go around it. Before '
    "you decide:\n"
    "  * list every route of the changed class and say who may call each one now. A sibling "
    "action left open by accident (copy, duplicate, export, restore, bulk, upload, download) is a "
    "blocking issue;\n"
    "  * if the change makes only the owner able to do something, check every place that creates "
    "that object sets the owner. A rule that locks the owner out of an object another code path "
    "created with no owner is a blocking issue;\n"
    "  * find who else calls the changed endpoints (the app's client files) and check each still "
    "sends credentials;\n"
    "  * if the project has a helper for this (a shared request function that renews the "
    "session, a permission class), the change must use it. A second copy of it is a blocking "
    "issue, and when the story is about the session or the token, the files listed as going around "
    "the helper must be fixed.\n"
    "- Try to break it. In your summary write three concrete attempts that would defeat the change "
    "(a request with no credentials; a different user; a sibling action; an object created another "
    "way; an expired token) and say from the code what each returns. An attempt that succeeds is a "
    "blocking issue.\n"
)


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    assert text.count(anchor) == 1, f"prompt anchor not found exactly once: {anchor[:50]!r}"
    return text.replace(anchor, replacement)


_SYSTEM_PROMPT: Final = _replace_once(_BASE, _ANCHOR, _ACCESS_RULES)


def render_system_prompt() -> str:
    """Return the versioned Reviewer Agent system prompt."""
    return _SYSTEM_PROMPT.replace("{example}", json.dumps(EXAMPLE_OUTPUT, indent=2))
