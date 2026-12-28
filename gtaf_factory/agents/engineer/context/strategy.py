"""What the Engineer is given: every "include X?" decision, in one place.

The default is deliberately simple and deterministic. A different retrieval or
summarisation strategy (research question RQ5) is a different ``ContextStrategy``
value, or a replacement for the functions that read one, without touching the
assembler's plumbing. The strategy name and flags are recorded in the manifest.
"""

from __future__ import annotations

from dataclasses import dataclass

# Priority order: the first files listed are loaded first, so they survive a tight cap.
DEFAULT_INSTRUCTION_FILES: tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "CONTRIBUTING.md",
    ".github/CONTRIBUTING.md",
    "README.md",
    "README.rst",
    "README.txt",
    "README",
)


@dataclass(frozen=True, slots=True)
class ContextStrategy:
    name: str = "default-v1"
    # Review feedback (iteration 2+): blocking issues and test gaps are always included.
    include_security_concerns: bool = True
    include_non_blocking_issues: bool = False
    # Repository material (fenced as untrusted reference text).
    include_repo_instructions: bool = True
    include_file_tree: bool = True
    instruction_files: tuple[str, ...] = DEFAULT_INSTRUCTION_FILES


DEFAULT_STRATEGY = ContextStrategy()
