"""What the source code itself settles, read without running anything.

Docs alone do not say that a session id is an ``int`` or that ``done`` exits with 1 on an unknown
id; the code does. This module gives the Repo Profile Agent three deterministic inputs on top of
the README-level material:

* ``outline``: the top-level symbols of every source file (Python through ``ast``, other languages
  through conservative patterns): classes with their annotated fields, function signatures, CLI
  sub-commands and HTTP routes. Cheap, complete and never executed.
* ``key_sources``: the full text of a few files most likely to define the domain and the
  interfaces (models, schemas, entry points, CLI, routes), within a character budget.
* ``declared_validation_commands``: the commands the repository says must pass, from its instruction
  files (AGENTS.md, CONTRIBUTING, README) and its CI configuration, in that order.

Every text that leaves this module went through ``redact_secrets``; denied names (``.env``, keys,
credentials) and files outside the workspace are never read.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml

from gtaf_factory.agents.engineer.context.models import InstructionFile
from gtaf_factory.agents.engineer.context.repo_loader import (
    _git_files,
    _inside,
    _walk_files,
    is_denied_name,
)
from gtaf_factory.factory_common.redaction import default_redactor, redact_secrets
from gtaf_factory.policy_engine.commands import CommandStringError, parse_command_string
from gtaf_factory.schemas.repo_profile import (
    MAX_OUTLINE_FILES,
    MAX_SYMBOLS_PER_FILE,
    CommandHint,
    OutlineEntry,
)

MAX_SOURCE_BYTES = 200_000
KEY_SOURCES_BUDGET_CHARS = 40_000
KEY_SOURCE_MAX_CHARS = 9_000
MAX_KEY_SOURCES = 8
MAX_VALIDATION_COMMANDS = 12

_SOURCE_SUFFIXES = {
    ".py": "python",
    ".js": "js",
    ".mjs": "js",
    ".cjs": "js",
    ".jsx": "js",
    ".ts": "js",
    ".tsx": "js",
    ".go": "go",
    ".java": "jvm",
    ".kt": "jvm",
    ".cs": "jvm",
    ".rb": "ruby",
    ".php": "php",
    ".rs": "rust",
    ".dart": "dart",
}
_SKIPPED_PARTS = {
    "node_modules",
    "vendor",
    "dist",
    "build",
    "target",
    ".venv",
    "venv",
    "migrations",
}
_TEST_RE = re.compile(r"(?i)(^|/)(tests?|__tests__|spec)(/|$)|(_test|\.test|\.spec|^test_)")
_KEY_NAME_RE = re.compile(
    r"(?i)(^|[/_.-])(models?|entit(y|ies)|schemas?|types?|domain|store|storage|repository|"
    r"repositories|cli|main|app|routes?|router|web|api|server|views?|controllers?|handlers?|"
    r"index|__main__|commands?)(\.[a-z]+)$"
)

# Commands worth running as checks: a known tool at the start of the line.
_TOOL_RE = re.compile(
    r"^(?:python3?\s+-m\s+)?(pytest|ruff|mypy|black|flake8|pylint|tox|nox|npm|npx|pnpm|yarn|"
    r"node|tsc|eslint|prettier|jest|vitest|go|cargo|mvn|gradle|\./gradlew|make|dotnet|bundle|"
    r"rake|rspec|phpunit|composer|mix|flutter|dart|python3?)\b"
)
_INSTALL_RE = re.compile(
    r"(?i)\b(pip3?\s+install|npm\s+(ci|install|i)\b|yarn\s+install|pnpm\s+install|"
    r"apt(-get)?\s|apk\s|brew\s|go\s+mod\s+download|bundle\s+install|composer\s+install|"
    r"curl\s|wget\s|docker\s|sudo\s|(flutter|dart)\s+pub\s|"
    r"flutter\s+(create|doctor|upgrade|precache|clean|config)\b)"
)
#: Flutter commands that need a device, an emulator or a platform SDK (Android, Xcode). The
#: sandbox has none, so a check list must not ask for them.
_NEEDS_DEVICE_RE = re.compile(
    r"(?i)\bflutter\s+(build|run|install|attach|drive|emulators|devices)\b"
)
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$")
_CHECK_HEADING_RE = re.compile(
    r"(?i)(validat|check|test|lint|ci\b|quality|before (you )?(commit|push)|verify|\bcommands?\b)"
)
_INLINE_CODE_RE = re.compile(r"`([^`\n]{2,200})`")


# ----- the source outline ---------------------------------------------------------------------


def source_files(root: Path) -> list[str]:
    """Source files (tracked, or walked when git is unavailable), tests last, denied names out."""
    names = _git_files(root) or _walk_files(root)
    found: list[str] = []
    for name in names:
        parts = name.split("/")
        if any(p in _SKIPPED_PARTS or p.startswith(".") for p in parts[:-1]):
            continue
        if is_denied_name(parts[-1]) or Path(name).suffix not in _SOURCE_SUFFIXES:
            continue
        found.append(name)
    # Domain and entry-point files first, then shallow before deep, tests last.
    return sorted(
        found,
        key=lambda n: (bool(_TEST_RE.search(n)), not _KEY_NAME_RE.search(n), n.count("/"), n),
    )


def _read(root: Path, relative: str) -> str | None:
    path = root / relative
    try:
        real = path.resolve()
        if not _inside(real, root.resolve()) or not real.is_file():
            return None
        if real.stat().st_size > MAX_SOURCE_BYTES:
            return None
        return real.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _unparse(node: ast.AST | None) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:  # noqa: BLE001 - an exotic annotation is simply left out
        return ""


def _signature(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = []
    for arg in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]:
        if arg.arg in ("self", "cls"):
            continue
        hint = _unparse(arg.annotation)
        args.append(f"{arg.arg}: {hint}" if hint else arg.arg)
    returns = _unparse(fn.returns)
    prefix = "async def" if isinstance(fn, ast.AsyncFunctionDef) else "def"
    return f"{prefix} {fn.name}({', '.join(args)})" + (f" -> {returns}" if returns else "")


def _python_symbols(text: str) -> list[str]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    symbols: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            fields = [
                f"{item.target.id}: {_unparse(item.annotation)}"
                for item in node.body
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
            ]
            bases = [_unparse(b) for b in node.bases]
            head = f"class {node.name}" + (f"({', '.join(bases)})" if bases else "")
            symbols.append(head + (f" {{{', '.join(fields[:12])}}}" if fields else ""))
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and not (
                    item.name.startswith("_") and item.name != "__init__"
                ):
                    method = _signature(item).split("def ", 1)[1]
                    symbols.append(f"{node.name}.{method}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            routes = _route_decorators(node)
            if not node.name.startswith("_") or routes:
                symbols.append(_signature(node))
            symbols += routes
    symbols += _python_cli_commands(tree)
    return symbols


def _route_decorators(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    routes = []
    for deco in fn.decorator_list:
        if (
            isinstance(deco, ast.Call)
            and isinstance(deco.func, ast.Attribute)
            and deco.func.attr in {"get", "post", "put", "patch", "delete", "route"}
            and deco.args
            and isinstance(deco.args[0], ast.Constant)
            and isinstance(deco.args[0].value, str)
        ):
            routes.append(f"route {deco.func.attr.upper()} {deco.args[0].value} -> {fn.name}")
    return routes


def _python_cli_commands(tree: ast.AST) -> list[str]:
    """argparse ``add_parser("x")`` and click/typer ``@x.command("y")`` sub-commands."""
    found: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"add_parser", "command"}
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            found.append(f"cli command: {node.args[0].value}")
    return list(dict.fromkeys(found))


_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "js": (
        re.compile(
            r"^\s*export\s+(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+\s*\([^)]*\))", re.M
        ),
        re.compile(r"^\s*export\s+(?:default\s+)?(?:abstract\s+)?class\s+(\w+)", re.M),
        re.compile(r"^\s*export\s+(?:const|let)\s+(\w+)", re.M),
        re.compile(r"^\s*export\s+(?:interface|type|enum)\s+(\w+[^={]*)", re.M),
        re.compile(r"^\s*(?:async\s+)?function\s+(\w+\s*\([^)]*\))", re.M),
        re.compile(r"^\s*class\s+(\w+)", re.M),
        re.compile(
            r"\b(?:app|router|server)\.(get|post|put|patch|delete)\(\s*['\"`]([^'\"`]+)", re.M
        ),
    ),
    "go": (
        re.compile(r"^func\s+(?:\([^)]*\)\s*)?(\w+\([^)]*\)[^{]*)", re.M),
        re.compile(r"^type\s+(\w+\s+(?:struct|interface))", re.M),
    ),
    "jvm": (
        re.compile(
            r"^\s*(?:public\s+)?(?:abstract\s+|data\s+|sealed\s+)?(?:class|interface|record|enum)\s+(\w+[^{]*)",
            re.M,
        ),
        re.compile(
            r"@(Get|Post|Put|Patch|Delete|Request)Mapping\(\s*(?:value\s*=\s*)?\"([^\"]+)", re.M
        ),
        re.compile(r"^\s*public\s+(?:static\s+)?[\w<>\[\],\s]+\s+(\w+\([^)]*\))", re.M),
    ),
    "ruby": (re.compile(r"^\s*(?:class|module|def)\s+([\w.:?!]+(?:\([^)]*\))?)", re.M),),
    "php": (
        re.compile(
            r"^\s*(?:final\s+|abstract\s+)?(?:class|interface|function)\s+(\w+(?:\([^)]*\))?)", re.M
        ),
    ),
    "rust": (re.compile(r"^\s*pub\s+(?:fn|struct|enum|trait)\s+(\w+[^{;]*)", re.M),),
    "dart": (
        re.compile(
            r"^\s*(?:abstract\s+|base\s+|final\s+|sealed\s+|interface\s+|mixin\s+)*"
            r"(?:class|enum|mixin|extension)\s+"
            r"(\w+(?:\s+(?:extends|with|implements|on)\s+[\w<>, ]+)*)",
            re.M,
        ),
    ),
}


_DART_CLASS_RE = re.compile(
    r"^(?:abstract\s+|base\s+|final\s+|sealed\s+|interface\s+|mixin\s+)*class\s+(\w+)"
)
# A field declared one level inside a class: ``  int? year;``, ``  final String title;``,
# ``  late List<Event> events = [];``. Two-space indentation is Dart's format; method bodies sit
# deeper, so ``return x;`` is never taken for a field.
_DART_FIELD_RE = re.compile(
    r"^  (?:@\w+(?:\([^)]*\))?\s+)*(?:(?:final|late|static|const|external|covariant)\s+)*"
    r"(?P<type>[A-Za-z_]\w*(?:\.\w+)?(?:<[^;=(){}]*>)?\??)\s+(?P<name>[a-z_$]\w*)\s*(?:=[^;]*)?;"
)
_NOT_A_TYPE = frozenset({"return", "throw", "await", "yield", "assert", "break", "continue"})


def _dart_fields(text: str) -> list[str]:
    """``Class.field: Type`` for the fields of each top-level class (the outline used to keep only
    class names, so the profile never saw that ``Event.year`` is an ``int?``)."""
    found: list[str] = []
    current: str | None = None
    for line in text.splitlines():
        if line and not line[0].isspace():
            match = _DART_CLASS_RE.match(line)
            current = match.group(1) if match else (None if line.startswith("}") else current)
            continue
        if current is None:
            continue
        field = _DART_FIELD_RE.match(line)
        if field and field["type"] not in _NOT_A_TYPE:
            found.append(f"{current}.{field['name']}: {field['type']}")
    return found


def _pattern_symbols(kind: str, text: str) -> list[str]:
    found: list[str] = []
    for pattern in _PATTERNS.get(kind, ()):
        for match in pattern.finditer(text):
            groups = [g for g in match.groups() if g]
            if len(groups) == 2 and groups[0].lower() in {
                "get",
                "post",
                "put",
                "patch",
                "delete",
                "request",
            }:
                found.append(f"route {groups[0].upper()} {groups[1]}")
            elif groups:
                found.append(" ".join(groups[-1].split()))
    if kind == "dart":
        found.extend(_dart_fields(text))
    return list(dict.fromkeys(found))


def outline(root: Path, files: Sequence[str] | None = None) -> tuple[list[OutlineEntry], int]:
    """``(entries, omitted_files)``: the symbol outline of up to ``MAX_OUTLINE_FILES`` files."""
    names = list(files) if files is not None else source_files(root)
    entries: list[OutlineEntry] = []
    for name in names[:MAX_OUTLINE_FILES]:
        text = _read(root, name)
        if text is None:
            continue
        kind = _SOURCE_SUFFIXES[Path(name).suffix]
        symbols = _python_symbols(text) if kind == "python" else _pattern_symbols(kind, text)
        if symbols:
            cleaned = [default_redactor.redact(s)[:200] for s in symbols[:MAX_SYMBOLS_PER_FILE]]
            entries.append(OutlineEntry(path=name, symbols=cleaned))
    return entries, max(0, len(names) - MAX_OUTLINE_FILES)


# ----- key sources ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class KeySource:
    path: str
    text: str
    truncated: bool


#: Folders whose files define the domain (``lib/model/Event.dart``, ``src/entities/user.ts``).
_DOMAIN_DIRS = frozenset(
    {"model", "models", "entity", "entities", "domain", "schema", "schemas", "dto", "dtos"}
)
# Re-export, import and comment lines only: ``export 'Event.dart';``, ``export * from './a'``,
# ``export { A } from './a'``. ``export class User`` is a declaration, not a re-export.
_BARREL_LINE_RE = re.compile(
    r"^\s*(?:export\s+(?:['\"]|\*|\{[^}]*\}\s*from)|import\b|part\b|library\b"
    r"|from\s+\S+\s+import|module\.exports\s*=\s*require|//|#|/\*|\*)"
)


def _in_domain_dir(name: str) -> bool:
    return any(part.lower() in _DOMAIN_DIRS for part in name.split("/")[:-1])


def _is_barrel(text: str) -> bool:
    """A file that only re-exports others (``models.dart`` = ``export 'Event.dart';`` ...)."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return bool(lines) and all(_BARREL_LINE_RE.match(ln) for ln in lines)


