"""Does the design fit the target project's existing UI? Checked against the pinned profile.

A design that names a component, a class, a token or a reference file the project does not have
is a design the Engineer cannot follow without guessing, and the guess is what makes new UI look
foreign. Every such claim in the design's ``ui_consistency`` section is checked against the
measured style facts of the pinned profile (``StyleFacts``); each error names what is wrong and
what the project has instead, so the Design Agent's retry can fix it.

The one thing a design may name without the project having used it is a size or a space on
Tailwind's own scale (``w-10``, ``mt-1``), unless the project's theme replaces that scale.

Nothing is checked when the profile has no UI (no UI files measured). When it has, a design without
a ``ui_consistency`` section is an error: the section is how the design says which existing pieces
build each visible element.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from gtaf_factory.factory_common.ui_check.classes import ARBITRARY, split_variants, utility_family
from gtaf_factory.factory_common.ui_check.tokens import is_default_size, lookup, token_index
from gtaf_factory.orchestrator.validation.validation_models import (
    ValidationError,
    ValidationErrorCode,
    ValidationResult,
)

MAX_ERRORS = 25


def _known_paths(style: Mapping[str, Any]) -> set[str]:
    paths = {str(e.get("path")) for e in style.get("ui_index") or []}
    paths |= {str(c.get("path")) for c in style.get("components") or []}
    paths |= {str(s.get("path")) for s in style.get("ui_sources") or []}
    return paths


def _alternatives(utility: str, style: Mapping[str, Any]) -> str:
    """The classes of the same kind the project uses most, none of them broken."""
    family = utility_family(utility)
    prefix = utility.split("-", 1)[0]
    index = token_index(style.get("defined_tokens") or [])

    def broken(name: str) -> bool:
        _, token = lookup(name, index)
        return token is not None and bool(token.get("broken"))

    counts = [
        (int(u["count"]), str(u["name"]))
        for u in style.get("class_vocabulary") or []
        if utility_family(str(u["name"])) == family
        and str(u["name"]).split("-", 1)[0] == prefix
        and str(u["name"]) != utility
        and not broken(str(u["name"]))
    ]
    counts.sort(key=lambda t: (-t[0], t[1]))
    return ", ".join(name for _, name in counts[:5]) or "see the style guide"


def _has_default_sizes(style: Mapping[str, Any]) -> bool:
    """True when Tailwind's own spacing scale applies: not replaced under ``theme.spacing``."""
    return bool(style.get("uses_tailwind")) and not any(
        t.get("theme_key") == "spacing" and t.get("replaces_defaults")
        for t in style.get("defined_tokens") or []
    )


def class_problem(token: str, style: Mapping[str, Any]) -> str | None:
    """Why ``token`` is not a class the project uses or defines, or None when it is fine."""
    vocabulary = {str(u["name"]) for u in style.get("class_vocabulary") or []}
    variants = {str(u["name"]) for u in style.get("variants") or []}
    index = token_index(style.get("defined_tokens") or [])
    found_variants, utility = split_variants(token)
    if not utility:
        return None
    unknown = [
        v
        for v in found_variants
        if v not in variants and not v.startswith(("group-", "peer-", "data-", "aria-", "["))
    ]
    if unknown:
        return f"variant '{unknown[0]}:' is not used anywhere in the project"
    if ARBITRARY.search(utility):
        return "arbitrary values bypass the project's theme; use a class the project uses"
    _, theme_token = lookup(utility, index)
    if theme_token is not None and theme_token.get("broken") and utility not in vocabulary:
        return (
            f"it draws on a broken token ({theme_token.get('broken_reason')}) and renders as "
            f"nothing; the project uses: {_alternatives(utility, style)}"
        )
    if utility in vocabulary or theme_token is not None:
        return None  # used here (a broken one too: it reproduces the existing look) or defined
    if _has_default_sizes(style) and is_default_size(utility):
        return None  # a size not used yet; the CI UI check only advises on these (UI-09)
    return (
        f"the project neither uses nor defines it; the project uses: "
        f"{_alternatives(utility, style)}. If the size or spacing you need is not among them, "
        f"leave this class out and build the element with an existing component that already has "
        f"it (for example a Button's size variant), or use the nearest class listed; do not "
        f"repeat this class"
    )


