"""Grounding facts measured from the repository, without a model (profile v5).

The audit of six Flutter merge requests traced most defects to stories and designs that did not know
the code: a "year" String that is an ``int?`` CE year, a list screen called the reading screen,
Next/Previous re-specified though it existed, "bookmark" reused though it meant last-read, and
every book's data counted though every query is scoped to the selected book. These facts give the
agents (and the grounding validator) the real ones, each with a stable id:

* ``fld:<Entity>.<field>`` and ``ent:<Entity>``: fields the code declares, with their types;
* data sources: bundled SQLite files (schema, row counts, masked samples) and SQL schema files;
* ``fmt:<name>``: functions that display a value, with the fields passed to them;
* ``inv:scope:<key>``: a key most queries filter by; ``inv:setting:<name>``: a setting most of the
  UI reads;
* ``term:<word>``: domain words and the symbols that already carry them;
* ``ep:<kind>:<name>``: screens, routes, endpoints and commands, with where a screen leads.

Everything here is a heuristic over text, so the agents are told it can be incomplete; nothing is
invented: every fact points at the file it came from.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path

from gtaf_factory.agents.repo_profile.code_map import _git_files, _read, _walk_files
from gtaf_factory.agents.repo_profile.django_facts import django_facts
from gtaf_factory.agents.repo_profile.fastapi_facts import fastapi_facts
from gtaf_factory.agents.repo_profile.helpers import find_bypasses, find_wrappers, read_sources
from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.schemas.repo_profile import (
    MAX_COLUMNS,
    MAX_COMPONENTS,
    MAX_DATA_SOURCES,
    MAX_ENTRY_POINTS,
    MAX_FIELDS,
    MAX_FORMATTERS,
    MAX_GLOSSARY,
    MAX_INVARIANTS,
    MAX_SAMPLES,
    MAX_TABLES,
    ColumnFact,
    ComponentFact,
    DataSourceFact,
    EntryPointFact,
    FieldFact,
    FormatterFact,
    GlossaryTerm,
    GroundingFacts,
    InvariantFact,
    OutlineEntry,
    TableFact,
)

MAX_DB_BYTES = 50 * 1024 * 1024
MAX_SCAN_FILES = 1500
_SKIP_PARTS = {"node_modules", "vendor", "dist", "build", "target", ".venv", "venv", ".dart_tool"}
_CODE_SUFFIXES = {
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".vue",
    ".svelte",
    ".go",
    ".java",
    ".kt",
    ".cs",
    ".rb",
    ".php",
    ".rs",
    ".dart",
    ".swift",
}
_PII_RE = re.compile(
    r"(?i)(e-?mail|phone|password|passwd|token|secret|address|ssn|birth|dob|iban|card|"
    r"first_?name|last_?name|full_?name|user_?name|ip_?addr)"
)
_KEYWORD_TYPES = frozenset({"final", "var", "const", "late", "static", "dynamic"})
_DOMAIN_DIR_RE = re.compile(r"(?i)(^|/)(models?|entit(y|ies)|domain|schemas?|dtos?)/")
_FIELD_SYMBOL_RE = re.compile(r"^(?P<entity>[A-Z]\w*)\.(?P<name>[A-Za-z_$]\w*): (?P<type>.+)$")
_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"\[]?(\w+)[`\"\]]?\s*\((.*?)\)\s*;",
    re.I | re.S,
)
_FORMATTER_DEF_RE = re.compile(
    r"^\s*(?:(?:export\s+)?(?:static\s+)?(?:public\s+|private\s+)?"
    r"(?:String|string|str|def|function|func|fun|const)\s+|[\w<>?]+\s+)"
    r"(?P<name>\w*(?:[Ff]ormat|[Cc]onvert|[Dd]isplay|[Ll]abel|[Rr]ender|[Hh]umani[sz]e)\w*)"
    r"\s*[=(]",
    re.M,
)
# A line that states which rows a query reads: SQL ``WHERE`` (also inside a string the code builds,
# ``"WHERE c.book = $bookId"``), or an ORM ``where``/``filter``/``find``.
_PREDICATE_LINE_RE = re.compile(
    r"(?i)(\bwhere\b|^\s*[\"'`]?\s*(?:and|or)\s+[\w.]+\s*=|\.where\(|\.filter\(|filter_by\(|"
    r"\bfind(?:Many|All|First|One)?\(|\.query\()"
)
# A comparison in such a line: ``c.book = $bookId``, ``book = $book``, ``tenant_id = :tenant_id``,
# ``where('userId', id)``, ``filter(Order.org_id == org_id)``. Both sides are normalised to a key
# (``bookId``, ``book_id`` and ``book`` are all ``book``).
_COMPARISON_RE = re.compile(
    r"(?:\b\w+\.)?(?P<left>[A-Za-z_]\w*)\s*(?:==|=)\s*['\"]?[$:]?\{?(?P<right>[A-Za-z_]\w*)"
    r"|\.where\(\s*['\"](?P<arg>\w+)['\"]"
)
_NOT_A_SCOPE = frozenset({"id", "null", "true", "false", "none", "is", "not", "and", "or"})


def _scope_key(name: str) -> str | None:
    base = re.sub(r"(?:_id|Id|ID)$", "", name).lower()
    return None if not base or base in _NOT_A_SCOPE or len(base) < 3 else base


_SETTING_READ_RE = re.compile(
    r"\b(?P<owner>\w*(?:Provider|Settings|Config|Prefs|Preferences|Theme))\b(?:\.of\(\w+\))?"
    r"(?:\.\w+)?\.(?P<name>[a-z]\w{2,})\b(?!\s*\()"
)
_NOT_A_SETTING = frozenset({"dart", "js", "ts", "py", "kt", "java", "instance", "of"})
_CLASS_NAME_RE = re.compile(r"\b(?:class|interface|struct|enum)\s+([A-Z]\w+)")
_WORD_SPLIT_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")
_GENERIC_WORDS = frozenset(
    {
        "state",
        "widget",
        "page",
        "provider",
        "repository",
        "service",
        "view",
        "screen",
        "controller",
        "model",
        "util",
        "utils",
        "helper",
        "manager",
        "data",
        "item",
        "list",
        "button",
        "card",
        "dialog",
        "app",
        "main",
        "base",
        "impl",
        "test",
        "tests",
        "builder",
        "factory",
        "config",
        "settings",
        "theme",
        "color",
        "token",
        "type",
        "types",
        "info",
        "the",
        "and",
        "for",
        "with",
        "from",
        "get",
        "set",
        "new",
        "my",
        "our",
        "abstract",
        "default",
        "handler",
        "client",
        "api",
        "error",
        "exception",
        "result",
        "response",
        "request",
        "options",
        "context",
        "store",
        "module",
        "component",
        "container",
        "wrapper",
        "bar",
        "tab",
        "nav",
        "navigation",
        "bottom",
        "top",
        "row",
        "column",
        "text",
        "icon",
        "image",
        "file",
        "hex",
        "url",
        "http",
        "db",
        "dao",
        "dto",
    }
)
_FLUTTER_SCREEN_RE = re.compile(
    r"class\s+(\w+)\s+extends\s+(?:StatelessWidget|StatefulWidget|ConsumerWidget|HookWidget)"
)
_CLASS_START_RE = re.compile(r"^(?:abstract\s+)?class\s+(\w+)", re.M)
_STATE_RE = re.compile(r"class\s+(?P<state>_?\w+)\s+extends\s+State<(?P<widget>\w+)>")
_FLUTTER_NAV_RE = re.compile(
    r"(?:MaterialPageRoute|CupertinoPageRoute|PageRouteBuilder|openRoute|push\w*)\s*\("
    r"[^;]{0,200}?(?:=>|,)\s*(?:const\s+)?([A-Z]\w+)\s*\("
)
_HTTP_ROUTE_RES = (
    re.compile(
        r"@(?:app|router|api|bp|blueprint)\.(get|post|put|patch|delete|route)\(\s*[\"']([^\"']+)"
    ),
    re.compile(r"\b(?:app|router)\.(get|post|put|patch|delete)\(\s*[\"'`]([^\"'`]+)"),
    re.compile(r"@(Get|Post|Put|Patch|Delete|Request)Mapping\(\s*(?:value\s*=\s*)?\"([^\"]+)"),
)
_WEB_ROUTE_RES = (
    re.compile(r"<Route\s+[^>]*path=[\"']([^\"']+)[\"'][^>]*element=\{<(\w+)"),
    re.compile(r"\bpath:\s*[\"']([^\"']+)[\"'][^}]{0,120}?component:\s*(\w+)"),
)
_CLI_RES = (
    re.compile(r"add_parser\(\s*[\"']([\w-]+)[\"']"),
    re.compile(r"@\w+\.command\(\s*(?:name\s*=\s*)?[\"']([\w-]+)[\"']"),
    re.compile(r"Use:\s*\"([\w-]+)"),
)


def _all_files(root: Path) -> list[str]:
    names = _git_files(root) or _walk_files(root)
    return [n for n in names if not any(p in _SKIP_PARTS for p in n.split("/")[:-1])]


def _code_files(names: Sequence[str]) -> list[str]:
    return [n for n in names if Path(n).suffix in _CODE_SUFFIXES][:MAX_SCAN_FILES]


def _id_part(text: str) -> str:
    return re.sub(r"[^\w.:/-]+", "_", text.strip())[:120]


# ----- fields ---------------------------------------------------------------------------------


def field_facts(outline: Sequence[OutlineEntry]) -> list[FieldFact]:
    """``fld:Entity.field`` from the outline's ``Entity.field: Type`` symbols."""
    out: list[FieldFact] = []
    for entry in outline:
        for symbol in entry.symbols:
            match = _FIELD_SYMBOL_RE.match(symbol)
            if match:
                declared = match["type"].strip()
                out.append(
                    FieldFact(
                        id=f"fld:{match['entity']}.{match['name']}",
                        entity=match["entity"],
                        name=match["name"],
                        type="inferred" if declared in _KEYWORD_TYPES else declared,
                        path=entry.path,
                    )
                )
    return out[:MAX_FIELDS]


