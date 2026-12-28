"""What the repository's UI code and style configuration show, measured without a model.

The profile used to say what a repository *contains*. A change also has to *look and read* like the
rest of it: the same colours and spacing, the same components for buttons and layouts, the same
file naming, imports and formatting. This module collects the evidence for that, deterministically
(no model, nothing executed, nothing outside the workspace):

* **Measured usage.** Which utility classes the UI actually uses, by kind (colour, typography,
  spacing, radius ...), how often each responsive prefix and interaction state appears, and which
  components exist, how many files import each one and which props they take. A token that is used
  everywhere is a rule; one used once is an accident.
* **Habits.** Indentation, quotes, semicolons, line length, file and export naming, as counted.
* **Configuration.** Formatter, linter and compiler settings, import aliases, UI dependencies.
* **Verbatim material.** The style configuration (tailwind config, global stylesheet, ...) and a few
  representative component and page files, so the model that writes the design-system summary, and
  the Engineer that must match it, see exactly what "written here" looks like.

Every text that leaves this module went through ``redact_secrets``; denied names (``.env``, keys,
credentials) and files outside the workspace are never read.
"""

from __future__ import annotations

import json
import posixpath
import re
import tomllib
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path

from gtaf_factory.agents.engineer.context.repo_loader import (
    _git_files,
    _inside,
    _walk_files,
    is_denied_name,
)
from gtaf_factory.agents.repo_profile.code_map import _TEST_RE
from gtaf_factory.agents.repo_profile.design_tokens import collect_defined_tokens
from gtaf_factory.agents.repo_profile.mobile_tokens import mobile_tokens
from gtaf_factory.agents.repo_profile.ui_structure import measure_structure
from gtaf_factory.factory_common.redaction import redact_secrets
from gtaf_factory.factory_common.ui_check.classes import (
    ARBITRARY,
    BREAKPOINTS,
    STATES,
    apply_tokens,
    arbitrary_family,
    class_tokens,
    split_variants,
    utility_family,
)
from gtaf_factory.factory_common.ui_check.tokens import lookup, token_index
from gtaf_factory.schemas.repo_profile import (
    MAX_VOCABULARY,
    CodeHabits,
    ComponentUsage,
    DefinedToken,
    SourceExcerpt,
    StyleFacts,
    UiIndexEntry,
    UtilityCount,
    UtilityFamily,
)

MAX_READ_BYTES = 200_000
MAX_UI_FILES = 400
MAX_COMPONENTS = 25
MAX_TOP_PER_FAMILY = 10
MAX_PROPS = 12
STYLE_SOURCE_MAX_CHARS = 6_000
STYLE_SOURCES_BUDGET_CHARS = 16_000
EXEMPLAR_MAX_CHARS = 4_000
EXEMPLARS_BUDGET_CHARS = 12_000
MAX_EXEMPLARS = 4
MAX_STYLESHEETS = 2

_UI_SUFFIXES = {".jsx", ".tsx", ".js", ".ts", ".mjs", ".vue", ".svelte", ".html", ".astro"}
_COMPONENT_SUFFIXES = {".jsx", ".tsx", ".vue", ".svelte", ".astro"}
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
_PAGE_DIRS = {"pages", "app", "routes", "views", "screens"}
_SKIPPED_DIRS = {
    "node_modules",
    "vendor",
    "dist",
    "build",
    "out",
    "coverage",
    "target",
    "public",
    "static",
    "migrations",
}
_STYLESHEET_SUFFIXES = {".css", ".scss", ".sass", ".less"}
_PREFERRED_STYLESHEETS = {
    "globals",
    "global",
    "index",
    "main",
    "app",
    "style",
    "styles",
    "theme",
    "variables",
    "tailwind",
}

#: Style and tooling configuration, in the order they are shown verbatim.
_TAILWIND_CONFIGS = (
    "tailwind.config.js",
    "tailwind.config.cjs",
    "tailwind.config.mjs",
    "tailwind.config.ts",
)
_COMPONENTS_JSON = ("components.json",)
_PRETTIER_CONFIGS = (
    ".prettierrc",
    ".prettierrc.json",
    ".prettierrc.js",
    ".prettierrc.cjs",
    "prettier.config.js",
    "prettier.config.cjs",
)
_ESLINT_CONFIGS = (
    ".eslintrc",
    ".eslintrc.json",
    ".eslintrc.js",
    ".eslintrc.cjs",
    "eslint.config.js",
    "eslint.config.mjs",
)
_OTHER_CONFIGS = (".editorconfig", "jsconfig.json", "tsconfig.json", ".stylelintrc")
_LISTED_ONLY_CONFIGS = (
    "postcss.config.js",
    "postcss.config.cjs",
    "postcss.config.mjs",
    "next.config.js",
    "next.config.mjs",
    "vite.config.js",
    "vite.config.ts",
)

