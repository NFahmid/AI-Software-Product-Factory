"""Turns the Repo Profile Agent's raw text into a validated analysis and checks it against files.

Two separate jobs:

* ``parse_analysis``: is it JSON of the expected shape? (Failures are fed back to the model.)
* ``verify_against_files``: the deterministic guard. A model can name a path that does not exist;
  such a path is dropped, and a feature, domain entity or interface left with no real evidence is
  marked ``unverified``. The result is also capped in size so the profile stays a short document.
  **The files win.**
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import ValidationError

from gtaf_factory.agents.engineer.context.repo_loader import is_denied_name
from gtaf_factory.agents.repo_profile.instructions import (
    MAX_FLAGGED_INSTRUCTIONS,
    is_agent_instruction,
)
from gtaf_factory.factory_common.json_repair import parse_model_json
from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.factory_common.ui_check.classes import split_variants
from gtaf_factory.factory_common.ui_check.tokens import lookup, theme_ref, token_index
from gtaf_factory.schemas.repo_profile import (
    MAX_CONSTRAINTS,
    MAX_CONVENTIONS,
    MAX_DESIGN_TOKENS,
    MAX_DOMAIN_ENTITIES,
    MAX_ERROR_CONVENTIONS,
    MAX_FEATURES,
    MAX_INTERFACES,
    MAX_KEY_MODULES,
    MAX_NON_GOALS,
    MAX_STYLE_NOTES,
    MAX_STYLE_RULES,
    MAX_TESTING_NOTES,
    MAX_UI_COMPONENTS,
    CodeStyle,
    DesignSystem,
    DesignToken,
    DomainEntity,
    Feature,
    Interface,
    KeyModule,
    ProfileAnalysis,
    StyleFacts,
    UiComponent,
)

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


class RepoProfileParseError(Exception):
    """The completion is not a valid analysis; the message is fed back to the model."""


def parse_analysis(raw_content: str) -> ProfileAnalysis:
    try:
        parsed, _repaired = parse_model_json(raw_content)
    except json.JSONDecodeError as exc:
        raise RepoProfileParseError(f"Response was not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RepoProfileParseError("Response must be a JSON object.")
    try:
        return ProfileAnalysis.model_validate(parsed)
    except ValidationError as exc:
        lines = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()]
        raise RepoProfileParseError("\n".join(lines)) from exc


def _exists_in(root: Path, relative: str) -> bool:
    """The path is a real, non-denied file or directory inside ``root`` (symlinks that leave it
    do not count)."""
    cleaned = relative.strip().replace("\\", "/").strip("/")
    if not cleaned or ".." in cleaned.split("/"):
        return False
    path = root / cleaned
    if any(is_denied_name(part) for part in cleaned.split("/")):
        return False
    try:
        real = path.resolve()
        real.relative_to(root)
        return real.exists()
    except (OSError, ValueError):
        return False


_MAX_EVIDENCE_BYTES = 300_000
_HEDGE = re.compile(r"(?i)\b(not defined|undefined|likely|probably|presumably|unknown|assumed)\b")


def _evidence_text(root: Path, paths: list[str]) -> str:
    """Lower-cased text of the evidence files that exist (bounded), for checking a token in them."""
    chunks: list[str] = []
    for relative in paths:
        cleaned = relative.strip().replace("\\", "/").strip("/")
        try:
            real = (root / cleaned).resolve()
            real.relative_to(root)
            if real.is_file() and real.stat().st_size <= _MAX_EVIDENCE_BYTES:
                chunks.append(real.read_text(encoding="utf-8", errors="replace").lower())
        except (OSError, ValueError):
            continue
    return "\n".join(chunks)


def _notes(items: list[str], limit: int) -> list[str]:
    return [scrub(i) for i in items if i and i.strip()][:limit]


def _measured_token_check(token: DesignToken, style: StyleFacts) -> bool | None:
    """Whether the measured facts confirm ``token`` exactly; None when they cannot tell.

    Confirmed: its name or value is a token the configuration defines (and that token is not
    broken), or a utility class the code uses whose theme entry is not broken. A value that only
    *appears somewhere* in a file no longer counts: ``hsl(var(--primary))`` appears in the config
    of a project that never declares ``--primary``.
    """
    defined = {t.name.lower(): t for t in style.defined_tokens}
    vocabulary = {u.name.lower() for u in style.class_vocabulary}
    index = token_index(t.model_dump() for t in style.defined_tokens)
    for candidate in (token.name, token.value):
        text = candidate.strip().lower()
        if not text:
            continue
        hit = defined.get(text)
        if hit is not None:
            return not hit.broken
        _, utility = split_variants(text)
        if utility in vocabulary:
            _, theme_token = lookup(utility, index)
            return not (theme_token is not None and theme_token.get("broken"))
    names = (token.name.strip().lower(), token.value.strip().lower())
    if any(theme_ref(split_variants(n)[1]) for n in names) or any(
        n.startswith(("--", "$")) for n in names
    ):
        return False  # a class or variable that is neither defined nor used
    return None


def _verify_design_system(
    design: DesignSystem, root: Path, style: StyleFacts | None
) -> DesignSystem:
    """Keep a token only when the files show it, and a component only when its file exists.

    With measured facts (``StyleFacts`` v4: defined tokens and the class vocabulary) a token is
    verified by an exact match, and a match on a broken token (one whose value uses an undeclared
    CSS variable) leaves it unverified. Without them, or for a token the facts cannot judge (a font
    named in a stylesheet rule), an evidence file must contain its name or value. A component is
    kept when its path is a real file; its name and props are taken from the measured component at
    that path when there is one. Anything else is the model's guess: tokens are flagged
    ``unverified`` (and the guide shown to agents leaves them out), components with no file are
    dropped.
    """
    measured: set[str] = set()
    measured_components = {}
    exact = style is not None and bool(style.defined_tokens or style.class_vocabulary)
    if style is not None:
        measured = {u.name.lower() for family in style.class_usage for u in family.top}
        measured |= {c.name.lower() for c in style.components}
        measured_components = {c.path: c for c in style.components}
    tokens: list[DesignToken] = []
    for token in design.tokens[:MAX_DESIGN_TOKENS]:
        real = [p for p in token.evidence_paths if _exists_in(root, p)]
        # A token whose own value says it is not defined is a guess, however often it is used.
        hedged = bool(_HEDGE.search(token.value))
        verdict = _measured_token_check(token, style) if exact and style is not None else None
        if verdict is None:
            haystack = _evidence_text(root, real)
            name, value = token.name.lower(), token.value.lower()
            shown = bool(real) and (name in haystack or value in haystack)
            verdict = shown or name in measured or value in measured
        tokens.append(
            DesignToken(
                category=token.category,
                name=scrub(token.name),
                value=scrub(token.value),
                usage=scrub(token.usage),
                evidence_paths=real,
                unverified=hedged or not verdict,
            )
        )
    components: list[UiComponent] = []
    for component in design.components[:MAX_UI_COMPONENTS]:
        if not _exists_in(root, component.path):
            continue
        path = component.path.strip().replace("\\", "/").strip("/")
        found = measured_components.get(path)
        props = [scrub(p) for p in component.props[:MAX_STYLE_NOTES]]
        if found is not None and found.props:
            props = [p for p in props if p in found.props] or list(found.props)
        components.append(
            UiComponent(
                name=found.name if found is not None else scrub(component.name),
                path=path,
                purpose=scrub(component.purpose),
                props=props,
                usage=scrub(component.usage),
            )
        )
    return DesignSystem(
        styling_approach=scrub(design.styling_approach),
        tokens=tokens,
        layout_patterns=_notes(design.layout_patterns, MAX_STYLE_NOTES),
        components=components,
        interaction_states=_notes(design.interaction_states, MAX_STYLE_NOTES),
        responsive_rules=_notes(design.responsive_rules, MAX_STYLE_NOTES),
        accessibility_rules=_notes(design.accessibility_rules, MAX_STYLE_NOTES),
        asset_rules=_notes(design.asset_rules, MAX_STYLE_NOTES),
        rules=_notes(design.rules, MAX_STYLE_RULES),
        avoid=_notes(design.avoid, MAX_STYLE_RULES),
    )


def _clean_code_style(code: CodeStyle) -> CodeStyle:
    return CodeStyle(
        formatting=_notes(code.formatting, MAX_STYLE_NOTES),
        naming=_notes(code.naming, MAX_STYLE_NOTES),
        imports=_notes(code.imports, MAX_STYLE_NOTES),
        component_patterns=_notes(code.component_patterns, MAX_STYLE_NOTES),
        data_and_state=_notes(code.data_and_state, MAX_STYLE_NOTES),
        error_handling=_notes(code.error_handling, MAX_STYLE_NOTES),
        comments_and_docs=_notes(code.comments_and_docs, MAX_STYLE_NOTES),
        avoid=_notes(code.avoid, MAX_STYLE_RULES),
    )


def verify_against_files(
    analysis: ProfileAnalysis, workspace: Path, style: StyleFacts | None = None
) -> ProfileAnalysis:
    """Drop paths that do not exist, mark unsupported features, cap sizes, redact secrets.

    ``style`` (the measured facts of the same checkout) lets a design token that is only a
    utility class the code uses (no configuration file names it) still count as verified.
    """
    root = workspace.resolve()
    features = []
    for feature in analysis.features[:MAX_FEATURES]:
        real = [p for p in feature.evidence_paths if _exists_in(root, p)]
        features.append(
            Feature(
                name=scrub(feature.name),
                description=scrub(feature.description),
                evidence_paths=real,
                unverified=not real,
            )
        )
    modules = [
        KeyModule(path=m.path, responsibility=scrub(m.responsibility))
        for m in analysis.key_modules[:MAX_KEY_MODULES]
        if _exists_in(root, m.path)
    ]
    entities = []
    for entity in analysis.domain_model[:MAX_DOMAIN_ENTITIES]:
        real = [p for p in entity.evidence_paths if _exists_in(root, p)]
        entities.append(
            DomainEntity(
                name=scrub(entity.name),
                identifier=scrub(entity.identifier) if entity.identifier else None,
                fields=[scrub(f) for f in entity.fields[:30]],
                evidence_paths=real,
                unverified=not real,
            )
        )
    interfaces = []
    for interface in analysis.interfaces[:MAX_INTERFACES]:
        real = [p for p in interface.evidence_paths if _exists_in(root, p)]
        interfaces.append(
            Interface(
                kind=interface.kind,
                name=scrub(interface.name),
                behaviour=scrub(interface.behaviour),
                evidence_paths=real,
                unverified=not real,
            )
        )
    flagged = [scrub(c) for c in analysis.flagged_instructions[:MAX_FLAGGED_INSTRUCTIONS]]

    def rules(items: list[str], cap: int) -> list[str]:
        """``items`` without the agent orders the model kept anyway (moved to ``flagged``)."""
        kept = []
        for item in items[:cap]:
            text = scrub(item)
            if is_agent_instruction(text):
                if text not in flagged and len(flagged) < MAX_FLAGGED_INSTRUCTIONS:
                    flagged.append(text)
            else:
                kept.append(text)
        return kept

    return ProfileAnalysis(
        summary=scrub(analysis.summary),
        key_modules=modules,
        features=features,
        conventions=rules(analysis.conventions, MAX_CONVENTIONS),
        constraints=rules(analysis.constraints, MAX_CONSTRAINTS),
        domain_model=entities,
        interfaces=interfaces,
        error_conventions=rules(analysis.error_conventions, MAX_ERROR_CONVENTIONS),
        non_goals=[scrub(c) for c in analysis.non_goals[:MAX_NON_GOALS]],
        testing=rules(analysis.testing, MAX_TESTING_NOTES),
        flagged_instructions=flagged,
        design_system=(
            _verify_design_system(analysis.design_system, root, style)
            if analysis.design_system is not None
            else None
        ),
        code_style=(
            _clean_code_style(analysis.code_style) if analysis.code_style is not None else None
        ),
    )