# ----- data sources ---------------------------------------------------------------------------


def _masked(column: str) -> bool:
    return bool(_PII_RE.search(column))


def _sample(value: object) -> str:
    text = default_redactor.redact(str(value))
    text = " ".join(text.split())
    return text[:60] + ("..." if len(text) > 60 else "")


def _sqlite_facts(path: Path, rel: str, samples: bool) -> DataSourceFact | None:
    try:
        uri = f"file:{path.as_posix()}?mode=ro&immutable=1"
        con = sqlite3.connect(uri, uri=True, timeout=2)
    except sqlite3.Error:
        return None
    try:
        tables = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            )
        ]
        facts: list[TableFact] = []
        for table in tables[:MAX_TABLES]:
            quoted = '"' + table.replace('"', '""') + '"'
            info = con.execute(f"PRAGMA table_info({quoted})").fetchall()
            rows = con.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
            columns: list[ColumnFact] = []
            for _cid, name, ctype, notnull, _default, _pk in info[:MAX_COLUMNS]:
                column = ColumnFact(name=name, type=ctype or "", nullable=not notnull)
                if (
                    samples
                    and rows
                    and not _masked(name)
                    and not str(ctype).upper().startswith("BLOB")
                ):
                    col = '"' + name.replace('"', '""') + '"'
                    nulls = con.execute(f"SELECT COUNT(*) FROM {quoted} WHERE {col} IS NULL")
                    null_count = nulls.fetchone()[0]
                    low, high = con.execute(
                        f"SELECT MIN({col}), MAX({col}) FROM {quoted} WHERE {col} IS NOT NULL"
                    ).fetchone()
                    distinct = con.execute(
                        f"SELECT DISTINCT {col} FROM {quoted} WHERE {col} IS NOT NULL "
                        f"AND LENGTH(CAST({col} AS TEXT)) <= 80 LIMIT {MAX_SAMPLES}"
                    ).fetchall()
                    column = column.model_copy(
                        update={
                            "samples": [_sample(v[0]) for v in distinct],
                            "minimum": None if low is None else _sample(low),
                            "maximum": None if high is None else _sample(high),
                            "null_ratio": round(null_count / rows, 3),
                        }
                    )
                elif samples and _masked(name):
                    column = column.model_copy(update={"samples": ["[masked]"]})
                columns.append(column)
            facts.append(TableFact(name=table, columns=columns, row_count=rows))
        return DataSourceFact(path=rel, kind="sqlite", tables=facts)
    except sqlite3.Error:
        return None
    finally:
        con.close()