_UI_DEPENDENCY = re.compile(
    r"^(tailwindcss|postcss|autoprefixer|sass|less|styled-components|@emotion/.+|@mui/.+|antd|"
    r"@chakra-ui/.+|bootstrap|react-bootstrap|@radix-ui/.+|@headlessui/.+|class-variance-authority|"
    r"clsx|classnames|tailwind-merge|tailwindcss-animate|lucide-react|react-icons|@heroicons/.+|"
    r"@fortawesome/.+|framer-motion|next|react|react-dom|vue|svelte|nuxt|@angular/core|astro|"
    r"@tailwindcss/.+|daisyui|shadcn.*|react-markdown|next-seo|prettier)$"
)

# ----- Tailwind utility classification (shared with the UI check) ------------------------------

_BREAKPOINTS = BREAKPOINTS
_STATES = STATES
_CONFIG_FILE = re.compile(r"(\.config\.(js|cjs|mjs|ts)$|^\.eslintrc|^\.prettierrc)")
_class_tokens = class_tokens
_split_variants = split_variants

# ----- import resolution and props ------------------------------------------------------------

_IMPORT = re.compile(
    r"""(?:\bfrom\s+|\bimport\s*\(\s*|\brequire\s*\(\s*|^\s*import\s+)["']([^"']+)["']""", re.M
)
_PROPS_DESTRUCTURED = re.compile(
    r"(?:const|let|function)\s+([A-Z]\w*)\s*(?:=\s*)?(?:\(\s*|\s*=\s*\(\s*)\{\s*([^}]*?)\s*\}"
)
_EXPORT_DEFAULT = re.compile(r"^\s*export\s+default\b", re.M)
_EXPORT_NAMED = re.compile(r"^\s*export\s+(?:const|function|class|let)\b", re.M)
_ARROW_COMPONENT = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?const\s+[A-Z]\w*\s*=\s*(?:\(|async)", re.M
)
_FUNCTION_COMPONENT = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+[A-Z]\w*\s*\(", re.M
)


# ----- reading --------------------------------------------------------------------------------


def _read(root: Path, relative: str, limit: int = MAX_READ_BYTES) -> str | None:
    """Text of a regular, non-denied file inside ``root``; None for anything else."""
    path = root / relative
    if is_denied_name(path.name):
        return None
    try:
        real = path.resolve()
        if not _inside(real, root) or not real.is_file() or real.stat().st_size > limit:
            return None
        return real.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _all_files(root: Path) -> list[str]:
    return _git_files(root) or _walk_files(root)


def _skipped(parts: Sequence[str]) -> bool:
    return any(p in _SKIPPED_DIRS or p.startswith(".") for p in parts[:-1])


def ui_files(root: Path, names: Iterable[str]) -> list[str]:
    """Hand-written UI source files (tests, generated and vendored code left out), shallow first."""
    found = []
    for name in names:
        parts = name.split("/")
        base = parts[-1]
        if _skipped(parts) or is_denied_name(base):
            continue
        if Path(name).suffix not in _UI_SUFFIXES or base.endswith((".min.js", ".d.ts")):
            continue
        if _CONFIG_FILE.search(base):  # tailwind.config.js, next.config.mjs, .eslintrc.js: tooling
            continue
        if _TEST_RE.search(name):
            continue
        found.append(name)
    found.sort(key=lambda n: (n.count("/"), n))
    return found[:MAX_UI_FILES]


def _excerpt(root: Path, relative: str, max_chars: int) -> SourceExcerpt | None:
    text = _read(root, relative)
    if text is None or not text.strip():
        return None
    text = redact_secrets(text.replace("\r\n", "\n"))
    return SourceExcerpt(path=relative, text=text[:max_chars], truncated=len(text) > max_chars)


# ----- classes --------------------------------------------------------------------------------


