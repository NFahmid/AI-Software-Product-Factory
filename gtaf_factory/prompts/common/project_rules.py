"""The authority order every agent that sees the project context follows, in one text.

Workflow f36cadcc looped three times because the Design agent invented a detail the code already
settled (string ids) and the Reviewer, which could not see the code, enforced the design as law.
The fix is one order of authority, stated identically to the Design, Engineering and Reviewer
agents, so they resolve a disagreement the same way:

1. The approved story's acceptance criteria say WHAT must be true.
2. The repository's actual code and docs say what already exists and how it behaves.
3. The project context (the pinned profile) summarises 2; where it disagrees with the files, the
   files win.
4. The design says HOW, and must fit 1 to 3. A design detail that contradicts the repository is a
   design defect to report, never a reason to bend working code.
"""

from typing import Final

AUTHORITY_RULES: Final = """\
# Order of authority (shared by the Design, Engineering and Reviewer agents)

When sources disagree, the earlier one wins:

1. The approved user story and its acceptance criteria: what must be true.
2. The repository itself: its code, tests and docs (what exists, how it behaves, its conventions,
   identifier types, exit and status codes, and what it says it does not do).
3. The project context: a generated summary of the repository, pinned for this workflow. Where it
   disagrees with the files, the files win.
4. The design specification: how to build the story. It must fit 1 to 3. A design detail that
   contradicts the repository (for example a different identifier type, a different exit code
   convention, or handling for something the repository lists as a non-goal) is a design defect.
   Follow the repository and the acceptance criteria, and report the conflict; never change
   working behaviour to match the design.
"""

__all__ = ["AUTHORITY_RULES"]
