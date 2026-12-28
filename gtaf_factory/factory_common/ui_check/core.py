"""The UI consistency check: does a change look like the rest of the project?

Standard library only (see ``classes``). Input: the files a change touched (``changes``) and the
project's measured look (``vocab``). Output: violations, each with the place, the rule, the evidence
from the project and a concrete fix taken from the project's own code (the most used class of the
same kind, the recipe an element of that kind carries, the call site of the component to use).

Only what the change *adds* is judged: a class already present in the file's base version, or a
page that already had another shell, is not the change's doing.

Blocking rules are the ones that are precise enough to send a change back without a person looking:

* UI-01 a colour, type, radius or shadow class the project neither uses nor defines, or a class
  drawing on a broken token the project does not already use
* UI-02 an arbitrary value (``text-[#123]``) of those kinds, where the project avoids them
* UI-03 a literal colour in UI code, where the project uses none
* UI-04 a new page not wrapped in the shell (nearly) every page uses, or a page that lost it
* UI-05 a raw ``<button>``/``<img>``/``<a href="/...">`` in a page where the project uses a
  component
* UI-06 a new dependency or stylesheet the design did not ask for
* UI-07 a new component that duplicates an existing one
* UI-08 a component the design says to build with that no changed file imports (advisory once a
  review objected to that component: ``design["objected"]``)

Advisory (reported, never blocking): UI-09 off-vocabulary spacing / layout classes and formatting
habits, UI-10 an element styled unlike any recipe of its kind, and the softer cases of the rules
above.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath
from typing import Any

from .changes import ChangedFile
from .classes import ARBITRARY, arbitrary_family, class_tokens, split_variants, utility_family
from .jsx import Element, page_shell_index, scan
from .tokens import is_default, lookup, theme_ref, token_index

UI_SUFFIXES = {".jsx", ".tsx", ".js", ".ts", ".mjs", ".vue", ".svelte", ".astro", ".html"}
MARKUP_SUFFIXES = {".jsx", ".tsx", ".vue", ".svelte", ".astro", ".html"}
STYLESHEET_SUFFIXES = {".css", ".scss", ".sass", ".less"}
_TEST = re.compile(r"(^|/)(__tests__|tests?)/|\.(test|spec|stories)\.[jt]sx?$")
_SKIPPED = re.compile(r"(^|/)(node_modules|vendor|dist|build|out|coverage|public|static)/")
_NOT_PAGES = re.compile(
    r"(^|/)(_app|_document|_error|layout|template|loading|error|head)\.[jt]sx?$"
)
_COMPONENT_DIRS = {
    "components",
    "component",
    "ui",
    "widgets",
    "shared",
    "common",
    "partials",
    "layouts",
}
_LITERAL_COLOR = re.compile(r"(?<![\w&\[])#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?)\(\s*\d")
_INLINE_STYLE = re.compile(r"""\bstyle\s*=\s*[{"']""")
_IMPORT_SPEC = re.compile(
    r"""(?:\bfrom\s+|\bimport\s*\(\s*|\brequire\s*\(\s*|^\s*import\s+)["']([^"']+)["']""", re.M
)
_IMPORT_QUOTE = re.compile(r"""^\s*import\s.*\sfrom\s+(['"])""")
_HREF_INTERNAL = re.compile(r"""\bhref\s*=\s*(?:["']/|\{\s*["'`]/)""")

#: Kinds whose off-vocabulary use visibly changes the look: these block.
BLOCKING_FAMILIES = {"color", "radius", "shadow"}
#: Type classes that block (sizes, families, weights); alignment and tracking are advisory.
_TYPE_BLOCKING = re.compile(r"^(text-(xs|sm|base|lg|xl|[2-9]xl)|font-[a-z][\w-]*)$")
_PRIMITIVES = ("button", "card", "link", "modal", "dialog", "input", "layout", "badge", "select")
#: A component must win this share against the raw element before a raw one blocks.
COMPONENT_SHARE = 0.8
SHELL_SHARE = 0.7
HABIT_SHARE = 0.9
MAX_VIOLATIONS = 40


@dataclass
class Violation:
    rule: str
    blocking: bool
    path: str
    line: int
    message: str
    fix: str
    snippet: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def as_line(self) -> str:
        """One line for an agent: rule, place, problem, fix (kept under 600 characters)."""
        kind = "BLOCKING" if self.blocking else "advisory"
        text = f"{self.rule} [{kind}] {self.path}:{self.line}: {self.message} Fix: {self.fix}"
        return text if len(text) <= 590 else text[:587] + "..."


# ----- helpers ---------------------------------------------------------------------------------


def _suffix(path: str) -> str:
    return PurePosixPath(path).suffix.lower()


def is_ui_file(path: str) -> bool:
    return (
        _suffix(path) in UI_SUFFIXES
        and not _TEST.search(path)
        and not _SKIPPED.search(path)
        and not re.search(r"(\.config\.[cm]?[jt]s|\.d\.ts|\.min\.js)$", path)
    )


def is_page(path: str, page_dirs: Iterable[str]) -> bool:
    parts = path.split("/")
    dirs = set(page_dirs)
    in_page_dir = any(p in dirs for p in parts[:-1])
    in_component_dir = any(p in _COMPONENT_DIRS for p in parts[:-1])
    return (
        in_page_dir
        and not in_component_dir
        and _suffix(path) in MARKUP_SUFFIXES
        and not _NOT_PAGES.search(path)
        and "/api/" not in f"/{path}"
    )


def is_component_path(path: str) -> bool:
    parts = path.split("/")
    stem = PurePosixPath(path).stem
    return _suffix(path) in MARKUP_SUFFIXES and (
        any(p in _COMPONENT_DIRS for p in parts[:-1]) or stem[:1].isupper()
    )


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _added_class_tokens(changed: ChangedFile) -> list[tuple[str, int]]:
    """Class names this change added to the file, each with a line it appears on.

    A class counts as added when the file now holds it more often than its base version did, so
    reformatting or moving existing markup adds nothing.
    """
    if changed.text is None:
        return []
    base = Counter(class_tokens(changed.base_text or ""))
    now = Counter(class_tokens(changed.text))
    extra = {
        token: now[token] - base.get(token, 0) for token in now if now[token] > base.get(token, 0)
    }
    if not extra:
        return []
    found: list[tuple[str, int]] = []
    lines = changed.text.splitlines()
    for token in sorted(extra):
        line = next(
            (
                n
                for n in sorted(changed.added)
                if token in changed.added[n].split() or token in changed.added[n]
            ),
            None,
        )
        if line is None:
            line = next((i + 1 for i, text in enumerate(lines) if token in text), 1)
        found.append((token, line))
    return found


def _changed_elements(changed: ChangedFile, elements: Sequence[Element]) -> list[Element]:
    """Elements whose opening tag touches an added line."""
    if changed.text is None:
        return []
    if changed.status == "added":
        return list(elements)
    out = []
    for element in elements:
        first = element.line
        last = _line_of(changed.text, element.end - 1)
        if any(first <= n <= last for n in changed.added):
            out.append(element)
    return out


def _top(vocab: Mapping[str, Any], predicate: Any, limit: int = 3) -> list[str]:
    classes: Mapping[str, int] = vocab.get("classes") or {}
    picked = [c for c in classes if predicate(c)]
    picked.sort(key=lambda c: (-classes[c], c))
    return picked[:limit]


def _suggest(utility: str, family: str, vocab: Mapping[str, Any]) -> str:
    prefix = utility.split("-", 1)[0]
    ref = theme_ref(utility)

    def same_kind(c: str) -> bool:
        if utility_family(c) != family:
            return False
        if family == "color":
            return c.split("-", 1)[0] == prefix
        if ref is not None:
            other = theme_ref(c)
            return other is not None and other[0] == ref[0]
        return c.split("-", 1)[0] == prefix

    options = [c for c in _top(vocab, same_kind) if _broken_class(c, vocab) is None]
    if options:
        counts = vocab.get("classes") or {}
        return "use what the project uses: " + ", ".join(f"{c} (x{counts[c]})" for c in options)
    return "use a class the project already uses for this (see the style guide)"


def _arbitrary_base(utility: str, family: str) -> str:
    """A representative class of the same kind, to suggest alternatives for an arbitrary value."""
    prefix = utility.split("-[", 1)[0]
    return {"color": f"{prefix}-gray-500", "typography": "text-sm"}.get(family, f"{prefix}-4")


def _broken_class(utility: str, vocab: Mapping[str, Any]) -> str | None:
    index = token_index(vocab.get("tokens") or [])
    _, token = lookup(utility, index)
    if token is not None and token.get("broken"):
        return str(token.get("broken_reason") or "its token is broken")
    return None


def _recipe_hint(kind: str, vocab: Mapping[str, Any]) -> str:
    recipes = [r for r in vocab.get("recipes") or [] if r.get("element") == kind]
    if not recipes:
        return ""
    best = recipes[0]
    return f"{kind} here is styled `{best['classes']}` ({best['example']})"


# ----- rules -----------------------------------------------------------------------------------


def _class_rules(changed: ChangedFile, vocab: Mapping[str, Any]) -> list[Violation]:
    """UI-01, UI-02 and the class part of UI-09."""
    if not vocab.get("uses_tailwind"):
        return []
    out: list[Violation] = []
    classes: Mapping[str, int] = vocab.get("classes") or {}
    variants: Mapping[str, int] = vocab.get("variants") or {}
    arbitrary: Mapping[str, int] = vocab.get("arbitrary") or {}
    index = token_index(vocab.get("tokens") or [])
    for token, line in _added_class_tokens(changed):
        found_variants, utility = split_variants(token)
        if not utility:
            continue
        for variant in found_variants:
            if variant not in variants and not variant.startswith(
                ("[", "group-", "peer-", "data-", "aria-")
            ):
                out.append(
                    Violation(
                        "UI-09",
                        False,
                        changed.path,
                        line,
                        f"variant `{variant}:` in `{token}` is not used anywhere in the project.",
                        "use the breakpoints and states the project uses: "
                        + ", ".join(sorted(variants, key=lambda v: -variants[v])[:6]),
                        token,
                    )
                )
        if ARBITRARY.search(utility):
            family = arbitrary_family(utility)
            seen = int(arbitrary.get(family, 0))
            blocking = (family in BLOCKING_FAMILIES or family == "typography") and seen <= 1
            if blocking or seen == 0:
                out.append(
                    Violation(
                        "UI-02",
                        blocking,
                        changed.path,
                        line,
                        f"arbitrary value `{token}`: the project uses {seen} arbitrary "
                        f"{family} values; its {family} comes from the theme.",
                        _suggest(_arbitrary_base(utility, family), family, vocab),
                        token,
                    )
                )
            continue
        family = utility_family(utility)
        ref, theme_token = lookup(utility, index)
        broken = theme_token is not None and bool(theme_token.get("broken"))
        if utility in classes and not broken:
            continue
        if broken:
            reason = theme_token.get("broken_reason") if theme_token else ""
            used_already = utility in classes
            out.append(
                Violation(
                    "UI-01",
                    not used_already,
                    changed.path,
                    line,
                    f"`{token}` draws on a broken token ({reason}): it renders as nothing."
                    + (
                        " The project already uses it, so it matches the existing look."
                        if used_already
                        else ""
                    ),
                    _suggest(utility, family, vocab),
                    token,
                )
            )
            continue
        if theme_token is not None:
            continue  # a token the project defines, just not used yet
        blocking_kind = family in BLOCKING_FAMILIES or (
            family == "typography" and bool(_TYPE_BLOCKING.match(utility))
        )
        if family == "other" or (
            ref is None
            and not blocking_kind
            and family
            not in ("spacing", "sizing", "layout", "focus", "border", "typography", "motion")
        ):
            continue  # a project class (`markdown`) or a plugin's: nothing to compare with
        default_note = ""
        if ref is not None and is_default(*ref):
            default_note = " (a Tailwind default the project never chose)"
        out.append(
            Violation(
                "UI-01" if blocking_kind else "UI-09",
                blocking_kind,
                changed.path,
                line,
                f"`{token}` is not used anywhere in the project and is not one of its tokens"
                f"{default_note}.",
                _suggest(utility, family, vocab),
                token,
            )
        )
    return out


def _literal_rules(changed: ChangedFile, vocab: Mapping[str, Any]) -> list[Violation]:
    """UI-03: literal colours and inline styles on added lines."""
    out: list[Violation] = []
    suffix = _suffix(changed.path)
    color_tokens = [
        t
        for t in vocab.get("tokens") or []
        if t.get("theme_key") == "colors" and not t.get("broken")
    ]
    for number, text in sorted(changed.added.items()):
        stripped = text.strip()
        if suffix in STYLESHEET_SUFFIXES:
            if stripped.startswith(("--", "$")) or not color_tokens:
                continue  # declaring a token is how tokens are made
            if _LITERAL_COLOR.search(text):
                out.append(
                    Violation(
                        "UI-03",
                        True,
                        changed.path,
                        number,
                        "literal colour in a stylesheet of a project with a colour palette.",
                        "use a palette colour: "
                        + ", ".join(
                            t["name"]
                            for t in sorted(color_tokens, key=lambda t: -t.get("used", 0))[:5]
                        ),
                        stripped[:120],
                    )
                )
            continue
        if _LITERAL_COLOR.search(text):
            few = int(vocab.get("literal_colors") or 0) <= 2
            out.append(
                Violation(
                    "UI-03",
                    few,
                    changed.path,
                    number,
                    "literal colour in UI code (the project has "
                    f"{vocab.get('literal_colors', 0)}).",
                    "use a colour class from the palette (see the style guide's tokens)",
                    stripped[:120],
                )
            )
        if _INLINE_STYLE.search(text):
            out.append(
                Violation(
                    "UI-03",
                    False,
                    changed.path,
                    number,
                    f"inline style (the project has {vocab.get('inline_styles', 0)} in "
                    f"{vocab.get('ui_files', 0)} UI files).",
                    "style with the project's classes unless the value is computed at run time",
                    stripped[:120],
                )
            )
    return out


_WORD = re.compile(r"[a-z0-9]+")
_DEFAULT_EXPORT = re.compile(
    r"export\s+default\s+(?:async\s+)?(?:function\s+|class\s+)?([A-Za-z_$][\w$]*)"
)
_EVERY_PAGE = re.compile(r"\b(all|every)\s+(pages?|screens?|routes?)\b", re.IGNORECASE)


def _build_stem(build_with: Any) -> str:
    return str(build_with or "").rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()


def _screen_names_page(screen: str, changed: ChangedFile) -> bool:
    """Whether a design spec's free-text ``screen`` is about this page (or every page)."""
    if _EVERY_PAGE.search(screen):
        return True
    words = set(_WORD.findall(screen.lower()))
    stem = PurePosixPath(changed.path).stem.lower()
    names = {w for w in _WORD.findall(stem) if w}
    if stem == "index":
        names.add("home")
    exported = _DEFAULT_EXPORT.search(changed.text or "")
    if exported:
        names.add(exported.group(1).lower())
    return bool(names & words)


def _design_asks_shell(design: Mapping[str, Any], shell: str | None, changed: ChangedFile) -> bool:
    """Whether the design says to build *this* page with the project's page shell.

    A spec that builds something with the shell file applies to the pages its ``screen`` names. A
    spec for "the main container inside Layout" (screen "Layout") is about the shell component,
    not an order to wrap every changed page in it; reading it that way blocked a 404 page that the
    project deliberately keeps outside Layout, against the reviewer and the repo profile. A spec
    without a screen, or for "all pages", still applies to every page.
    """
    if not shell:
        return False
    key = shell.lower()
    specs = [
        s for s in design.get("element_specs") or [] if _build_stem(s.get("build_with")) == key
    ]
    if specs:
        return any(
            not str(s.get("screen") or "").strip()
            or _screen_names_page(str(s.get("screen")), changed)
            for s in specs
        )
    return any(str(c.get("name", "")) == shell for c in design.get("components_reused") or [])


def _shell_rule(
    changed: ChangedFile, vocab: Mapping[str, Any], design_shell: str | None
) -> list[Violation]:
    """UI-04: a page's shell."""
    shell = vocab.get("shell") or {}
    total = int(shell.get("pages_total") or 0)
    if not shell or total < 3 or changed.text is None:
        return []
    if not is_page(changed.path, vocab.get("page_dirs") or []):
        return []
    share = int(shell.get("pages_with_shell") or 0) / total
    if share < SHELL_SHARE:
        return []
    wanted = shell["shell"]
    elements = scan(changed.text)
    index = page_shell_index(changed.text, elements)
    now = elements[index].tag if index is not None else None
    if now == wanted:
        return []
    before = None
    if changed.base_text is not None:
        base_elements = scan(changed.base_text)
        base_index = page_shell_index(changed.base_text, base_elements)
        before = base_elements[base_index].tag if base_index is not None else None
    new_page = changed.status == "added"
    lost = before == wanted
    asked = design_shell == wanted
    blocking = new_page or lost or asked
    where = f" from {shell['path']}" if shell.get("path") else ""
    example = next(
        (
            f" (e.g. {c['path']}:{c['line']}: `{c['snippet']}`)"
            for c in vocab.get("call_sites") or []
            if c.get("component") == wanted
        ),
        "",
    )
    reason = (
        "a new page"
        if new_page
        else "this page used it before the change"
        if lost
        else "the design says to build it with it"
        if asked
        else "this page was an exception before the change"
    )
    line = elements[index].line if index is not None else 1
    return [
        Violation(
            "UI-04",
            blocking,
            changed.path,
            line,
            f"page is wrapped in `{now or 'nothing'}`, but {shell['pages_with_shell']} of {total} "
            f"pages are wrapped in `{wanted}` ({reason}).",
            f"wrap the page's content in {wanted}{where}{example}",
            now or "",
        )
    ]


def _raw_element_rule(
    changed: ChangedFile, vocab: Mapping[str, Any], elements: Sequence[Element]
) -> list[Violation]:
    """UI-05: raw controls where the project uses a component."""
    usage = {u["element"]: u for u in vocab.get("element_usage") or []}
    page = is_page(changed.path, vocab.get("page_dirs") or [])
    out: list[Violation] = []
    for element in _changed_elements(changed, elements):
        info = usage.get(element.tag)
        if not info or not info.get("component"):
            continue
        if element.tag == "a" and not _HREF_INTERNAL.search(element.attrs):
            continue  # external links stay <a>
        raw = int(info.get("raw_in_pages", 0)) + int(info.get("raw_in_components", 0))
        uses = int(info.get("component_uses", 0))
        share = uses / (uses + raw) if uses + raw else 0.0
        if share < COMPONENT_SHARE and not (
            page and int(info.get("raw_in_pages", 0)) == 0 and uses
        ):
            continue
        where = f" from {info['component_path']}" if info.get("component_path") else ""
        out.append(
            Violation(
                "UI-05",
                page,
                changed.path,
                element.line,
                f"raw <{element.tag}>: the project uses {info['component']}{where} ({uses}x) "
                f"and {info.get('raw_in_pages', 0)} raw <{element.tag}> in pages.",
                f"use {info['component']}{where}. " + _recipe_hint(str(info["component"]), vocab),
                f"<{element.tag}{element.attrs[:80]}>",
            )
        )
    return out


def _recipe_rule(
    changed: ChangedFile, vocab: Mapping[str, Any], elements: Sequence[Element]
) -> list[Violation]:
    """UI-10 (advisory): an element styled unlike every recipe of its kind."""
    recipes: dict[str, list[Mapping[str, Any]]] = {}
    for recipe in vocab.get("recipes") or []:
        recipes.setdefault(str(recipe.get("element")), []).append(recipe)
    names = {c["path"]: c["name"] for c in vocab.get("components") or []}
    out: list[Violation] = []
    for element in _changed_elements(changed, elements):
        kind = element.tag
        if kind not in recipes or not element.classes:
            continue
        mine = set(element.classes)
        best = max(
            (len(mine & set(r["classes"].split())) / len(mine | set(r["classes"].split())), r)
            for r in recipes[kind]
        )
        if best[0] >= 0.5:
            continue
        other = None
        for other_kind, rs in recipes.items():
            if other_kind == kind:
                continue
            for r in rs:
                score = len(mine & set(r["classes"].split())) / len(
                    mine | set(r["classes"].split())
                )
                if score >= 0.5 and (other is None or score > other[0]):
                    other = (score, other_kind, r)
        hint = (
            f"; the classes look taken from a {other[1]} ({other[2]['example']})" if other else ""
        )
        out.append(
            Violation(
                "UI-10",
                False,
                changed.path,
                element.line,
                f"<{kind}> is styled `{element.class_string}`, unlike any {kind} in the "
                f"project{hint}.",
                _recipe_hint(kind, vocab)
                or "copy the styling of the nearest existing element of this kind",
                element.class_string[:120],
            )
        )
    del names
    return out


def _dependency_rule(
    changed: ChangedFile, vocab: Mapping[str, Any], design: Mapping[str, Any]
) -> list[Violation]:
    """UI-06: new dependencies (package.json) and new stylesheets."""
    allowed = {str(d).lower() for d in design.get("new_dependencies") or []}
    out: list[Violation] = []
    if PurePosixPath(changed.path).name == "package.json" and changed.text:
        try:
            now = json.loads(changed.text)
            before = json.loads(changed.base_text) if changed.base_text else {}
        except json.JSONDecodeError:
            return out
        for section in ("dependencies", "devDependencies", "peerDependencies"):
            new = set((now.get(section) or {}).keys()) - set((before.get(section) or {}).keys())
            for name in sorted(new):
                if name.lower() in allowed:
                    continue
                line = next((n for n, t in changed.added.items() if f'"{name}"' in t), 1)
                out.append(
                    Violation(
                        "UI-06",
                        True,
                        changed.path,
                        line,
                        f"new dependency `{name}` that the design does not list.",
                        "build it with what the project already has, or have the design list the "
                        "dependency under ui_consistency.new_dependencies with a reason",
                        name,
                    )
                )
    if changed.status == "added" and _suffix(changed.path) in STYLESHEET_SUFFIXES:
        if not any(changed.path in str(d) for d in design.get("deviations") or []):
            out.append(
                Violation(
                    "UI-06",
                    True,
                    changed.path,
                    1,
                    "new stylesheet: the project styles with its existing utility classes and "
                    "stylesheets.",
                    "use the project's classes and tokens; extend an existing stylesheet only if "
                    "the design asks for it",
                    changed.path,
                )
            )
    return out


def _duplicate_rule(
    changed: ChangedFile, vocab: Mapping[str, Any], design: Mapping[str, Any]
) -> list[Violation]:
    """UI-07: a new component duplicating an existing one."""
    if changed.status != "added" or not is_component_path(changed.path):
        return []
    planned = {_norm(str(c.get("name", ""))) for c in design.get("new_components") or []}
    stem = _norm(PurePosixPath(changed.path).stem)
    if stem in planned:
        return []
    for component in vocab.get("components") or []:
        existing = _norm(component["name"])
        if not existing or component["path"] == changed.path:
            continue
        same = existing == stem
        primitive = next((p for p in _PRIMITIVES if p in stem and p == existing), None)
        if same or primitive:
            return [
                Violation(
                    "UI-07",
                    True,
                    changed.path,
                    1,
                    f"new component duplicates {component['name']} ({component['path']}).",
                    f"use {component['name']} from {component['path']} (extend it with a prop if "
                    "it truly lacks something)",
                    changed.path,
                )
            ]
    return []


def _design_rule(files: Sequence[ChangedFile], design: Mapping[str, Any]) -> list[Violation]:
    """UI-08: components the design builds with must be imported by the change.

    ``design["objected"]`` holds the components a review of this change objected to. Demanding one
    of them would leave no version that passes both, so for those the rule only advises.
    """
    objected = set(design.get("objected") or [])
    wanted: dict[str, str] = {}
    for spec in design.get("element_specs") or []:
        build = str(spec.get("build_with") or "")
        if build and not build.startswith("recipe:") and "/" in build:
            wanted[build] = str(spec.get("element") or build)
    for comp in design.get("components_reused") or []:
        if comp.get("path"):
            wanted.setdefault(str(comp["path"]), str(comp.get("name") or comp["path"]))
    if not wanted:
        return []
    texts = [f for f in files if f.text and is_ui_file(f.path)]
    if not texts:
        return []
    imported: set[str] = set()
    for changed in texts:
        for spec in _IMPORT_SPEC.findall(changed.text or ""):
            imported.add(re.sub(r"^(@|~|#)/", "", spec).lstrip("./"))
    out: list[Violation] = []
    for path, element in wanted.items():
        bare = re.sub(r"\.(jsx|tsx|js|ts|vue|svelte|astro)$", "", path)
        stem = bare.rsplit("/", 1)[-1]
        hit = any(
            bare.endswith(i) or i.endswith(bare) or i.rsplit("/", 1)[-1] == stem for i in imported
        )
        if any(f.path == path for f in files):
            hit = True  # the change edits that component itself
        if not hit:
            out.append(
                Violation(
                    "UI-08",
                    path not in objected,
                    texts[0].path,
                    1,
                    f"the design builds `{element}` with {path}, but no changed file imports it."
                    + (" A review objected to it, and the review decides." * (path in objected)),
                    "do what the review asks; leave the component out if it says so"
                    if path in objected
                    else f"import and use the component from {path} as the design specifies",
                    path,
                )
            )
    return out


def _habit_rule(changed: ChangedFile, vocab: Mapping[str, Any]) -> list[Violation]:
    """UI-09 (advisory): quotes and semicolons on added import lines."""
    habits = vocab.get("habits") or {}
    out: list[Violation] = []
    if _suffix(changed.path) not in UI_SUFFIXES:
        return out
    for number, text in sorted(changed.added.items()):
        match = _IMPORT_QUOTE.match(text)
        if not match:
            continue
        quote = "single" if match.group(1) == "'" else "double"
        if (
            habits.get("quotes")
            and float(habits.get("quotes_share") or 0) >= HABIT_SHARE
            and quote != habits["quotes"]
        ):
            out.append(
                Violation(
                    "UI-09",
                    False,
                    changed.path,
                    number,
                    f"{quote} quotes on an import; the project uses {habits['quotes']}.",
                    f"use {habits['quotes']} quotes",
                    text.strip()[:120],
                )
            )
        semi = text.rstrip().endswith(";")
        if (
            habits.get("semicolons")
            and float(habits.get("semicolons_share") or 0) >= HABIT_SHARE
            and semi != (habits["semicolons"] == "always")
        ):
            out.append(
                Violation(
                    "UI-09",
                    False,
                    changed.path,
                    number,
                    f"semicolons on imports: the project uses '{habits['semicolons']}'.",
                    "match the project's semicolon habit",
                    text.strip()[:120],
                )
            )
        break  # one habit note per file is enough
    return out


# ----- entry point -----------------------------------------------------------------------------


def check(files: Sequence[ChangedFile], vocab: Mapping[str, Any]) -> list[Violation]:
    """Every violation of the change in ``files`` against the project described by ``vocab``."""
    design: Mapping[str, Any] = vocab.get("design") or {}
    shell = (vocab.get("shell") or {}).get("shell")
    out: list[Violation] = []
    for changed in files:
        if changed.status == "deleted":
            continue
        out.extend(_dependency_rule(changed, vocab, design))
        if _suffix(changed.path) in STYLESHEET_SUFFIXES:
            out.extend(_literal_rules(changed, vocab))
            continue
        if not is_ui_file(changed.path) or changed.text is None:
            continue
        out.extend(_class_rules(changed, vocab))
        out.extend(_literal_rules(changed, vocab))
        if _suffix(changed.path) in MARKUP_SUFFIXES or "<" in (changed.text or ""):
            elements = scan(changed.text)
            asked = shell if _design_asks_shell(design, shell, changed) else None
            out.extend(_shell_rule(changed, vocab, asked))
            out.extend(_raw_element_rule(changed, vocab, elements))
            out.extend(_recipe_rule(changed, vocab, elements))
        out.extend(_duplicate_rule(changed, vocab, design))
        out.extend(_habit_rule(changed, vocab))
    out.extend(_design_rule(files, design))
    out.sort(key=lambda v: (not v.blocking, v.path, v.line, v.rule))
    return out[:MAX_VIOLATIONS]


def summary(violations: Sequence[Violation]) -> str:
    blocking = sum(1 for v in violations if v.blocking)
    return f"{blocking} blocking, {len(violations) - blocking} advisory"


__all__ = ["Violation", "check", "is_page", "is_ui_file", "summary"]