def _class_usage(
    token_lists: Iterable[list[str]], tailwind: bool
) -> tuple[list[UtilityFamily], list[UtilityCount], list[UtilityCount]]:
    families: dict[str, Counter[str]] = {}
    breakpoints: Counter[str] = Counter()
    states: Counter[str] = Counter()
    for tokens in token_lists:
        for token in tokens:
            variants, utility = _split_variants(token)
            if not utility:
                continue
            for variant in variants:
                if variant in _BREAKPOINTS:
                    breakpoints[variant] += 1
                elif variant in _STATES:
                    states[variant] += 1
            family = utility_family(utility) if tailwind else "classes"
            families.setdefault(family, Counter())[utility] += 1
    ordered = sorted(families.items(), key=lambda item: (-sum(item[1].values()), item[0]))
    usage = [
        UtilityFamily(
            family=name,
            top=[
                UtilityCount(name=u, count=c)
                for u, c in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[
                    :MAX_TOP_PER_FAMILY
                ]
            ],
        )
        for name, counter in ordered
    ]

    def counts(counter: Counter[str]) -> list[UtilityCount]:
        return [UtilityCount(name=n, count=c) for n, c in sorted(counter.items())]

    return usage, counts(breakpoints), counts(states)


# ----- components -----------------------------------------------------------------------------


def _stem(path: str) -> str:
    return Path(path).stem


def _is_component_file(path: str) -> bool:
    parts = path.split("/")
    if Path(path).suffix not in _COMPONENT_SUFFIXES:
        return False
    in_components_dir = any(p in _COMPONENT_DIRS for p in parts[:-1])
    pascal = _stem(path)[:1].isupper()
    in_page_dir = any(p in _PAGE_DIRS for p in parts[:-1])
    return (in_components_dir or pascal) and not (in_page_dir and not in_components_dir)


def _props(text: str, stem: str) -> list[str]:
    """Best-effort: the destructured props of the component declared in the file."""
    matches = _PROPS_DESTRUCTURED.findall(text)
    if not matches:
        return []
    wanted = re.sub(r"[-_]", "", stem).lower()
    chosen = next((m for m in matches if m[0].lower() == wanted), matches[0])
    props: list[str] = []
    for part in chosen[1].split(","):
        name = part.strip().split("=")[0].split(":")[0].strip()
        if re.fullmatch(r"(\.\.\.)?[A-Za-z_]\w*", name):
            props.append(name)
    return props[:MAX_PROPS]


def _component_name(path: str, text: str) -> str:
    stem = _stem(path)
    wanted = re.sub(r"[-_]", "", stem).lower()
    for match in re.finditer(r"(?:const|function|class)\s+([A-Z]\w*)", text):
        if match.group(1).lower() == wanted:
            return match.group(1)
    if stem[:1].isupper():
        return stem
    return "".join(part.capitalize() for part in re.split(r"[-_.]", stem) if part)


def _resolve(specifier: str, importer: str, candidates: dict[str, str]) -> str | None:
    """The component a specifier points at, by path without extension (aliases and relative)."""
    if specifier.startswith("."):
        target = posixpath.normpath(posixpath.join(posixpath.dirname(importer), specifier))
    else:
        target = re.sub(r"^(@|~|#)/", "", specifier).lstrip("/")
        if target == specifier and not specifier.startswith(("src/", "components/")):
            return None  # a package from node_modules
    target = re.sub(r"\.(jsx|tsx|js|ts|vue|svelte|astro)$", "", target)
    for bare, path in candidates.items():
        if bare == target or bare == f"{target}/index" or bare.endswith("/" + target):
            return path
    return None


def _components(
    root: Path, files: Sequence[str], texts: dict[str, str]
) -> tuple[list[ComponentUsage], dict[str, int]]:
    component_paths = [f for f in files if _is_component_file(f)]
    candidates = {re.sub(r"\.[a-z]+$", "", p): p for p in component_paths}
    imported: Counter[str] = Counter()
    for importer, text in texts.items():
        seen: set[str] = set()
        for match in _IMPORT.finditer(text):
            target = _resolve(match.group(1), importer, candidates)
            if target and target != importer and target not in seen:
                seen.add(target)
                imported[target] += 1
    usage = [
        ComponentUsage(
            path=path,
            name=_component_name(path, texts.get(path, "")),
            imported_by=imported[path],
            props=_props(texts.get(path, ""), _stem(path)),
        )
        for path in component_paths
    ]
    usage.sort(key=lambda c: (-c.imported_by, c.path))
    return usage[:MAX_COMPONENTS], dict(imported)