def validate_design_ui(
    content: Mapping[str, Any], style: Mapping[str, Any] | None
) -> ValidationResult:
    """Check ``content['ui_consistency']`` against the profile's style facts (``style``)."""
    if not style or not (style.get("ui_index") or style.get("class_vocabulary")):
        return ValidationResult.ok()
    section = content.get("ui_consistency")
    if not isinstance(section, Mapping):
        return ValidationResult.failed(
            [
                ValidationError(
                    path="ui_consistency",
                    code=ValidationErrorCode.REQUIRED,
                    message=(
                        "The target repository has a UI: add the 'ui_consistency' section "
                        "(reference_files, element_specs, components_reused, new_components, "
                        "new_dependencies, deviations) built from the project style guide."
                    ),
                )
            ]
        )
    errors: list[ValidationError] = []
    known = _known_paths(style)
    defined = {str(t.get("name")) for t in style.get("defined_tokens") or []}
    broken = {str(t.get("name")) for t in style.get("defined_tokens") or [] if t.get("broken")}
    recipes = {str(r.get("element")) for r in style.get("recipes") or []}
    new_names = {str(c.get("name")) for c in section.get("new_components") or []}

    def error(path: str, message: str) -> None:
        if len(errors) < MAX_ERRORS:
            errors.append(
                ValidationError(
                    path=path, code=ValidationErrorCode.UI_INCONSISTENT, message=message
                )
            )

    for i, ref in enumerate(section.get("reference_files") or []):
        if str(ref.get("path")) not in known:
            error(
                f"ui_consistency.reference_files[{i}].path",
                f"'{ref.get('path')}' is not a page or component of the repository; use a path "
                "from the reference files or the style guide.",
            )
    for i, comp in enumerate(section.get("components_reused") or []):
        if str(comp.get("path")) not in known:
            error(
                f"ui_consistency.components_reused[{i}].path",
                f"'{comp.get('path')}' is not a component of the repository; reuse one the style "
                "guide lists (with its exact path) or declare it under new_components.",
            )
    for i, spec in enumerate(section.get("element_specs") or []):
        where = f"ui_consistency.element_specs[{i}]"
        build = str(spec.get("build_with", ""))
        if build.startswith("recipe:"):
            element = build.split(":", 1)[1]
            if element not in recipes:
                error(
                    f"{where}.build_with",
                    f"no measured recipe for '{element}'; recipes exist for: "
                    f"{', '.join(sorted(recipes)[:15]) or 'none'}.",
                )
        elif build.startswith("new:"):
            if build.split(":", 1)[1] not in new_names:
                error(
                    f"{where}.build_with",
                    f"'{build}' is not declared under ui_consistency.new_components (with a "
                    "justification).",
                )
        elif build not in known:
            error(
                f"{where}.build_with",
                f"'{build}' is neither an existing component path, 'recipe:<element>' nor "
                "'new:<Name>'.",
            )
        for token in spec.get("classes") or []:
            problem = class_problem(str(token), style)
            if problem:
                error(f"{where}.classes", f"class '{token}': {problem}.")
        for token in spec.get("tokens") or []:
            name = str(token)
            if name in broken:
                error(f"{where}.tokens", f"token '{name}' is broken (renders as nothing).")
            elif defined and name not in defined and class_problem(name, style):
                # (a class the design could use anyway, listed as a token, is not an error)
                error(
                    f"{where}.tokens",
                    f"token '{name}' is not defined by the project's configuration.",
                )
    if errors:
        return ValidationResult.failed(errors)
    return ValidationResult.ok()


__all__ = ["class_problem", "validate_design_ui"]
