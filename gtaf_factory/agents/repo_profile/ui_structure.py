"""How the existing UI is put together, measured from its markup (no model, nothing executed).

``style.py`` counts classes and components; this module reads the markup's structure with the
shared JSX scanner (``gtaf_factory.factory_common.ui_check.jsx``), so that "build it like the rest" has concrete,
countable answers:

* **recipes**: the class strings each kind of element carries here (what an ``h1``, a ``Link``, a
  page container look like), most frequent first, with a place each is written;
* **page shell**: what pages are wrapped in (``Layout`` in 7 of 8 pages);
* **compositions**: what wraps what (a ``Link`` around a ``Button``);
* **element usage**: raw ``<button>``/``<a>``/``<img>`` against the component that replaces them;
* **call sites**: real usages of each component, verbatim;
* **UI index**: every page and component with its route, headings and imports, the corpus from
  which the files closest to a story are picked (``gtaf_factory.agents.common.ui_references``).
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from gtaf_factory.factory_common.ui_check.jsx import Element, page_shell_index, scan
from gtaf_factory.schemas.repo_profile import (
    MAX_CALL_SITES_PER_COMPONENT,
    MAX_RECIPES_PER_ELEMENT,
    MAX_UI_INDEX,
    CallSite,
    ComponentUsage,
    CompositionPattern,
    ElementRecipe,
    ElementUsage,
    PageShell,
    UiIndexEntry,
)

#: Native elements whose look is worth a recipe.
_RECIPE_TAGS = {
    "h1",
    "h2",
    "h3",
    "h4",
    "p",
    "a",
    "button",
    "input",
    "textarea",
    "select",
    "label",
    "img",
    "section",
    "main",
    "header",
    "footer",
    "nav",
    "ul",
    "li",
    "table",
    "form",
}
#: Framework components that stand in for a native element.
_FRAMEWORK_TAGS = {"Link", "Image", "NavLink", "RouterLink", "NuxtLink"}
#: Raw controls and what would replace each one (by component name, lower case).
_RAW_CONTROLS = {
    "button": ("button",),
    "a": ("link", "navlink", "routerlink"),
    "input": ("input", "textfield"),
    "img": ("image", "img"),
    "select": ("select", "selectdropdown", "dropdown"),
    "textarea": ("textarea",),
}
_IMPORT_STMT = re.compile(
    r"""import\s+(?:(?P<default>[A-Za-z_$][\w$]*)\s*,?\s*)?(?:\{(?P<named>[^}]*)\})?\s*from\s*["'](?P<spec>[^"']+)["']"""
)
_HEADING_TEXT = re.compile(r"<(h[1-3])\b[^>]*>(.*?)</\1>", re.S)
_TAG_OR_EXPR = re.compile(r"<[^>]*>|\{[^}]*\}")
MAX_RECIPE_ELEMENTS = 40
MAX_COMPOSITIONS = 25
MAX_HEADINGS = 3
SNIPPET_CHARS = 220


@dataclass
class _FileView:
    path: str
    text: str
    elements: list[Element]
    #: local identifier -> component path (from this file's imports)
    locals: dict[str, str] = field(default_factory=dict)
    #: local identifier -> package it came from (``next/link`` ...)
    packages: dict[str, str] = field(default_factory=dict)


def imports_of(
    text: str, importer: str, resolve: Callable[[str, str], str | None]
) -> tuple[dict[str, str], dict[str, str]]:
    """``(locals -> component path, locals -> package)`` for one file's import statements."""
    local: dict[str, str] = {}
    packages: dict[str, str] = {}
    for match in _IMPORT_STMT.finditer(text):
        names: list[str] = []
        if match.group("default"):
            names.append(match.group("default"))
        for part in (match.group("named") or "").split(","):
            part = part.strip()
            if not part or part.startswith("type "):
                continue
            names.append(part.split(" as ")[-1].strip())
        spec = match.group("spec")
        target = resolve(spec, importer)
        for name in names:
            if target:
                local[name] = target
            else:
                packages[name] = spec
    return local, packages


