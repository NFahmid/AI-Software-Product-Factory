"""Facts about a FastAPI backend, read from the source with ``ast`` (FastAPI is never imported).

The same job ``django_facts`` does for Django, so an agent writing a story or a change for a FastAPI
service sees what exists instead of guessing:

* ``ep:http:<METHOD> <path>``: every route declared with ``@app.get(...)`` / ``@router.post(...)``
  (and ``api_route``), its path joined with the prefixes of the ``APIRouter`` and of each
  ``include_router`` call that mounts it, the function that handles it, and who may call it
  (``access``): the ``Depends`` / ``Security`` dependencies of the route, its router and its
  ``include_router`` call. A dependency whose name says it checks a user, token, scope or role is an
  authentication requirement; a route with none is *public*;
* ``fld:<Model>.<field>``: the fields of each Pydantic, SQLModel and SQLAlchemy model.

Everything is a heuristic over the syntax tree (a route added in a loop, a router built by a
function, a dependency imported under another name are not seen), so the agents are told the list
can be incomplete. Nothing is invented: each fact points at its file and line.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from gtaf_factory.agents.repo_profile.code_map import _read
from gtaf_factory.schemas.repo_profile import (
    MAX_ENTRY_POINTS,
    MAX_FIELDS,
    EntryPointFact,
    FieldFact,
)

_SKIP = re.compile(
    r"(?:^|/)(?:migrations|alembic|tests?|test_[^/]*|conftest\.py|node_modules|venv|\.venv)(?:/|$)"
)
HTTP = ("get", "post", "put", "patch", "delete", "options", "head")
_AUTH_WORDS = re.compile(
    r"(?i)(user|auth|token|jwt|oauth|scope|permission|role|admin|login|session|api_?key|bearer|"
    r"principal|account|owner|superuser|staff)"
)
_MODEL_BASES = frozenset(
    {"BaseModel", "BaseSettings", "SQLModel", "Base", "DeclarativeBase", "Document", "Model"}
)
Key = tuple[str, str]  # (file, variable name) of an app or router


def _name(node: ast.AST | None) -> str:
    """``a.b.c`` for an attribute chain, the identifier for a name, else ``""``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        head = _name(node.value)
        return f"{head}.{node.attr}" if head else node.attr
    if isinstance(node, ast.Call):
        return _name(node.func)
    return ""