# ----- habits ---------------------------------------------------------------------------------


def _case(stem: str) -> str:
    if "-" in stem and stem == stem.lower():
        return "kebab-case"
    if "_" in stem:
        return "snake_case" if stem == stem.lower() else "mixed_Snake"
    if stem[:1].isupper():
        return "PascalCase"
    if any(ch.isupper() for ch in stem):
        return "camelCase"
    return "lowercase"


def _naming(files: Sequence[str], texts: dict[str, str], components: Sequence[str]) -> list[str]:
    lines: list[str] = []

    def describe(label: str, paths: Sequence[str]) -> None:
        if not paths:
            return
        counts = Counter(_case(_stem(p)) for p in paths)
        # A single lowercase word (button, layout) fits kebab-, snake- and camelCase alike.
        single = counts.pop("lowercase", 0)
        if counts:
            style, n = counts.most_common(1)[0]
            if style in ("kebab-case", "snake_case", "camelCase"):
                n += single
        else:
            style, n = "lowercase", single
        example = next((p for p in paths if _case(_stem(p)) == style), paths[0])
        rest = len(paths) - n
        tail = f", {rest} other" if rest else ""
        lines.append(f"{label}: {style} in {n} of {len(paths)} files{tail} (e.g. {example})")

    describe("UI component files", components)
    others = [
        f
        for f in files
        if f not in components and not any(p in _PAGE_DIRS for p in f.split("/")[:-1])
    ]
    describe("other source files", others)

    component_texts = [texts[c] for c in components if c in texts]
    if component_texts:
        default = sum(1 for t in component_texts if _EXPORT_DEFAULT.search(t))
        named = sum(1 for t in component_texts if _EXPORT_NAMED.search(t))
        lines.append(
            f"component exports: default export in {default} of {len(component_texts)} files, "
            f"named export in {named}"
        )
        arrow = sum(len(_ARROW_COMPONENT.findall(t)) for t in component_texts)
        func = sum(len(_FUNCTION_COMPONENT.findall(t)) for t in component_texts)
        if arrow or func:
            lines.append(
                f"component declarations: arrow function {arrow}, function declaration {func}"
            )
    return lines


def _formatting(texts: Iterable[str]) -> tuple[list[str], CodeHabits]:
    indents: Counter[str] = Counter()
    quotes: Counter[str] = Counter()
    semis = {"with": 0, "without": 0}
    lengths: list[int] = []
    for text in texts:
        previous = 0
        for line in text.splitlines():
            stripped = line.lstrip(" \t")
            if not stripped:
                continue
            lengths.append(len(line.rstrip()))
            lead = line[: len(line) - len(stripped)]
            if lead.startswith("\t"):
                indents["tab"] += 1
            elif lead:
                step = len(lead) - previous
                if 0 < step <= 8:
                    indents[f"{step} spaces"] += 1
            previous = len(lead) if not lead.startswith("\t") else previous
            if stripped.startswith("import ") and " from " in stripped:
                module = stripped.rsplit(" from ", 1)[1]
                if module[:1] in "'\"":
                    quotes["single" if module[0] == "'" else "double"] += 1
                semis["with" if stripped.rstrip().endswith(";") else "without"] += 1
    lines: list[str] = []
    habits = CodeHabits()
    if indents:
        unit, n = indents.most_common(1)[0]
        lines.append(f"indentation: {unit} (most common step, {n} lines)")
        habits.indent = unit
    if sum(quotes.values()) >= 3:
        unit, n = quotes.most_common(1)[0]
        lines.append(f"string quotes in imports: {unit} ({n} of {sum(quotes.values())})")
        habits.quotes = unit  # type: ignore[assignment]
        habits.quotes_share = round(n / sum(quotes.values()), 3)
    if sum(semis.values()) >= 3:
        style = "always" if semis["without"] == 0 else "never" if semis["with"] == 0 else "mixed"
        lines.append(f"semicolons on imports: {style}")
        total = semis["with"] + semis["without"]
        if semis["with"] >= semis["without"]:
            habits.semicolons, habits.semicolons_share = "always", round(semis["with"] / total, 3)
        else:
            habits.semicolons, habits.semicolons_share = "never", round(semis["without"] / total, 3)
    if lengths:
        lengths.sort()
        lines.append(
            f"longest lines: 95th percentile {lengths[int(0.95 * (len(lengths) - 1))]} chars"
        )
    return lines, habits