def route_of(path: str) -> str | None:
    """The URL a file-based-router page serves (Next.js ``pages`` / ``app``, SvelteKit, Remix)."""
    parts = path.split("/")
    if "src" in parts[:1]:
        parts = parts[1:]
    if not parts:
        return None
    stem = Path(parts[-1]).stem
    if parts[0] == "pages":
        if stem.startswith("_") or (len(parts) > 1 and parts[1] == "api"):
            return None
        segs = parts[1:-1] + ([] if stem == "index" else [stem])
        return "/" + "/".join(segs)
    if parts[0] == "app" and stem in ("page", "not-found"):
        segs = [p for p in parts[1:-1] if not (p.startswith("(") and p.endswith(")"))]
        route = "/" + "/".join(segs)
        return route if stem == "page" else (route.rstrip("/") + "/404" if segs else "/404")
    if parts[0] == "routes":
        if stem.startswith("+page"):
            return "/" + "/".join(parts[1:-1])
        if stem.startswith("_"):
            return None
        return "/" + "/".join(parts[1:-1] + ([] if stem in ("index", "route") else [stem]))
    return None


def _headings(text: str) -> list[str]:
    out = []
    for match in _HEADING_TEXT.finditer(text):
        words = " ".join(_TAG_OR_EXPR.sub(" ", match.group(2)).split())
        if words:
            out.append(words[:80])
        if len(out) >= MAX_HEADINGS:
            break
    return out


def _snippet(view: _FileView, element: Element) -> str:
    raw = view.text[element.start : element.end]
    return " ".join(raw.split())[:SNIPPET_CHARS]


def _kind_of(tag: str, view: _FileView, names: dict[str, str]) -> str | None:
    """The element kind a recipe is filed under: the native tag, the framework component or the
    project component's name."""
    if tag in _RECIPE_TAGS or tag in _FRAMEWORK_TAGS:
        return tag
    if tag in view.locals:
        return names.get(view.locals[tag], tag)
    return None


@dataclass
class UiStructure:
    recipes: list[ElementRecipe]
    compositions: list[CompositionPattern]
    page_shell: PageShell | None
    element_usage: list[ElementUsage]
    call_sites: list[CallSite]
    ui_index: list[UiIndexEntry]