def _sql_facts(text: str, rel: str) -> DataSourceFact | None:
    tables: list[TableFact] = []
    for name, body in _CREATE_TABLE_RE.findall(text)[:MAX_TABLES]:
        columns = []
        for part in re.split(r",\s*(?![^()]*\))", body):
            tokens = part.strip().split()
            if len(tokens) < 2 or tokens[0].upper() in {
                "PRIMARY",
                "FOREIGN",
                "UNIQUE",
                "CONSTRAINT",
                "CHECK",
                "KEY",
                "INDEX",
            }:
                continue
            columns.append(
                ColumnFact(
                    name=tokens[0].strip('`"[]'),
                    type=tokens[1],
                    nullable="NOT NULL" not in part.upper(),
                )
            )
        tables.append(TableFact(name=name, columns=columns[:MAX_COLUMNS]))
    return DataSourceFact(path=rel, kind="sql", tables=tables) if tables else None


def data_source_facts(
    root: Path, names: Sequence[str], *, samples: bool = True
) -> list[DataSourceFact]:
    out: list[DataSourceFact] = []
    for name in names:
        if len(out) >= MAX_DATA_SOURCES:
            break
        suffix = Path(name).suffix.lower()
        path = root / name
        if suffix in {".db", ".sqlite", ".sqlite3"}:
            try:
                if not path.is_file() or path.stat().st_size > MAX_DB_BYTES:
                    continue
            except OSError:
                continue
            fact = _sqlite_facts(path, name, samples)
        elif suffix == ".sql":
            text = _read(root, name)
            fact = _sql_facts(text, name) if text else None
        else:
            continue
        if fact is not None:
            out.append(fact)
    return out