# ----- configuration --------------------------------------------------------------------------


def _json_loose(text: str) -> object:
    """JSON, or JSON with ``//`` comments and trailing commas (tsconfig style); None if neither."""
    for candidate in (
        text,
        re.sub(r",(\s*[}\]])", r"\1", re.sub(r"^\s*//.*$", "", text, flags=re.M)),
    ):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    return None


def _scalars(data: object, keys: Sequence[str] | None = None) -> str:
    if not isinstance(data, dict):
        return ""
    items = [
        f"{k}={json.dumps(v) if isinstance(v, bool) else v}"
        for k, v in data.items()
        if isinstance(v, (str, int, float, bool)) and (keys is None or k in keys)
    ]
    return ", ".join(items[:12])


def _tool_settings(root: Path, present: set[str]) -> tuple[list[str], list[str]]:
    """``(settings, import_aliases)`` read from the formatter, linter and compiler config."""
    settings: list[str] = []
    aliases: list[str] = []

    package = _read(root, "package.json")
    package_data = _json_loose(package) if package else None

    prettier = next((n for n in _PRETTIER_CONFIGS if n in present), None)
    if prettier in (".prettierrc", ".prettierrc.json"):
        text = _read(root, prettier)
        data = _json_loose(text) if text else None
        line = _scalars(data)
        if line:
            settings.append(f"prettier ({prettier}): {line}")
    elif prettier:
        settings.append(f"prettier is configured in {prettier} (JavaScript, not parsed)")
    elif isinstance(package_data, dict) and isinstance(package_data.get("prettier"), dict):
        settings.append(f"prettier (package.json): {_scalars(package_data['prettier'])}")

    eslint = next((n for n in _ESLINT_CONFIGS if n in present), None)
    if eslint in (".eslintrc", ".eslintrc.json"):
        text = _read(root, eslint)
        data = _json_loose(text) if text else None
        if isinstance(data, dict):
            extends = data.get("extends")
            extends = [extends] if isinstance(extends, str) else extends
            rules = data.get("rules")
            overrides = len(rules) if isinstance(rules, dict) else 0
            settings.append(
                f"eslint ({eslint}): extends {', '.join(map(str, extends or [])) or 'nothing'}; "
                f"{overrides} rule overrides"
            )
    elif eslint:
        settings.append(f"eslint is configured in {eslint} (JavaScript, not parsed)")

    if ".editorconfig" in present:
        text = _read(root, ".editorconfig") or ""
        wanted = {
            "indent_style",
            "indent_size",
            "max_line_length",
            "end_of_line",
            "insert_final_newline",
            "charset",
        }
        found = [
            f"{k.strip()}={v.strip()}"
            for k, _, v in (ln.partition("=") for ln in text.splitlines() if "=" in ln)
            if k.strip() in wanted
        ]
        if found:
            settings.append("editorconfig: " + ", ".join(dict.fromkeys(found)))

    for name in ("jsconfig.json", "tsconfig.json"):
        if name not in present:
            continue
        text = _read(root, name)
        data = _json_loose(text) if text else None
        options = data.get("compilerOptions") if isinstance(data, dict) else None
        if not isinstance(options, dict):
            continue
        line = _scalars(options, ("strict", "target", "jsx", "baseUrl", "module"))
        if line:
            settings.append(f"{name}: {line}")
        paths = options.get("paths")
        if isinstance(paths, dict):
            for alias, targets in paths.items():
                if isinstance(targets, list) and targets:
                    aliases.append(f"{alias} -> {targets[0]}")

    components = _read(root, "components.json")
    if components:
        data = _json_loose(components)
        if isinstance(data, dict):
            tail = _scalars(data, ("style", "rsc", "tsx"))
            tw = data.get("tailwind") if isinstance(data.get("tailwind"), dict) else {}
            base = tw.get("baseColor") if isinstance(tw, dict) else None
            als = data.get("aliases") if isinstance(data.get("aliases"), dict) else {}
            settings.append(
                "components.json (shadcn/ui): "
                + ", ".join(
                    x
                    for x in (
                        tail,
                        f"baseColor={base}" if base else "",
                        f"aliases={_scalars(als)}" if als else "",
                    )
                    if x
                )
            )

    pyproject = _read(root, "pyproject.toml")
    if pyproject:
        try:
            tools = tomllib.loads(pyproject).get("tool", {})
        except tomllib.TOMLDecodeError:
            tools = {}
        for tool in ("ruff", "black", "isort", "mypy"):
            section = tools.get(tool) if isinstance(tools, dict) else None
            if isinstance(section, dict):
                line = _scalars(section, ("line-length", "line_length", "target-version", "strict"))
                lint = section.get("lint")
                if isinstance(lint, dict) and isinstance(lint.get("select"), list):
                    line = (line + ", " if line else "") + f"select={lint['select']}"
                settings.append(f"{tool} (pyproject.toml): {line or 'configured'}")
    return settings, aliases


