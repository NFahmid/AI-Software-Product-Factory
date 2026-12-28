"""What kind of change a story is, from its words (no model).

Several stages treat a story about *who may see or change something* differently: the Engineer is
given rules for it (``gtaf_factory.prompts.engineer.v10``), the Reviewer a checklist and, when configured, a
stronger model (``gtaf_factory.prompts.reviewer.v9``). They share one definition so they agree.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

#: Words that make a story one about access: who may see, call or change something.
_ACCESS_RE: Final = re.compile(
    r"(?i)\b("
    r"authenticat\w*|authoriz\w*|authoris\w*|permission\w*|forbidden|unauthori[sz]ed|"
    r"log(?:ged)?[ -]?in|logged[ -]?out|sign(?:ed)?[ -]?in|credential\w*|token\w*|"
    r"role[- ]based|roles?|owner\w*|admins?|administrators?|private|401|403|"
    r"not\s+(?:logged|signed)\s+in|without\s+(?:logging|signing)\s+in|access\s+control|"
    r"who\s+(?:can|may)|only\s+(?:the|an?|logged|signed)\b.{0,40}\b(?:can|may|should|allowed)|"
    r"(?:can|could)\s+(?:see|read|view|open|change|edit|delete|download)\s+"
    r"(?:another|other|someone)"
    r")\b"
)


def is_access_story(story: Mapping[str, Any]) -> bool:
    """Whether ``story`` is about who may see or change something (login, roles, ownership)."""
    parts = [str(story.get(key) or "") for key in ("title", "i_want", "so_that")]
    parts += [str(item) for item in story.get("acceptance_criteria") or []]
    return bool(_ACCESS_RE.search("\n".join(parts)))


__all__ = ["is_access_story"]