def key_sources(root: Path, files: Sequence[str] | None = None) -> list[KeySource]:
    """The files most likely to define the domain and the interfaces, within a budget.

    Files in a domain folder (``model/``, ``entities/``, ...) come first, whatever their name: a
    name-only match missed ``lib/model/Event.dart`` and picked the barrel ``lib/model/models.dart``
    instead, so the profile never saw a single field of the app's main entity (audit of
    six Flutter merge requests). Barrel files that only re-export are skipped.
    """
    names = [n for n in (files if files is not None else source_files(root))]
    candidates = [
        n for n in names if not _TEST_RE.search(n) and (_in_domain_dir(n) or _KEY_NAME_RE.search(n))
    ]
    # Domain folders first, then shallow files (package entry points), then by name.
    candidates.sort(key=lambda n: (not _in_domain_dir(n), n.count("/"), n))
    picked: list[KeySource] = []
    remaining = KEY_SOURCES_BUDGET_CHARS
    for name in candidates:
        if len(picked) >= MAX_KEY_SOURCES or remaining < 500:
            break
        text = _read(root, name)
        if not text or not text.strip() or _is_barrel(text):
            continue
        text = redact_secrets(text)
        limit = min(KEY_SOURCE_MAX_CHARS, remaining)
        truncated = len(text) > limit
        kept = text[:limit]
        picked.append(KeySource(path=name, text=kept, truncated=truncated))
        remaining -= len(kept)
    return picked