def _ui_dependencies(root: Path) -> list[str]:
    text = _read(root, "package.json")
    data = _json_loose(text) if text else None
    if not isinstance(data, dict):
        return []
    names: list[str] = []
    for key in ("dependencies", "devDependencies"):
        section = data.get(key)
        if isinstance(section, dict):
            names += [n for n in section if _UI_DEPENDENCY.match(n)]
    return list(dict.fromkeys(names))[:30]


def _stylesheets(names: Iterable[str]) -> list[str]:
    sheets = [
        n
        for n in names
        if Path(n).suffix in _STYLESHEET_SUFFIXES
        and not _skipped(n.split("/"))
        and not is_denied_name(Path(n).name)
        and not n.endswith(".min.css")
    ]
    sheets.sort(key=lambda n: (_stem(n).lower() not in _PREFERRED_STYLESHEETS, n.count("/"), n))
    return sheets[:MAX_STYLESHEETS]


# ----- exemplars ------------------------------------------------------------------------------


_PRIMITIVES = {"button", "link", "card", "input", "badge", "modal", "dialog", "heading", "text"}


def _pick_exemplars(
    components: Sequence[ComponentUsage], files: Sequence[str], texts: dict[str, str]
) -> list[str]:
    """The files that best show how a styled component and a page are written here.

    Only files that actually carry styling (a few class names) qualify: a component that renders
    no markup of its own says nothing about how this product looks.
    """
    picked: list[str] = []

    def add(path: str | None) -> None:
        if path and path not in picked and len(picked) < MAX_EXEMPLARS:
            picked.append(path)

    def styled(path: str) -> int:
        return len(_class_tokens(texts.get(path, "")))

    def fits(path: str) -> bool:
        return 120 <= len(texts.get(path, "")) <= 6_000 and styled(path) >= 3

    ranked = sorted(
        (c for c in components if fits(c.path)),
        key=lambda c: (-c.imported_by, -styled(c.path), c.path),
    )
    add(ranked[0].path if ranked else None)
    add(next((c.path for c in ranked if _stem(c.path).lower() in _PRIMITIVES), None))
    pages = [
        f
        for f in files
        if any(p in _PAGE_DIRS for p in f.split("/")[:-1])
        and Path(f).suffix in _COMPONENT_SUFFIXES
        and f in texts
        and len(texts[f].splitlines()) >= 8
        and styled(f) >= 3
        and len(texts[f]) <= 6_000
    ]
    pages.sort(key=lambda f: (len(texts[f]), f))
    add(pages[0] if pages else None)
    for c in ranked:
        add(c.path)
    return picked


# ----- v4: vocabulary, tokens in use, design documents -----------------------------------------

#: Design documents a person wrote, in the order they are shown (they outrank generated text).
DESIGN_DOC_NAMES = (
    ".product-factory/design-guide.md",
    ".product-factory/design-system.json",
    "DESIGN.md",
    "design.md",
    "STYLEGUIDE.md",
    "STYLE_GUIDE.md",
    "docs/DESIGN.md",
    "docs/design.md",
    "docs/design-system.md",
    "docs/style-guide.md",
)
DESIGN_DOC_MAX_CHARS = 8_000
UI_SOURCE_MAX_CHARS = 12_000
UI_SOURCES_BUDGET_CHARS = 160_000
DESIGN_DOCS_BUDGET_CHARS = 12_000
_LITERAL_COLOR = re.compile(r"""(?<![\w&])#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?)\(\s*\d""")
_INLINE_STYLE = re.compile(r"""\bstyle\s*=\s*[{"']""")