# ----- formatters -----------------------------------------------------------------------------


def formatter_facts(
    root: Path, code_files: Sequence[str], fields: Sequence[FieldFact]
) -> list[FormatterFact]:
    texts = {n: _read(root, n) or "" for n in code_files}
    field_names: dict[str, list[str]] = defaultdict(list)
    for f in fields:
        if _DOMAIN_DIR_RE.search(f.path):
            field_names[f.name].append(f.id)
    found: list[FormatterFact] = []
    seen: set[str] = set()
    for name, text in texts.items():
        for match in _FORMATTER_DEF_RE.finditer(text):
            fn = match["name"]
            if fn in seen or len(fn) < 6:
                continue
            seen.add(fn)
            line = text.count("\n", 0, match.start()) + 1
            call_re = re.compile(rf"\b{re.escape(fn)}\(\s*([^()]*?)\)")
            calls = 0
            passed: set[str] = set()
            for other in texts.values():
                for call in call_re.finditer(other):
                    calls += 1
                    for attr in re.findall(r"\.(\w+)", call.group(1)):
                        passed.update(field_names.get(attr, ()))
            calls -= 1  # the definition itself matches the call pattern
            if calls > 0:
                found.append(
                    FormatterFact(
                        id=f"fmt:{fn}",
                        name=fn,
                        path=name,
                        line=line,
                        fields=sorted(passed),
                        call_sites=calls,
                    )
                )
    found.sort(key=lambda f: (-len(f.fields), -f.call_sites, f.name))
    return found[:MAX_FORMATTERS]


# ----- invariants -----------------------------------------------------------------------------