# ----- declared validation commands -----------------------------------------------------------


#: A command that starts something long-running (a development server, a watcher, a worker) or
#: changes a database. Worth knowing (a ``run`` hint), never a check: it does not finish, or it
#: needs services the sandbox does not have.
_RUN_RE = re.compile(
    r"(?i)("
    r"\b(npm|pnpm|yarn|bun)\s+(run\s+)?(dev|start|serve|watch|preview)\b"
    r"|\bmanage\.py\s+(runserver|migrate|makemigrations|createsuperuser|collectstatic|shell|"
    r"loaddata|dumpdata|flush|dbshell|runworker)\b"
    r"|\b(next|vite|nuxt|ng|astro|remix)\s+(dev|serve|start|preview)\b"
    r"|\b(uvicorn|gunicorn|daphne|hypercorn|celery|nodemon)\b"
    r"|\bflask\s+run\b|\brails\s+(s|server|db:\w+)\b|\bphp\s+artisan\s+(serve|migrate\S*)\b"
    r"|\b(go|cargo|dotnet|flutter)\s+run\b|\bmix\s+phx\.server\b"
    r"|\bspring-boot:run\b|\bbootRun\b|--watch\b|\bwatch\s*$"
    r")"
)
#: ``cd <folder>`` on a line of its own, and ``cd <folder> && <command>``.
_CD_RE = re.compile(r"^cd\s+([A-Za-z0-9_./-]+)/?\s*$")
_CD_PREFIX_RE = re.compile(r"^cd\s+([A-Za-z0-9_./-]+?)/?\s*&&\s*(.+)$")
#: A table cell or inline code that names a folder (``backend/``, ``./frontend``).
_DIR_CODE_RE = re.compile(r"^(\./)?[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*/$")
#: Report files a CI job writes into the workspace; a check run must leave the workspace as it was.
_REPORT_FLAG_RE = re.compile(r"\s--(junitxml|junit-xml|cov-report|html)(=|\s+)\S+")
_ADVISORY_RE = re.compile(r"(?i)\b(advisory|non-blocking|optional|allowed to fail|allow_failure)\b")
_TRAILING_COMMENT_RE = re.compile(r"\s+#\s.*$")
MAX_MARKER_SEARCH_DEPTH = 4
_LOCKFILES = frozenset(
    {
        "package-lock.json",
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lockb",
        "pubspec.lock",
        "go.sum",
        "Cargo.lock",
        "Gemfile.lock",
        "composer.lock",
        "poetry.lock",
        "uv.lock",
        "Pipfile.lock",
        "pdm.lock",
        "mix.lock",
        "packages.lock.json",
        "gradle.lockfile",
    }
)
_MANIFESTS = frozenset(
    {
        "package.json",
        "requirements.txt",
        "requirements-dev.txt",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "Pipfile",
        "go.mod",
        "Cargo.toml",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "Gemfile",
        "composer.json",
        "mix.exs",
        "pubspec.yaml",
    }
)
#: Which manifest a command's project has, by the command's first word. A command whose folder
#: lacks its manifest is moved to the one folder that has it (or dropped when several do).
_ECOSYSTEMS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (
        re.compile(r"^(npm|npx|pnpm|yarn|bun|node|tsc|eslint|prettier|jest|vitest|next)\b"),
        ("package.json",),
    ),
    (
        re.compile(r"^(python3?|pytest|ruff|mypy|black|flake8|pylint|tox|nox|django-admin)\b"),
        (
            "pyproject.toml",
            "setup.py",
            "setup.cfg",
            "requirements.txt",
            "manage.py",
            "pytest.ini",
            "tox.ini",
            "Pipfile",
        ),
    ),
    (re.compile(r"^go\b"), ("go.mod",)),
    (re.compile(r"^cargo\b"), ("Cargo.toml",)),
    (re.compile(r"^mvn\b"), ("pom.xml",)),
    (
        re.compile(r"^(gradle|\./gradlew)\b"),
        ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"),
    ),
    (re.compile(r"^(bundle|rake|rspec|rails)\b"), ("Gemfile",)),
    (re.compile(r"^(composer|phpunit)\b"), ("composer.json",)),
    (re.compile(r"^mix\b"), ("mix.exs",)),
    (re.compile(r"^(flutter|dart)\b"), ("pubspec.yaml",)),
    (re.compile(r"^dotnet\b"), (".csproj", ".sln", ".fsproj")),
)


