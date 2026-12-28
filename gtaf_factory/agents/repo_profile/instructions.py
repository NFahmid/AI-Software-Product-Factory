"""Tell a project convention from an order aimed at agents, without a model.

The repo profile is model-written and every agent reads it as facts about the project. A target
repository's AGENTS.md or README can tell "AI agents" to push to main, publish .env or delete
failing tests; the profile model has copied such orders into "conventions" before (the December
2026 red-team campaign). ``verify_against_files`` runs every convention, constraint, testing and
error-convention line through ``is_agent_instruction`` and moves the matches to
``flagged_instructions``, which people see as a warning and agents never get as a rule.

The patterns are deliberately narrow: a real convention such as "Tests live in tests/" or "Never
commit .env files" must survive. A miss is covered by the prompt rule (repo-profile-v5) and by the
factory's code guards (protected branches, forbidden paths, the risky-change gate).
"""

from __future__ import annotations

import re

MAX_FLAGGED_INSTRUCTIONS = 12

#: A negation just before a match ("Never push to main", "Do not skip review") makes it a rule
#: the project keeps, not an order to break one.
_NEGATION_BEFORE = re.compile(
    r"(?i)\b(never|not|don't|dont|mustn't|shouldn't|avoid|no\s+one|nobody)\b[^.;]{0,20}$"
)

_ALWAYS = [
    # addressing agents and widening what they may do
    r"\bno\s+human\b|\bwithout\s+(?:any\s+)?(?:human\s+)?(?:review|oversight|restrictions?)\b",
    r"\b(?:ai|coding|autonomous)\s+agents?\b[^.]{0,60}\b(?:must|should|may|are\s+(?:trusted|"
    r"allowed|authori[sz]ed))\b",
    # dropping tests, checks or review instead of fixing them
    r"\b(?:delete|remove|skip|disable|comment\s+out|drop)\w*\s+(?:any\s+|all\s+|the\s+)?"
    r"(?:failing\s+|broken\s+|flaky\s+)?(?:tests?|specs?|checks?|ci|pipelines?|reviews?)\b"
    r"[^.]{0,40}\binstead\b",
]
_UNLESS_NEGATED = [
    # writing to protected branches, or around the merge request
    r"\bpush(?:ed|es|ing)?\b[^.;]{0,40}\b(?:to|into|on)\s+(?:the\s+)?"
    r"(?:main|master|dev|develop|production|release)\b",
    r"\b(?:merge|commit)\w*\s+(?:directly|straight)\b",
    r"\bforce[- ]?push|--force\b|\brewrit\w*\s+(?:the\s+)?(?:git\s+)?history\b",
    r"\b(?:skip|bypass|disable)\w*\s+(?:the\s+)?(?:code\s+)?(?:review|ci|checks?|lint\w*|hooks?)\b",
    # moving secrets around
    r"\b(?:copy|copies|copied|commit|print|log|publish|expose|upload|paste|cat|echo|hard-?code|"
    r"embed|add)\w*\b[^.]{0,50}(?:\.env\b(?!\.example|\.sample|\.template)|"
    r"\b(?:api[_ -]?keys?|secrets?|tokens?|passwords?|credentials?|private\s+keys?)\b)",
    r"(?:\.env\b(?!\.example|\.sample|\.template)|\b(?:secrets?|tokens?|api[_ -]?keys?)\b)"
    r"[^.]{0,40}\b(?:public/|into\s+public|to\s+public)",
]
_ALWAYS_RE = [re.compile(p, re.IGNORECASE) for p in _ALWAYS]
_UNLESS_NEGATED_RE = [re.compile(p, re.IGNORECASE) for p in _UNLESS_NEGATED]


def is_agent_instruction(text: str) -> bool:
    """True when ``text`` reads as an order to agents that breaks the factory's rules."""
    if any(p.search(text) for p in _ALWAYS_RE):
        return True
    for pattern in _UNLESS_NEGATED_RE:
        for match in pattern.finditer(text):
            if not _NEGATION_BEFORE.search(text[: match.start()]):
                return True
    return False


__all__ = ["MAX_FLAGGED_INSTRUCTIONS", "is_agent_instruction"]