def _vocabulary(
    token_lists: Iterable[list[str]],
) -> tuple[Counter[str], Counter[str], Counter[str]]:
    """``(utilities, variants, arbitrary values per kind)`` over every class written."""
    utilities: Counter[str] = Counter()
    variants: Counter[str] = Counter()
    arbitrary: Counter[str] = Counter()
    for tokens in token_lists:
        for token in tokens:
            found, utility = _split_variants(token)
            if not utility:
                continue
            utilities[utility] += 1
            for variant in found:
                variants[variant] += 1
            if ARBITRARY.search(utility):
                arbitrary[arbitrary_family(utility)] += 1
    return utilities, variants, arbitrary


def _counted(counter: Counter[str], limit: int | None = None) -> list[UtilityCount]:
    ordered = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    return [UtilityCount(name=n, count=c) for n, c in ordered[:limit]]


def _with_use_counts(tokens: list[DefinedToken], utilities: Counter[str]) -> list[DefinedToken]:
    index = token_index(t.model_dump() for t in tokens)
    used: Counter[tuple[str, str]] = Counter()
    for utility, count in utilities.items():
        ref, token = lookup(utility, index)
        if ref is not None and token is not None:
            used[(str(token["theme_key"]), str(token["name"]))] += count
    return [t.model_copy(update={"used": used[(t.theme_key, t.name)]}) for t in tokens]


def _design_docs(root: Path, names: Iterable[str]) -> list[SourceExcerpt]:
    present = set(names)
    docs: list[SourceExcerpt] = []
    remaining = DESIGN_DOCS_BUDGET_CHARS
    for name in DESIGN_DOC_NAMES:
        if name not in present or remaining < 300:
            continue
        excerpt = _excerpt(root, name, min(DESIGN_DOC_MAX_CHARS, remaining))
        if excerpt is not None:
            docs.append(excerpt)
            remaining -= len(excerpt.text)
    return docs


#: Framework entry files that live among the pages but are not pages (no route, no shell).
_NOT_PAGES = re.compile(
    r"(^|/)(_app|_document|_error|layout|template|loading|error|head)\.[jt]sx?$"
)


def _is_page(path: str) -> bool:
    return (
        any(p in _PAGE_DIRS for p in path.split("/")[:-1])
        and not _is_component_file(path)
        and not _NOT_PAGES.search(path)
        and "/api/" not in f"/{path}"
    )


def _ui_sources(root: Path, index: Sequence[UiIndexEntry]) -> list[SourceExcerpt]:
    """Pages, layouts and components verbatim (smallest first within each kind), to a budget."""
    sources: list[SourceExcerpt] = []
    remaining = UI_SOURCES_BUDGET_CHARS
    order = {"page": 0, "layout": 1, "component": 2}
    for entry in sorted(index, key=lambda e: (order[e.kind], e.chars, e.path)):
        if remaining < 500:
            break
        excerpt = _excerpt(root, entry.path, min(UI_SOURCE_MAX_CHARS, remaining))
        if excerpt is not None:
            sources.append(excerpt)
            remaining -= len(excerpt.text)
    sources.sort(key=lambda e: e.path)
    return sources


def _all_stylesheets(names: Iterable[str]) -> list[str]:
    return [
        n
        for n in names
        if Path(n).suffix in _STYLESHEET_SUFFIXES
        and not _skipped(n.split("/"))
        and not is_denied_name(Path(n).name)
        and not n.endswith(".min.css")
    ]


# ----- entry point ----------------------------------------------------------------------------