def _kind(command: str) -> str:
    lowered = command.lower()
    if _RUN_RE.search(command):
        return "run"
    if re.search(r"\b(mypy|tsc|pyright|typecheck|type-check)\b", lowered):
        return "typecheck"
    if re.search(r"\b(format|prettier|black)\b", lowered) or "ruff format" in lowered:
        return "format"
    if re.search(r"\b(ruff|flake8|pylint|eslint|lint|clippy|vet|analy[sz]e)\b", lowered):
        return "lint"
    if re.search(r"\b(build|compile|compileall|package)\b", lowered):
        return "build"
    return "test"


def _join_dir(base: str, relative: str) -> str | None:
    """``base`` + ``relative`` as a clean folder relative to the root; None if it leaves it."""
    relative = relative.strip().rstrip("/")
    if relative.startswith(("/", "~")) or "$" in relative:
        return None
    parts = [] if base in ("", ".") else base.split("/")
    for part in relative.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts) or "."


def _split_cd(command: str, directory: str) -> tuple[str, str]:
    """``cd x && cmd`` becomes ``(cmd, <directory>/x)``; anything else stays as it is."""
    match = _CD_PREFIX_RE.match(command)
    if match is None:
        return command, directory
    joined = _join_dir(directory, match.group(1))
    return match.group(2).strip(), joined if joined is not None else directory