def measure_structure(
    files: Sequence[str],
    texts: dict[str, str],
    components: Sequence[ComponentUsage],
    component_paths: Sequence[str],
    is_page: Callable[[str], bool],
    resolve: Callable[[str, str], str | None],
) -> UiStructure:
    """Recipes, shell, compositions, raw-vs-component usage, call sites and the UI index."""
    names = {c.path: c.name for c in components}
    views: list[_FileView] = []
    for path in files:
        text = texts.get(path)
        if text is None or Path(path).suffix not in {".jsx", ".tsx", ".vue", ".svelte", ".astro"}:
            continue
        local, packages = imports_of(text, path, resolve)
        for name, target in local.items():
            names.setdefault(target, name)
        views.append(_FileView(path, text, scan(text), local, packages))

    recipe_counts: dict[str, Counter[tuple[str, ...]]] = defaultdict(Counter)
    recipe_written: dict[tuple[str, tuple[str, ...]], Counter[str]] = defaultdict(Counter)
    recipe_example: dict[tuple[str, tuple[str, ...]], str] = {}
    compositions: Counter[tuple[str, str]] = Counter()
    composition_example: dict[tuple[str, str], str] = {}
    raw_pages: Counter[str] = Counter()
    raw_components: Counter[str] = Counter()
    tag_uses: Counter[str] = Counter()  # component path / framework tag -> JSX uses
    sites: dict[str, list[CallSite]] = defaultdict(list)
    shells: dict[str, str] = {}
    containers: list[tuple[str, Element]] = []

    for view in views:
        page = is_page(view.path)
        elements = view.elements
        shell_index: int | None = None
        if page:
            shell_index = page_shell_index(view.text, elements)
            if shell_index is not None:
                shells[view.path] = elements[shell_index].tag
        for index, element in enumerate(elements):
            tag = element.tag
            kind = _kind_of(tag, view, names)
            used = view.locals.get(tag)
            if used:
                target = used
                tag_uses[target] += 1
                if target != view.path and len(sites[target]) < MAX_CALL_SITES_PER_COMPONENT * 3:
                    sites[target].append(
                        CallSite(
                            component=names.get(target, tag),
                            component_path=target,
                            path=view.path,
                            line=element.line,
                            snippet=_snippet(view, element),
                        )
                    )
            elif tag in _FRAMEWORK_TAGS:
                tag_uses[tag] += 1
            if tag in _RAW_CONTROLS:
                (raw_pages if page else raw_components)[tag] += 1
            if kind and element.classes:
                key = tuple(sorted(element.classes))
                recipe_counts[kind][key] += 1
                recipe_written[(kind, key)][element.class_string] += 1
                recipe_example.setdefault((kind, key), f"{view.path}:{element.line}")
            if element.children and kind:
                child = elements[element.children[0]]
                child_kind = _kind_of(child.tag, view, names)
                if child_kind and child_kind != kind:
                    pair = (kind, child_kind)
                    compositions[pair] += 1
                    composition_example.setdefault(pair, f"{view.path}:{element.line}")
            # the first styled container inside a page's shell: how page content is framed
            if (
                shell_index is not None
                and element.parent == shell_index
                and element.tag in ("div", "main", "section")
                and element.classes
                and index == elements[shell_index].children[0]
            ):
                containers.append((view.path, element))

    # page containers count only in pages wrapped in the shell most pages use
    dominant = Counter(shells.values()).most_common(1)[0][0] if shells else None
    for path, element in containers:
        if shells.get(path) != dominant:
            continue
        key = tuple(sorted(element.classes))
        recipe_counts["page-container"][key] += 1
        recipe_written[("page-container", key)][element.class_string] += 1
        recipe_example.setdefault(("page-container", key), f"{path}:{element.line}")

    recipes: list[ElementRecipe] = []
    by_volume = sorted(recipe_counts.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))
    for kind, counter in by_volume[:MAX_RECIPE_ELEMENTS]:
        for key, count in counter.most_common(MAX_RECIPES_PER_ELEMENT):
            written = recipe_written[(kind, key)].most_common(1)[0][0]
            recipes.append(
                ElementRecipe(
                    element=kind, classes=written, count=count, example=recipe_example[(kind, key)]
                )
            )

    patterns = [
        CompositionPattern(parent=p, child=c, count=n, example=composition_example[(p, c)])
        for (p, c), n in compositions.most_common(MAX_COMPOSITIONS)
    ]

    shell_model: PageShell | None = None
    if shells:
        counts = Counter(shells.values())
        top, n = counts.most_common(1)[0]
        path_of = {name: path for path, name in names.items()}
        shell_model = PageShell(
            shell=top,
            path=path_of.get(top),
            pages_with_shell=n,
            pages_total=len(shells),
            exceptions=[f"{p}: {s}" for p, s in sorted(shells.items()) if s != top][:10],
        )

    usage: list[ElementUsage] = []
    for raw, wanted in _RAW_CONTROLS.items():
        replacement_path: str | None = None
        replacement: str | None = None
        uses = 0
        for comp in components:
            if comp.name.lower() in wanted and tag_uses[comp.path] > uses:
                replacement_path, replacement, uses = comp.path, comp.name, tag_uses[comp.path]
        for framework in _FRAMEWORK_TAGS:
            if framework.lower() in wanted and tag_uses[framework] > uses:
                replacement_path, replacement, uses = None, framework, tag_uses[framework]
        if raw_pages[raw] or raw_components[raw] or replacement:
            usage.append(
                ElementUsage(
                    element=raw,
                    raw_in_pages=raw_pages[raw],
                    raw_in_components=raw_components[raw],
                    component=replacement,
                    component_path=replacement_path,
                    component_uses=uses,
                )
            )

    call_sites: list[CallSite] = []
    for comp in components:
        found = sites.get(comp.path, [])
        found.sort(key=lambda s: (not is_page(s.path), s.path, s.line))
        call_sites.extend(found[:MAX_CALL_SITES_PER_COMPONENT])

    entries: list[UiIndexEntry] = []
    shell_name = shell_model.shell if shell_model else None
    component_set = set(component_paths)
    for view in views:
        page = is_page(view.path)
        if not page and view.path not in component_set:
            continue
        name = names.get(view.path, "")
        kind = (
            "page"
            if page
            else ("layout" if name == shell_name or "layout" in view.path.lower() else "component")
        )
        entries.append(
            UiIndexEntry(
                path=view.path,
                kind=kind,  # type: ignore[arg-type]
                route=route_of(view.path) if page else None,
                headings=_headings(view.text),
                imports=sorted({names.get(t, posixpath.basename(t)) for t in view.locals.values()})[
                    :20
                ],
                shell=shells.get(view.path),
                chars=len(view.text),
                class_count=sum(len(e.classes) for e in view.elements),
            )
        )
    entries.sort(key=lambda e: ({"page": 0, "layout": 1, "component": 2}[e.kind], e.path))

    return UiStructure(
        recipes=recipes,
        compositions=patterns,
        page_shell=shell_model,
        element_usage=usage,
        call_sites=call_sites,
        ui_index=entries[:MAX_UI_INDEX],
    )


__all__ = ["UiStructure", "imports_of", "measure_structure", "route_of"]
