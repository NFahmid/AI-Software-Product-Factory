"""Claims that something is missing, held against what the model was actually shown.

A file excerpt that skips lines cannot show that a thing is absent: one investigation said a page
did not call a hook, having been shown its import and not the call a few lines further on, and the
design was told to start from that. So a finding worded as something not being there (or not being
done) is passed on as fact only when every file it is about was shown whole. Otherwise it is taken
out of the findings and listed as unconfirmed, with the unseen lines that name what it speaks of.

The wording is recognised by a list of English negations (the report is asked for in English). It
errs towards holding back: an unconfirmed finding is still shown, just not as fact.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from gtaf_factory.agents.repo_profile.code_map import _read
from gtaf_factory.orchestrator.investigation.select import Coverage, line_ranges, path_of
from gtaf_factory.schemas.investigation import Investigation

HELD = "not confirmed (see what is not settled by the code)"
MAX_CLAIM_CHARS = 500
MAX_NAMES = 3
MAX_LINES_NAMED = 6

_ABSENCE = re.compile(
    r"\b(?:not|no|never|none|nothing|nowhere|nobody|neither|nor|without|cannot|"
    r"lack(?:s|ed|ing)?|missing|absent|absence|omit(?:s|ted|ting)?|ignor(?:es?|ed|ing)|"
    r"discard(?:s|ed|ing)?|los(?:es?|ing)|lost|fail(?:s|ed|ing)? to|"
    r"unused|unhandled|unprotected|unchecked|unvalidated|unset)\b|n['’]t\b",
    re.I,
)
#: Words of a claim that are names in code: in backticks, camelCase, PascalCase, snake_case, call().
_NAME = re.compile(
    r"`(?P<quoted>[A-Za-z_$][\w$]{2,60})(?:\(\))?`"
    r"|(?<![\w$])(?P<name>[a-z]+[A-Z][\w$]*|[A-Z][a-z0-9]+[A-Z][\w$]*|[A-Za-z]\w*_\w+"
    r"|[A-Za-z_]\w{2,}(?=\())"
)


def claims_absence(text: str) -> bool:
    return bool(_ABSENCE.search(text))


def _mentions(path: str, text: str) -> bool:
    return bool(re.search(rf"(?<![\w./-]){re.escape(path)}(?![\w/-])", text))


class _Check:
    def __init__(self, coverage: Mapping[str, Coverage], root: Path) -> None:
        self.coverage = coverage
        self.root = root
        self.partial = [path for path, seen in coverage.items() if not seen.complete]
        self.held: list[str] = []

    def _found_unseen(self, path: str, names: Sequence[str]) -> list[str]:
        """Where ``names`` stand in the lines of ``path`` the model was not shown."""
        seen = self.coverage.get(path)
        text = _read(self.root, path)
        if text is None:
            return []
        lines = text.splitlines()
        unread = seen.unread if seen is not None else range(1, len(lines) + 1)
        found: list[str] = []
        for name in names:
            pattern = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
            at = [n for n in unread if n <= len(lines) and pattern.search(lines[n - 1])]
            if at:
                found.append(
                    f"`{name}` is in {path} at line(s) {line_ranges(at[:MAX_LINES_NAMED])}, "
                    "not shown to the investigator"
                )
        return found

    def _why(self, claim: str, where: str) -> str | None:
        """Why ``claim`` cannot be taken as fact; ``None`` when everything it is about was seen."""
        about = [p for p in self.coverage if _mentions(p, f"{where} {claim}")]
        cited = path_of(where)
        if cited and not any(_mentions(p, where) for p in self.coverage):
            about.append(cited)  # a file the investigator was not given at all
        if not about:
            if not self.partial:
                return None
            return f"{len(self.partial)} file(s) were read only in part"
        unseen = [p for p in about if p not in self.coverage or not self.coverage[p].complete]
        if not unseen:
            return None
        rest = claim
        for path in self.coverage:
            rest = rest.replace(path, " ")
        names = list(dict.fromkeys(m["quoted"] or m["name"] for m in _NAME.finditer(rest)))
        reasons: list[str] = []
        for path in unseen:
            seen = self.coverage.get(path)
            reasons.append(
                f"{path} was read only in part (not shown: {line_ranges(seen.unread)})"
                if seen is not None
                else f"{path} was not read"
            )
            reasons += self._found_unseen(path, names)[:MAX_NAMES]
        return "; ".join(reasons)

    def holds(self, claim: str, where: str = "") -> bool:
        """True (and recorded) when ``claim`` says something is missing from code not all seen."""
        if not claim or not claims_absence(claim):
            return False
        why = self._why(claim, where)
        if why is None:
            return False
        place = f" ({where})" if where else ""
        self.held.append(f"{claim[:MAX_CLAIM_CHARS]}{place} -- {why}")
        return True


def _joined(*parts: str) -> str:
    return ": ".join(p for p in parts if p)


def hold_back_absences(
    report: Investigation, coverage: Mapping[str, Coverage], root: Path
) -> tuple[Investigation, list[str]]:
    """``report`` without the unproven claims of absence, and those claims with the reason.

    ``coverage`` is what the model was shown (one entry per file it was given). Routes and existing
    helpers stay listed, without their unproven description.
    """
    check = _Check(coverage, root)
    summary = " ".join(s for s in re.split(r"(?<=[.!?])\s+", report.summary) if not check.holds(s))
    checked = report.model_copy(
        update={
            "summary": summary,
            "current_behaviour": [
                b for b in report.current_behaviour if not check.holds(b.what, b.where)
            ],
            "entry_points": [
                e.model_copy(update={"today": HELD})
                if check.holds(_joined(e.name, e.today), e.where)
                else e
                for e in report.entry_points
            ],
            "existing_mechanisms": [
                m.model_copy(update={"use_for": HELD})
                if check.holds(_joined(m.name, m.use_for), m.where)
                else m
                for m in report.existing_mechanisms
            ],
            "siblings_and_callers": [
                s
                for s in report.siblings_and_callers
                if not check.holds(_joined(s.what, s.risk), s.where)
            ],
        }
    )
    return checked, check.held


__all__ = ["HELD", "claims_absence", "hold_back_absences"]