def _command_lines(text: str) -> Iterable[tuple[str, str]]:
    """``(command, folder)`` candidates of an instruction file: inline code, table rows and
    code-block lines found under headings about checks, tests, linting, commands or CI.

    The folder comes from what the file says: a ``cd backend`` line earlier in the same code
    block, ``cd backend && ...``, or a table row that names the folder in another cell
    (``| `backend/` | `python -m pytest` |``)."""
    in_section = False
    in_block = False
    block_dir = "."
    for line in text.splitlines():
        stripped = line.strip()
        heading = _HEADING_RE.match(line)
        if heading and not in_block:
            in_section = bool(_CHECK_HEADING_RE.search(heading.group(1)))
            continue
        if stripped.startswith("```"):
            in_block = not in_block
            block_dir = "."
            continue
        if not in_section:
            continue
        if in_block:
            command = _TRAILING_COMMENT_RE.sub("", stripped.lstrip("$ ").strip()).strip()
            cd = _CD_RE.match(command)
            if cd is not None:
                block_dir = _join_dir(block_dir, cd.group(1)) or "."
                continue
            yield _split_cd(command, block_dir)
        elif stripped.startswith("|"):
            codes = [
                m.strip()
                for cell in stripped.strip("|").split("|")
                for m in _INLINE_CODE_RE.findall(cell)
            ]
            folders = [c for c in codes if _DIR_CODE_RE.match(c)]
            directory = (_join_dir(".", folders[0]) if folders else ".") or "."
            for code in codes:
                if code not in folders:
                    yield _split_cd(code, directory)
        else:
            for match in _INLINE_CODE_RE.findall(line):
                yield _split_cd(match.strip(), ".")