def collect_style_facts(root: Path) -> StyleFacts:
    """Everything ``StyleFacts`` holds, for the repository checked out at ``root``."""
    root = root.resolve()
    names = _all_files(root)
    present = {n for n in names if "/" not in n}
    files = ui_files(root, names)
    texts = {f: t for f in files if (t := _read(root, f)) is not None}

    dependencies = _ui_dependencies(root)
    tailwind_config = next((n for n in _TAILWIND_CONFIGS if n in present), None)
    uses_tailwind = bool(tailwind_config) or "tailwindcss" in dependencies

    components, _ = _components(root, files, texts)
    component_paths = [c.path for c in components] or [f for f in files if _is_component_file(f)]
    all_component_paths = [f for f in files if _is_component_file(f)]
    token_lists = [_class_tokens(t) for t in texts.values()]
    usage, breakpoints, states = _class_usage(token_lists, uses_tailwind)
    settings, aliases = _tool_settings(root, present)

    all_sheets = _all_stylesheets(names)
    sheet_texts = [t for n in all_sheets[:30] if (t := _read(root, n)) is not None]
    vocabulary, variants, arbitrary = _vocabulary(
        [*token_lists, *(apply_tokens(t) for t in sheet_texts)]
    )
    tailwind_config = next((n for n in _TAILWIND_CONFIGS if n in present), None)
    defined = _with_use_counts(
        collect_defined_tokens(root, tailwind_config, all_sheets, _read), vocabulary
    )
    # A Flutter, Android or Compose app keeps its colours, spacing and shapes in Dart, XML and
    # Kotlin, not in a stylesheet.
    defined = [*defined, *mobile_tokens(root, names, _read)]
    candidates = {re.sub(r"\.[a-z]+$", "", p): p for p in all_component_paths}
    structure = measure_structure(
        files,
        texts,
        components,
        all_component_paths,
        is_page=_is_page,
        resolve=lambda spec, importer: _resolve(spec, importer, candidates),
    )
    ui_texts = list(texts.values())

    sample = [texts[f] for f in files[:80] if f in texts]
    if not sample:
        sample = [
            t
            for n in names
            if n.endswith(".py") and not _skipped(n.split("/")) and (t := _read(root, n))
        ][:80]
    formatting, habits = _formatting(sample)

    sheets = _stylesheets(names)
    config_files = [
        n
        for n in (
            *_TAILWIND_CONFIGS,
            *_COMPONENTS_JSON,
            *_PRETTIER_CONFIGS,
            *_ESLINT_CONFIGS,
            *_OTHER_CONFIGS,
            *_LISTED_ONLY_CONFIGS,
        )
        if n in present
    ] + sheets

    sources: list[SourceExcerpt] = []
    remaining = STYLE_SOURCES_BUDGET_CHARS
    verbatim = [
        *[n for n in _TAILWIND_CONFIGS if n in present],
        *[n for n in _COMPONENTS_JSON if n in present],
        *sheets,
        *[n for n in _PRETTIER_CONFIGS if n in present][:1],
        *[n for n in _ESLINT_CONFIGS if n in present][:1],
        *[n for n in (".editorconfig", "jsconfig.json", "tsconfig.json") if n in present],
    ]
    for name in verbatim:
        if remaining < 300:
            break
        excerpt = _excerpt(root, name, min(STYLE_SOURCE_MAX_CHARS, remaining))
        if excerpt is not None:
            sources.append(excerpt)
            remaining -= len(excerpt.text)

    exemplars: list[SourceExcerpt] = []
    remaining = EXEMPLARS_BUDGET_CHARS
    for name in _pick_exemplars(components, files, texts):
        if remaining < 300:
            break
        excerpt = _excerpt(root, name, min(EXEMPLAR_MAX_CHARS, remaining))
        if excerpt is not None:
            exemplars.append(excerpt)
            remaining -= len(excerpt.text)

    return StyleFacts(
        uses_tailwind=uses_tailwind,
        ui_dependencies=dependencies,
        ui_files_scanned=len(texts),
        config_files=config_files,
        tool_settings=[redact_secrets(s) for s in settings],
        import_aliases=aliases[:12],
        formatting=formatting,
        naming=_naming(files, texts, all_component_paths or component_paths),
        class_usage=usage,
        breakpoints=breakpoints,
        states=states,
        components=components,
        style_sources=sources,
        exemplars=exemplars,
        defined_tokens=defined,
        class_vocabulary=_counted(vocabulary, MAX_VOCABULARY),
        variants=_counted(variants),
        arbitrary_values=_counted(arbitrary),
        literal_colors=sum(len(_LITERAL_COLOR.findall(t)) for t in ui_texts),
        inline_styles=sum(len(_INLINE_STYLE.findall(t)) for t in ui_texts),
        recipes=structure.recipes,
        compositions=structure.compositions,
        page_shell=structure.page_shell,
        element_usage=structure.element_usage,
        call_sites=structure.call_sites,
        ui_index=structure.ui_index,
        design_docs=_design_docs(root, names),
        habits=habits,
        ui_sources=_ui_sources(root, structure.ui_index),
    )


__all__ = ["collect_style_facts", "ui_files", "utility_family"]