def invariant_facts(root: Path, code_files: Sequence[str]) -> list[InvariantFact]:
    queries = 0
    by_key: Counter[str] = Counter()
    examples: dict[str, list[str]] = defaultdict(list)
    settings: Counter[tuple[str, str]] = Counter()
    setting_examples: dict[tuple[str, str], list[str]] = defaultdict(list)
    for name in code_files:
        text = _read(root, name) or ""
        for number, line in enumerate(text.splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith(("import ", "export ", "from ", "#include", "package ")):
                continue
            if _PREDICATE_LINE_RE.search(line):
                queries += 1
                keys = {
                    key
                    for m in _COMPARISON_RE.finditer(line)
                    for raw in (m["left"], m["right"], m["arg"])
                    if raw and (key := _scope_key(raw)) is not None
                }
                for key in keys:
                    by_key[key] += 1
                    if len(examples[key]) < 3:
                        examples[key].append(f"{name}:{number}")
            for match in _SETTING_READ_RE.finditer(line):
                if match["name"] in _NOT_A_SETTING:
                    continue
                pair = (match["owner"], match["name"])
                settings[pair] += 1
                if len(setting_examples[pair]) < 3:
                    setting_examples[pair].append(f"{name}:{number}")
    out: list[InvariantFact] = []
    for key, count in by_key.most_common(5):
        if count >= 3 and queries and count / queries >= 0.2:
            out.append(
                InvariantFact(
                    id=f"inv:scope:{_id_part(key)}",
                    kind="scope",
                    key=key,
                    statement=(
                        f"Queries filter by '{key}' ({count} of {queries} query lines): data is "
                        f"scoped to the current {key}."
                    ),
                    evidence_count=count,
                    total=queries,
                    examples=examples[key],
                )
            )
    for (owner, setting), count in settings.most_common(8):
        if count >= 5:
            out.append(
                InvariantFact(
                    id=f"inv:setting:{_id_part(setting)}",
                    kind="setting",
                    key=f"{owner}.{setting}",
                    statement=(
                        f"The UI reads {owner}.{setting} in {count} places: new UI showing "
                        "the same kind of thing should read it too."
                    ),
                    evidence_count=count,
                    total=count,
                    examples=setting_examples[(owner, setting)],
                )
            )
    return out[:MAX_INVARIANTS]


def helper_invariants(root: Path, code_files: Sequence[str]) -> list[InvariantFact]:
    """The project's shared request helper and the files that skip it (JavaScript, TypeScript).

    One invariant (``inv:helper:<name>``) when a helper that wraps ``fetch`` is used in several
    places: every API call is meant to go through it; the files that call ``fetch()`` with their own
    Authorization header instead are named, because a change about the session or the token has to
    fix those files, not add a second mechanism.
    """
    texts = read_sources(root, code_files)
    wrappers = [w for w in find_wrappers(texts) if w.uses >= 3]
    if not wrappers:
        return []
    best = next((w for w in wrappers if w.renews), wrappers[0])
    bypasses = find_bypasses(texts, [best])
    does = (
        "sends the token and renews it on a 401, then retries" if best.renews else "sends the token"
    )
    statement = (
        f"API calls go through {best.name} ({best.path}:{best.line}), which {does}; "
        f"{best.uses} calls in other files use it."
    )
    if bypasses:
        names = ", ".join(
            f"{b.path} ({b.calls} call{'s' if b.calls != 1 else ''})" for b in bypasses[:6]
        )
        statement += (
            f" These files call fetch() with their own Authorization header instead, so they "
            f"{'never renew the session' if best.renews else 'bypass it'}: {names}."
        )
    return [
        InvariantFact(
            id=f"inv:helper:{_id_part(best.name)}",
            kind="helper",
            key=best.name,
            statement=statement,
            evidence_count=best.uses,
            total=best.uses + sum(b.calls for b in bypasses),
            examples=[f"{b.path}:{b.line}" for b in bypasses[:3]] or [f"{best.path}:{best.line}"],
        )
    ]


# ----- glossary -------------------------------------------------------------------------------


def glossary_facts(outline: Sequence[OutlineEntry]) -> list[GlossaryTerm]:
    symbols_by_word: dict[str, set[str]] = defaultdict(set)
    for entry in outline:
        for symbol in entry.symbols:
            head = symbol.split()[0].split(".")[0].split("<")[0]
            if not head or not head[0].isupper():
                continue
            for word in _WORD_SPLIT_RE.findall(head):
                lowered = word.lower()
                if len(lowered) >= 4 and lowered not in _GENERIC_WORDS:
                    symbols_by_word[lowered].add(head)
    terms = [
        GlossaryTerm(id=f"term:{word}", term=word, symbols=sorted(symbols)[:8])
        for word, symbols in symbols_by_word.items()
    ]
    terms.sort(key=lambda t: (-len(t.symbols), t.term))
    return terms[:MAX_GLOSSARY]


# ----- entry points ---------------------------------------------------------------------------


def entry_point_facts(root: Path, code_files: Sequence[str]) -> list[EntryPointFact]:
    screens: dict[str, EntryPointFact] = {}
    navigation: dict[str, set[str]] = defaultdict(set)
    others: list[EntryPointFact] = []
    for name in code_files:
        text = _read(root, name) or ""
        if name.endswith(".dart"):
            # Each class body on its own: a widget is a screen when its own body (or its State's)
            # builds a Scaffold, and leads where its own body navigates.
            starts = [(m.start(), m.group(1)) for m in _CLASS_START_RE.finditer(text)]
            widgets = {m.group(1) for m in _FLUTTER_SCREEN_RE.finditer(text)}
            state_of = {m["state"]: m["widget"] for m in _STATE_RE.finditer(text)}
            for index, (start, cls) in enumerate(starts):
                end = starts[index + 1][0] if index + 1 < len(starts) else len(text)
                body = text[start:end]
                owner = state_of.get(cls, cls)
                if owner not in widgets:
                    continue
                if "Scaffold(" in body:
                    screens.setdefault(
                        owner,
                        EntryPointFact(
                            id=f"ep:screen:{owner}",
                            kind="screen",
                            name=owner,
                            path=name,
                            line=text.count("\n", 0, start) + 1,
                        ),
                    )
                navigation[owner] |= {m.group(1) for m in _FLUTTER_NAV_RE.finditer(body)} - {owner}
        for pattern in _HTTP_ROUTE_RES:
            for match in pattern.finditer(text):
                method, path = match.group(1).upper(), match.group(2)
                others.append(
                    EntryPointFact(
                        id=f"ep:http:{method} {_id_part(path)}",
                        kind="endpoint",
                        name=f"{method} {path}",
                        path=name,
                        line=text.count("\n", 0, match.start()) + 1,
                    )
                )
        for pattern in _WEB_ROUTE_RES:
            for match in pattern.finditer(text):
                others.append(
                    EntryPointFact(
                        id=f"ep:route:{_id_part(match.group(1))}",
                        kind="route",
                        name=f"{match.group(1)} -> {match.group(2)}",
                        path=name,
                        line=text.count("\n", 0, match.start()) + 1,
                    )
                )
        for pattern in _CLI_RES:
            for match in pattern.finditer(text):
                others.append(
                    EntryPointFact(
                        id=f"ep:command:{_id_part(match.group(1))}",
                        kind="command",
                        name=match.group(1),
                        path=name,
                        line=text.count("\n", 0, match.start()) + 1,
                    )
                )
    for cls, fact in screens.items():
        leads = sorted(f"ep:screen:{t}" for t in navigation.get(cls, set()) if t in screens)
        screens[cls] = fact.model_copy(update={"navigates_to": leads})
    unique: dict[str, EntryPointFact] = {}
    for fact in [*screens.values(), *others]:
        unique.setdefault(fact.id, fact)
    return list(unique.values())[:MAX_ENTRY_POINTS]


# ----- UI components --------------------------------------------------------------------------

_DART_WIDGET_RE = re.compile(
    r"^class\s+([A-Z]\w+)\s+extends\s+(?:StatelessWidget|StatefulWidget|ConsumerWidget|HookWidget)",
    re.M,
)
_REACT_COMPONENT_RES = (
    re.compile(r"^export\s+(?:default\s+)?function\s+([A-Z]\w+)\s*\(", re.M),
    re.compile(r"^(?:export\s+)?const\s+([A-Z]\w+)\s*(?::[^=]+)?=\s*(?:\([^)]*\)|\w+)\s*=>", re.M),
)


def component_facts(
    root: Path, code_files: Sequence[str], entry_points: Sequence[EntryPointFact] = ()
) -> list[ComponentFact]:
    """The widgets and UI components the code defines, with the screens or components that use them.

    A screen (an entry point) is listed there; this lists the smaller pieces. Where a component is
    used is found by its name followed by ``(`` in another component's file.
    """
    screens = {e.name for e in entry_points}
    found: dict[str, ComponentFact] = {}
    texts: dict[str, str] = {}
    for name in code_files:
        text = _read(root, name) or ""
        if not text:
            continue
        texts[name] = text
        patterns: tuple[re.Pattern[str], ...]
        if name.endswith(".dart"):
            patterns, kind = (_DART_WIDGET_RE,), "widget"
        elif name.endswith((".tsx", ".jsx")):
            patterns, kind = _REACT_COMPONENT_RES, "component"
        else:
            continue
        for pattern in patterns:
            for match in pattern.finditer(text):
                cls = match.group(1)
                if cls in screens or cls.startswith("_") or f"cmp:{cls}" in found:
                    continue
                found[f"cmp:{cls}"] = ComponentFact(
                    id=f"cmp:{cls}",
                    name=cls,
                    path=name,
                    line=text.count("\n", 0, match.start()) + 1,
                    kind=kind,  # type: ignore[arg-type]
                )
    for key, fact in list(found.items()):
        call = re.compile(r"\b" + re.escape(fact.name) + r"\s*\(")
        users = {
            Path(path).stem
            for path, text in texts.items()
            if path != fact.path and call.search(text)
        }
        # a component used by another class of its own file (a screen and its helper widget)
        own = texts.get(fact.path, "")
        state_of = {m["state"]: m["widget"] for m in _STATE_RE.finditer(own)}
        starts = [(m.start(), m.group(1)) for m in _CLASS_START_RE.finditer(own)]
        for index, (start, cls) in enumerate(starts):
            end = starts[index + 1][0] if index + 1 < len(starts) else len(own)
            owner = state_of.get(cls, cls)
            if owner != fact.name and cls != fact.name and call.search(own[start:end]):
                users.add(owner)
        found[key] = fact.model_copy(update={"used_by": sorted(users)[:6]})
    ordered = sorted(found.values(), key=lambda c: (-len(c.used_by), c.name))
    return ordered[:MAX_COMPONENTS]


# ----- all of it ------------------------------------------------------------------------------


def collect_grounding(
    root: Path, outline: Sequence[OutlineEntry], *, samples: bool = True
) -> GroundingFacts:
    """Every grounding fact of the checkout at ``root``. Never raises on a file it cannot read."""
    names = _all_files(root)
    code = _code_files(names)
    django = django_facts(root, code)
    fastapi = fastapi_facts(root, code)
    fields = [*field_facts(outline), *django.fields, *fastapi.fields][:MAX_FIELDS]
    entry_points = [*django.entry_points, *fastapi.entry_points, *entry_point_facts(root, code)]
    entry_points = list({e.id: e for e in reversed(entry_points)}.values())[::-1][:MAX_ENTRY_POINTS]
    return GroundingFacts(
        fields=fields,
        data_sources=data_source_facts(root, names, samples=samples),
        formatters=formatter_facts(root, code, fields),
        invariants=[
            *helper_invariants(root, code),
            *django.invariants,
            *invariant_facts(root, code),
        ][:MAX_INVARIANTS],
        glossary=glossary_facts(outline),
        entry_points=entry_points,
        components=component_facts(root, code, entry_points),
    )


def render_grounding(facts: dict[str, object] | GroundingFacts, *, samples: bool = True) -> str:
    """The facts as short text lines for an agent (ids first, so they can be cited)."""
    g = facts if isinstance(facts, GroundingFacts) else GroundingFacts.model_validate(facts)
    out: list[str] = []
    if g.fields:
        by_entity: dict[str, list[str]] = defaultdict(list)
        for f in g.fields:
            by_entity[f.entity].append(f"{f.name}: {f.type}")
        out.append(
            "fields (id fld:<Entity>.<field>):\n"
            + "\n".join(
                f"- ent:{e} ({_first_path(g, e)}): {', '.join(v)}" for e, v in by_entity.items()
            )
        )
    if g.data_sources and samples:
        lines = []
        for source in g.data_sources:
            for table in source.tables[:12]:
                cols = "; ".join(_column_text(c) for c in table.columns[:12])
                rows = f", {table.row_count} rows" if table.row_count is not None else ""
                lines.append(f"- {source.path} table {table.name}{rows}: {cols}")
        out.append(
            "stored data (real values from the repository's bundled data):\n" + "\n".join(lines)
        )
    if g.formatters:
        out.append(
            "formatters (show these fields through them):\n"
            + "\n".join(
                f"- {f.id} at {f.path}:{f.line}, {f.call_sites} call sites"
                + (f", used for {', '.join(f.fields)}" if f.fields else "")
                for f in g.formatters
            )
        )
    if g.invariants:
        out.append(
            "invariants (rules most of the code follows):\n"
            + "\n".join(
                f"- {i.id}: {i.statement} e.g. {', '.join(i.examples)}" for i in g.invariants
            )
        )
    if g.glossary:
        out.append(
            "glossary (words that already name code; reusing one means touching that code):\n"
            + "\n".join(f"- {t.id}: {', '.join(t.symbols)}" for t in g.glossary[:40])
        )
    if g.entry_points:
        described = [e for e in g.entry_points if e.handler]
        plain = [e for e in g.entry_points if not e.handler]
        if described:
            out.append(_render_endpoints(described))
        if plain:
            out.append(
                "entry points (screens, routes, endpoints, commands that exist today):\n"
                + "\n".join(
                    f"- {e.id} ({e.path}:{e.line})"
                    + (f" -> {', '.join(e.navigates_to)}" if e.navigates_to else "")
                    for e in plain
                )
            )
    if g.components:
        out.append(
            "components (UI pieces that already exist; a request for one of these is already "
            "built, so say so instead of specifying it again):\n"
            + "\n".join(
                f"- {c.id} ({c.path}:{c.line})"
                + (f", used by {', '.join(c.used_by)}" if c.used_by else "")
                for c in g.components[:60]
            )
        )
    return "\n\n".join(out)


MAX_ENDPOINT_CHARS = 9000


def _render_endpoints(entries: Sequence[EntryPointFact]) -> str:
    """The backend's routes grouped by the class that handles them and who may call them, so one
    line says "these routes of this class are open to everyone". An id is
    ``ep:http:<METHOD> <path>`` (the method and the path as listed)."""
    groups: dict[tuple[str, str, int, str], list[str]] = defaultdict(list)
    for e in entries:
        cls, _, action = e.handler.partition(".")
        route = e.name + (f" [{action}]" if action else "")
        groups[(cls, e.path, e.line, e.access)].append(route)
    lines = [
        "endpoints (each route with who may call it, as the code declares it; an id is "
        "ep:http:<METHOD> <path>; this list can be incomplete):"
    ]
    size = len(lines[0])
    for (cls, path, line, access), routes in groups.items():
        shown = "; ".join(routes[:14]) + (f"; +{len(routes) - 14} more" if len(routes) > 14 else "")
        text = f"- {cls} ({path}:{line}) access: {access}\n    {shown}"
        if size + len(text) > MAX_ENDPOINT_CHARS:
            lines.append(f"- ... {len(groups) - (len(lines) - 1)} more classes not listed")
            break
        lines.append(text)
        size += len(text) + 1
    return "\n".join(lines)


def _first_path(g: GroundingFacts, entity: str) -> str:
    return next((f.path for f in g.fields if f.entity == entity), "")


def _column_text(c: ColumnFact) -> str:
    text = f"{c.name} {c.type}".strip()
    if c.minimum is not None or c.maximum is not None:
        text += f" [{c.minimum}..{c.maximum}]"
    if c.null_ratio:
        text += f" nulls {int(c.null_ratio * 100)}%"
    if c.samples:
        text += " e.g. " + ", ".join(c.samples[:3])
    return text