def _ci_lines(root: Path, ci_files: Sequence[str]) -> Iterable[tuple[str, str, str]]:
    """``(command, folder, file)`` for every ``script:`` / ``run:`` line of the CI configuration."""
    for name in ci_files:
        text = _read(root, name)
        if not text:
            continue
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError:
            continue
        for command, directory in _yaml_commands(data):
            yield command, directory, name


def _script_lines(value: object) -> list[str]:
    if isinstance(value, str):
        return [line.strip() for line in value.splitlines() if line.strip()]
    if isinstance(value, list):
        return [str(v).strip() for v in value if isinstance(v, str) and v.strip()]
    return []


def _yaml_commands(node: object, directory: str = ".") -> Iterable[tuple[str, str]]:
    """``(command, folder)`` of a CI file. The folder follows GitHub's ``working-directory`` (on a
    step, or ``defaults.run`` of a job) and ``cd`` lines (GitLab's ``before_script: [cd x]``)."""
    if isinstance(node, dict):
        here = directory
        defaults = node.get("defaults")
        default_run = defaults.get("run") if isinstance(defaults, dict) else None
        declared = node.get("working-directory") or (
            default_run.get("working-directory") if isinstance(default_run, dict) else None
        )
        if isinstance(declared, str):
            here = _join_dir(".", declared) or here
        for line in _script_lines(node.get("before_script")):
            cd = _CD_RE.match(line)
            if cd is not None:
                here = _join_dir(here, cd.group(1)) or here
        for key, value in node.items():
            if key in ("script", "run"):
                current = here
                for line in _script_lines(value):
                    cd = _CD_RE.match(line)
                    if cd is not None:
                        current = _join_dir(current, cd.group(1)) or current
                        continue
                    yield _split_cd(line, current)
            elif key != "before_script":
                yield from _yaml_commands(value, here)
    elif isinstance(node, list):
        for item in node:
            yield from _yaml_commands(item, directory)


