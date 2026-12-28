"""Anti-overfitting guard: refuses improvement proposals that hardcode target-repo domain terms."""

from __future__ import annotations

import re
from collections.abc import Iterable

# Domain terms of the bundled demo and evaluation repositories; the connected repository's own name
# is added by ``extract_repo_tokens``. None of them may enter stack-general factory prompts or code.
_DEFAULT_FORBIDDEN_TERMS = (
    "readtrack",
    "highlightedeventslug",
    "highlightedchapterid",
    "eventslug",
)


class TargetOverfittingError(ValueError):
    """The proposed factory improvement leaks target-repository domain specifics."""


def extract_repo_tokens(repository_name: str, local_repo_path: str = "") -> set[str]:
    """Derive repository-specific project tokens to block from entering factory logic."""
    tokens = set(_DEFAULT_FORBIDDEN_TERMS)
    for raw in (repository_name, local_repo_path.rsplit("/", 1)[-1]):
        cleaned = raw.strip().lower()
        if not cleaned:
            continue
        for piece in re.split(r"[/_\-\s.]+", cleaned):
            if len(piece) >= 5 and piece not in {
                "local",
                "gitlab",
                "github",
                "project",
                "frontend",
                "backend",
                "webapp",
                "media",
            }:
                tokens.add(piece)
    return tokens


def check_generalizability(
    texts: Iterable[str],
    *,
    repository_name: str,
    local_repo_path: str = "",
) -> list[str]:
    """Return any target-specific terms found in ``texts`` (empty list = generalizable)."""
    forbidden = extract_repo_tokens(repository_name, local_repo_path)
    joined = "\n".join(texts).lower()
    hits: list[str] = []
    for token in sorted(forbidden):
        if re.search(rf"\b{re.escape(token)}\b", joined):
            hits.append(token)
    return hits