def _str(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _keyword(call: ast.Call, name: str) -> ast.AST | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _depends(node: ast.AST | None) -> list[str]:
    """The dependency callables named by ``dependencies=[Depends(a), Security(b)]`` or by a single
    ``Depends(a)`` / ``Annotated[T, Depends(a)]`` expression."""
    found: list[str] = []
    if node is None:
        return found
    for child in ast.walk(node):
        if isinstance(child, ast.Call) and _name(child.func).split(".")[-1] in {
            "Depends",
            "Security",
        }:
            target = child.args[0] if child.args else _keyword(child, "dependency")
            dep = _name(target)
            if dep:
                found.append(dep)
    return found


def _join(prefix: str, piece: str) -> str:
    parts = [p for p in (*prefix.split("/"), *piece.split("/")) if p]
    return "/" + "/".join(parts)


@dataclass
class _Router:
    name: str
    path: str
    line: int
    prefix: str = ""
    dependencies: list[str] = field(default_factory=list)
    is_app: bool = False


@dataclass
class _Route:
    method: str
    path: str
    handler: str
    file: str
    line: int
    owner: str  # the router or app expression the decorator belongs to
    dependencies: list[str]


@dataclass
class _Mount:
    file: str  # where ``include_router`` is called
    owner: str  # the app or router expression that includes ...
    child: str  # ... this router expression (``users.router``, ``users_router``)
    prefix: str
    dependencies: list[str]


@dataclass
class _Model:
    name: str
    path: str
    fields: list[tuple[str, str]]


@dataclass
class _Project:
    routers: dict[Key, _Router] = field(default_factory=dict)
    routes: list[_Route] = field(default_factory=list)
    mounts: list[_Mount] = field(default_factory=list)
    models: dict[str, _Model] = field(default_factory=dict)
    #: per file: local name -> (module's last segment, imported name or None for a module)
    imports: dict[str, dict[str, tuple[str, str | None]]] = field(default_factory=dict)
    #: mounts resolved to router keys: (owner key, child key, mount)
    links: list[tuple[Key, Key, _Mount]] = field(default_factory=list)


def _annotation(node: ast.AST | None) -> str:
    if node is None:
        return "Any"
    try:
        return ast.unparse(node)[:60]
    except (ValueError, TypeError):  # pragma: no cover - unparse failing is not expected
        return "Any"


def _model(cls: ast.ClassDef, path: str) -> _Model | None:
    bases = {_name(b).split(".")[-1] for b in cls.bases}
    if not bases & _MODEL_BASES:
        return None
    fields: list[tuple[str, str]] = []
    for stmt in cls.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if not stmt.target.id.startswith("_") and stmt.target.id != "model_config":
                fields.append((stmt.target.id, _annotation(stmt.annotation)))
        elif isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
            column = _name(stmt.value.func).split(".")[-1]
            if column in {"Column", "mapped_column", "Field", "relationship"}:
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and not target.id.startswith("_"):
                        fields.append((target.id, column))
    return _Model(cls.name, path, fields) if fields else None


def _route_decorators(node: ast.FunctionDef | ast.AsyncFunctionDef, path: str) -> list[_Route]:
    routes: list[_Route] = []
    for decorator in node.decorator_list:
        if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
            continue
        verb = decorator.func.attr
        methods = [verb.upper()] if verb in HTTP else []
        if verb in {"api_route", "route"}:
            given = _keyword(decorator, "methods")
            if isinstance(given, (ast.List, ast.Tuple)):
                methods = [m for e in given.elts if (m := _str(e))]
        route_path = _str(decorator.args[0] if decorator.args else _keyword(decorator, "path"))
        if not methods or route_path is None:
            continue
        deps = _depends(_keyword(decorator, "dependencies"))
        for argument in (*node.args.args, *node.args.kwonlyargs):
            deps += _depends(argument.annotation)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            deps += _depends(default)
        owner = _name(decorator.func.value)
        for method in methods:
            routes.append(_Route(method, route_path, node.name, path, node.lineno, owner, deps))
    return routes


def _walk(project: _Project, tree: ast.Module, path: str) -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            model = _model(node, path)
            if model is not None:
                project.models.setdefault(model.name, model)
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            kind = _name(node.value.func).split(".")[-1]
            if kind in {"FastAPI", "APIRouter"}:
                call = node.value
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        project.routers.setdefault(
                            (path, target.id),
                            _Router(
                                target.id,
                                path,
                                node.lineno,
                                prefix=_str(_keyword(call, "prefix")) or "",
                                dependencies=_depends(_keyword(call, "dependencies")),
                                is_app=kind == "FastAPI",
                            ),
                        )
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[-1]
            for alias in node.names:
                # ``from .routers import users`` imports a module; ``from .users import router``
                # a variable. Both are kept: which one it is depends on the files that exist.
                project.imports.setdefault(path, {})[alias.asname or alias.name] = (
                    module,
                    alias.name,
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = (alias.asname or alias.name).split(".")[0]
                project.imports.setdefault(path, {})[local] = (alias.name.split(".")[-1], None)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "include_router"
            and node.args
        ):
            project.mounts.append(
                _Mount(
                    file=path,
                    owner=_name(node.func.value),
                    child=_name(node.args[0]),
                    prefix=_str(_keyword(node, "prefix")) or "",
                    dependencies=_depends(_keyword(node, "dependencies")),
                )
            )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            project.routes += _route_decorators(node, path)


def _parse(root: Path, names: Sequence[str]) -> _Project:
    project = _Project()
    for name in names:
        if not name.endswith(".py") or _SKIP.search(name):
            continue
        text = _read(root, name)
        if text is None:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        _walk(project, tree, name)
    return project


def _stem(file: str) -> str:
    stem = Path(file).stem
    return Path(file).parent.name if stem == "__init__" else stem


def _resolve(project: _Project, file: str, expr: str) -> Key | None:
    """The app or router variable ``expr`` names in ``file``: its own, or one imported from another
    module (``users.router`` after ``from .routers import users``, ``users_router`` after
    ``from .users import router as users_router``)."""
    parts = expr.split(".")
    imports = project.imports.get(file, {})
    if len(parts) == 1:
        if (file, parts[0]) in project.routers:
            return file, parts[0]
        module, original = imports.get(parts[0], ("", None))
        var = original or parts[0]
        candidates = [k for k in project.routers if k[1] == var and _stem(k[0]) == module]
    else:
        alias, var = parts[-2], parts[-1]
        module, original = imports.get(alias, (alias, None))
        names = {alias, original or alias, module}
        candidates = [k for k in project.routers if k[1] == var and _stem(k[0]) in names]
    if len(candidates) == 1:
        return candidates[0]
    same = [k for k in candidates if k[0] == file]
    if same:
        return same[0]
    fallback = [k for k in project.routers if k[1] == parts[-1]]
    return fallback[0] if len(fallback) == 1 else None


def _link(project: _Project) -> None:
    for mount in project.mounts:
        owner = _resolve(project, mount.file, mount.owner)
        child = _resolve(project, mount.file, mount.child)
        if owner is not None and child is not None:
            project.links.append((owner, child, mount))


def _chains(project: _Project, key: Key, seen: tuple[Key, ...] = ()) -> list[tuple[str, list[str]]]:
    """Every ``(prefix, dependencies)`` the router ``key`` is reachable through, from an app
    down: a router mounted twice is two routes."""
    own = project.routers.get(key)
    base_prefix = own.prefix if own else ""
    base_deps = list(own.dependencies) if own else []
    parents = [(o, m) for o, c, m in project.links if c == key and o not in seen]
    if (own is not None and own.is_app) or not parents:
        return [(base_prefix, base_deps)]
    out: list[tuple[str, list[str]]] = []
    for parent, mount in parents:
        for prefix, deps in _chains(project, parent, (*seen, key)):
            out.append(
                (
                    _join(_join(prefix, mount.prefix), base_prefix),
                    [*deps, *mount.dependencies, *base_deps],
                )
            )
    return out or [(base_prefix, base_deps)]


def access_text(dependencies: Sequence[str]) -> str:
    """Who may call a route, from its dependency chain."""
    unique = list(dict.fromkeys(dependencies))
    auth = [d for d in unique if _AUTH_WORDS.search(d)]
    if auth:
        return "requires " + " + ".join(auth[:3])
    if unique:
        return "public (dependencies: " + ", ".join(unique[:3]) + ")"
    return "public (no auth dependency)"


@dataclass(frozen=True)
class FastApiFacts:
    entry_points: list[EntryPointFact]
    fields: list[FieldFact]


def is_fastapi(root: Path, code_files: Sequence[str]) -> bool:
    for name in code_files:
        if name.endswith(".py") and not _SKIP.search(name):
            text = _read(root, name) or ""
            if re.search(r"^\s*(from|import)\s+fastapi\b", text, re.MULTILINE):
                return True
    return False


def fastapi_facts(root: Path, code_files: Sequence[str]) -> FastApiFacts:
    """Routes and models of the FastAPI service in ``root`` (empty if there is none)."""
    if not is_fastapi(root, code_files):
        return FastApiFacts([], [])
    project = _parse(root, code_files)
    _link(project)
    endpoints: dict[str, EntryPointFact] = {}
    for route in project.routes:
        key = _resolve(project, route.file, route.owner)
        if key is None:
            continue
        for prefix, inherited in _chains(project, key):
            path = _join(prefix, route.path)
            ident = f"ep:http:{route.method} {path}"
            endpoints.setdefault(
                ident,
                EntryPointFact(
                    id=ident,
                    kind="endpoint",
                    name=f"{route.method} {path}",
                    path=route.file,
                    line=route.line,
                    access=access_text([*inherited, *route.dependencies]),
                    handler=route.handler,
                ),
            )
    fields = [
        FieldFact(
            id=f"fld:{model.name}.{name}",
            entity=model.name,
            name=name,
            type=kind,
            path=model.path,
        )
        for model in project.models.values()
        for name, kind in model.fields
    ]
    return FastApiFacts(list(endpoints.values())[:MAX_ENTRY_POINTS], fields[:MAX_FIELDS])


__all__ = ["FastApiFacts", "access_text", "fastapi_facts", "is_fastapi"]