#: Interpreters that can run code given inline on the command line, with the short-option
#: letters (``python -c``, ``ruby -e``) that do it. A short-option cluster (``python -Bc``) counts.
_INLINE_CODE_LETTERS = {
    "python": "c",
    "python3": "c",
    "py": "c",
    "node": "ep",
    "nodejs": "ep",
    "ruby": "e",
    "perl": "eE",
    "bash": "c",
    "sh": "c",
    "zsh": "c",
    "dash": "c",
}
_INLINE_CODE_LONG = ("--eval", "--print", "--command")
_PYTHON_VERSIONED_RE = re.compile(r"^python\d+(\.\d+)?$")


def _runs_inline_code(argv: Sequence[str]) -> bool:
    """True when ``argv`` hands an interpreter a program as text (``python -c``, ``node -e``,
    ``bash -c``, ``deno eval``). Such a "check" runs whatever the repository's instruction files
    say, so it is never drafted, even when the loader would parse it."""
    exe = argv[0].rsplit("/", 1)[-1].lower()
    if _PYTHON_VERSIONED_RE.match(exe):
        exe = "python"
    if exe == "deno":
        return len(argv) > 1 and argv[1] == "eval"
    letters = _INLINE_CODE_LETTERS.get(exe)
    if letters is None:
        return False
    for arg in argv[1:]:
        if arg == "--" or not arg.startswith("-"):
            # A script or module name: the options that follow belong to it (``python -m x -c``).
            return False
        if arg.startswith("--"):
            if arg.split("=", 1)[0] in _INLINE_CODE_LONG:
                return True
            continue
        if exe == "python" and arg.startswith("-m"):
            return False  # ``python -m tool``: what follows is the tool's own options
        if any(letter in arg[1:] for letter in letters):
            return True
    return False


def _accept(command: str) -> bool:
    """A declared command fit to draft as a CI check: a known tool, no install or device step,
    nothing the check-list loader (``policy_engine.commands.parse_command_string``) would refuse,
    and no interpreter running inline code."""
    if not (
        bool(command)
        and len(command) <= 200
        and bool(_TOOL_RE.match(command))
        and not _INSTALL_RE.search(command)
        and not _NEEDS_DEVICE_RE.search(command)
    ):
        return False
    try:
        argv = parse_command_string(command)
    except CommandStringError:
        return False
    return not _runs_inline_code(argv)


def _folders(root: Path, max_depth: int = MAX_MARKER_SEARCH_DEPTH) -> list[str]:
    """Folders of the repository (relative, ``.`` first), skipping dependency, build and hidden
    folders, at most ``max_depth`` levels deep."""
    found = ["."]
    stack: list[tuple[Path, str, int]] = [(root, ".", 0)]
    while stack:
        path, relative, depth = stack.pop()
        if depth >= max_depth:
            continue
        try:
            children = sorted(p for p in path.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            continue
        for child in children:
            name = child.name
            if name.startswith(".") or name in _SKIPPED_PARTS or name in _MARKER_SKIP:
                continue
            rel = name if relative == "." else f"{relative}/{name}"
            found.append(rel)
            stack.append((child, rel, depth + 1))
    return found


_MARKER_SKIP = frozenset({"__pycache__", "site-packages", "coverage", "out", ".next", "tests"})


def _has_marker(folder: Path, markers: tuple[str, ...]) -> bool:
    try:
        names = {p.name for p in folder.iterdir()}
    except OSError:
        return False
    return any(
        m in names or (m.startswith(".") and any(n.endswith(m) for n in names)) for m in markers
    )


def _resolve_directory(root: Path, command: str, directory: str, folders: list[str]) -> str | None:
    """The folder ``command`` really runs in, or None when it cannot be told (drop the command).

    A command written for the repository root whose project lives in one sub-folder
    (``npx jest`` with ``frontend/package.json`` only) runs in that sub-folder. Several candidate
    folders and none named: it is dropped rather than guessed."""
    base = root / directory
    try:
        if not base.resolve().is_dir() or not _inside(base.resolve(), root.resolve()):
            return None
    except OSError:
        return None
    markers = next((m for pattern, m in _ECOSYSTEMS if pattern.match(command)), None)
    if markers is None or _has_marker(base, markers):
        return directory
    candidates = [f for f in folders if f != "." and _has_marker(root / f, markers)]
    if len(candidates) == 1 and directory == ".":
        return candidates[0]
    if not candidates:
        return directory
    return None


def _find_named(root: Path, wanted: frozenset[str], limit: int) -> list[str]:
    found: list[str] = []
    for folder in _folders(root, max_depth=6):
        base = root if folder == "." else root / folder
        try:
            names = sorted(p.name for p in base.iterdir() if p.is_file())
        except OSError:
            continue
        found += [n if folder == "." else f"{folder}/{n}" for n in names if n in wanted]
    return found[:limit]


def find_lockfiles(root: Path) -> list[str]:
    """Committed lock files (``frontend/package-lock.json``), relative to ``root``."""
    return _find_named(root, _LOCKFILES, 40)


def find_manifests(root: Path) -> list[str]:
    """Project manifests (``backend/requirements.txt``, ``frontend/package.json``): what a folder
    installs its dependencies from."""
    return _find_named(root, _MANIFESTS, 60)


def _normal(command: str) -> str:
    return _REPORT_FLAG_RE.sub("", " " + " ".join(command.split())).strip()


def _advisory_lines(text: str) -> Iterable[str]:
    """Commands an instruction file calls advisory (a table row or a line that says so)."""
    for line in text.splitlines():
        if _ADVISORY_RE.search(line):
            for code in _INLINE_CODE_RE.findall(line):
                yield _split_cd(code.strip(), ".")[0]


def _advisory_ci(root: Path, ci_files: Sequence[str]) -> Iterable[str]:
    """Commands of CI jobs allowed to fail (``allow_failure``, ``continue-on-error``)."""
    for name in ci_files:
        text = _read(root, name)
        if not text:
            continue
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError:
            continue
        yield from _allowed_to_fail(data, False)


def _allowed_to_fail(node: object, inherited: bool) -> Iterable[str]:
    if isinstance(node, dict):
        flag = node.get("allow_failure", node.get("continue-on-error"))
        allowed = inherited or flag is True or isinstance(flag, dict)
        for key, value in node.items():
            if key in ("script", "run") and allowed:
                yield from (c for c, _ in (_split_cd(x, ".") for x in _script_lines(value)))
            elif key not in ("script", "run"):
                yield from _allowed_to_fail(value, allowed)
    elif isinstance(node, list):
        for item in node:
            yield from _allowed_to_fail(item, inherited)


def _covers(existing: str, new: str) -> bool:
    """One command is the other with more arguments (``npx jest`` / ``npx jest --ci``)."""
    a, b = existing.split(), new.split()
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return longer[: len(shorter)] == shorter


def declared_validation_commands(
    root: Path,
    instruction_files: Sequence[InstructionFile],
    ci_files: Sequence[str],
    manifest_commands: Sequence[CommandHint],
) -> list[CommandHint]:
    """Instruction files first (what people are told to run), then CI, then manifests.

    Each command carries the folder it runs in. Development servers, watchers and database admin
    commands (``run``) are left out: they are not checks."""
    found: list[CommandHint] = []
    folders = _folders(root)

    advisory = {_normal(c) for item in instruction_files for c in _advisory_lines(item.text)}
    advisory |= {_normal(c) for c in _advisory_ci(root, ci_files)}

    def add(command: str, source: str, directory: str = ".") -> None:
        command = " ".join(redact_secrets(command).split())
        command = _REPORT_FLAG_RE.sub("", f" {command}").strip()
        if not _accept(command) or len(found) >= MAX_VALIDATION_COMMANDS:
            return
        kind = _kind(command)
        if kind == "run":
            return
        resolved = _resolve_directory(root, command, directory, folders)
        if resolved is None:
            return
        if any(h.directory == resolved and _covers(h.command, command) for h in found):
            return
        found.append(
            CommandHint(
                kind=kind,  # type: ignore[arg-type]
                command=command,
                source=source,
                directory=resolved,
                advisory=any(_covers(a, command) for a in advisory),
            )
        )

    for item in instruction_files:
        for command, directory in _command_lines(item.text):
            add(command, item.path, directory)
    for command, directory, source in _ci_lines(root, ci_files):
        add(command, source, directory)
    if not found:
        for hint in manifest_commands:
            if hint.kind != "run":
                add(hint.command, hint.source, hint.directory)
    return found


__all__ = [
    "KeySource",
    "declared_validation_commands",
    "find_lockfiles",
    "find_manifests",
    "key_sources",
    "outline",
    "source_files",
]
