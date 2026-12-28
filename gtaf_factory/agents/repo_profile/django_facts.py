"""Facts about a Django / Django REST framework backend, read from the source (no Django needed).

A school-app run showed what an empty profile costs. Its profile listed 111 React components and
no endpoint, no model and no rule at all, so the agents guessed the backend: a story named five
actions of a viewset as "the endpoints" (and noted that one was "assumed to exist"), a second
route was specified for marks that an existing action already changed, and a rule written for
"owner" was added where objects were also created with no owner. These facts replace the guessing:

* ``ep:http:<METHOD> <path>``: every route with the class and method that handle it and who may
  call it (``access``): the class's ``permission_classes``, a ``get_permissions`` override (per
  action), or the project default from ``REST_FRAMEWORK`` (which is *AllowAny* when unset);
* ``fld:<Model>.<field>``: the fields of each model, with the field class;
* ``inv:owner:<Model>.<field>``: a field that says who owns an object (``created_by``, ``owner``,
  ``user``, ...) and is used to scope queries to the current user, with every place that creates
  that model without setting it.

Everything is read with ``ast`` and is a heuristic (a route built in a loop is not seen), so the
agents are told the list can be incomplete. Nothing is invented: each fact points at its file.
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
    InvariantFact,
)

_SKIP = re.compile(
    r"(?:^|/)(?:migrations|tests?|test_[^/]*|conftest\.py|node_modules|venv|\.venv)(?:/|$)"
)
HTTP = ("get", "post", "put", "patch", "delete")
_STD_ACTIONS = {
    "list": ("GET", False),
    "create": ("POST", False),
    "retrieve": ("GET", True),
    "update": ("PUT", True),
    "partial_update": ("PATCH", True),
    "destroy": ("DELETE", True),
}
#: Which standard actions a base class brings.
_BASE_ACTIONS: dict[str, tuple[str, ...]] = {
    "ModelViewSet": tuple(_STD_ACTIONS),
    "ReadOnlyModelViewSet": ("list", "retrieve"),
    "ListModelMixin": ("list",),
    "CreateModelMixin": ("create",),
    "RetrieveModelMixin": ("retrieve",),
    "UpdateModelMixin": ("update", "partial_update"),
    "DestroyModelMixin": ("destroy",),
}
#: HTTP methods a generic view brings.
_GENERIC_METHODS: dict[str, tuple[str, ...]] = {
    "ListAPIView": ("get",),
    "CreateAPIView": ("post",),
    "RetrieveAPIView": ("get",),
    "DestroyAPIView": ("delete",),
    "UpdateAPIView": ("put", "patch"),
    "ListCreateAPIView": ("get", "post"),
    "RetrieveUpdateAPIView": ("get", "put", "patch"),
    "RetrieveDestroyAPIView": ("get", "delete"),
    "RetrieveUpdateDestroyAPIView": ("get", "put", "patch", "delete"),
}
_OWNER_FIELDS = re.compile(
    r"^(created_by|owner|owner_id|user|user_id|author|uploaded_by|submitted_by|teacher|student_user)$"
)
_CREATE_CALLS = frozenset({"create", "get_or_create", "update_or_create"})


def _name(node: ast.AST) -> str:
    """``Foo`` for ``Foo`` and ``mod.Foo`` (the last part of a dotted name); '' otherwise."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _name(node.func)
    return ""


def _names(node: ast.AST | None) -> list[str]:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [n for n in (_name(e) for e in node.elts) if n]
    return []


def _str(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


@dataclass
class _Action:
    name: str
    methods: tuple[str, ...]
    detail: bool
    url_path: str
    line: int


@dataclass
class _View:
    name: str
    path: str
    line: int
    bases: list[str]
    permissions: list[str] | None = None
    get_permissions: list[tuple[tuple[str, ...] | None, list[str]]] | None = None
    handlers: set[str] = field(default_factory=set)
    actions: list[_Action] = field(default_factory=list)
    model: str | None = None
    is_function: bool = False


@dataclass
class _Model:
    name: str
    path: str
    line: int
    fields: list[tuple[str, str]]


def _decorator_actions(node: ast.FunctionDef | ast.AsyncFunctionDef) -> _Action | None:
    for deco in node.decorator_list:
        if isinstance(deco, ast.Call) and _name(deco.func) == "action":
            methods: tuple[str, ...] = ("get",)
            detail = True
            url_path = node.name
            for kw in deco.keywords:
                if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                    values = [_str(e) for e in kw.value.elts]
                    methods = tuple(v.lower() for v in values if v)
                elif kw.arg == "detail" and isinstance(kw.value, ast.Constant):
                    detail = bool(kw.value.value)
                elif kw.arg == "url_path":
                    url_path = _str(kw.value) or url_path
            return _Action(node.name, methods, detail, url_path, node.lineno)
    return None


def _parse_get_permissions(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[tuple[tuple[str, ...] | None, list[str]]]:
    """``(actions or None, classes)`` for each ``return [...]`` of ``get_permissions``."""
    out: list[tuple[tuple[str, ...] | None, list[str]]] = []

    def actions_of(test: ast.AST) -> tuple[str, ...] | None:
        if isinstance(test, ast.Compare) and test.comparators:
            comparator = test.comparators[0]
            if isinstance(comparator, (ast.Tuple, ast.List, ast.Set)):
                values = [_str(e) for e in comparator.elts]
                return tuple(v for v in values if v) or None
            single = _str(comparator)
            return (single,) if single else None
        return None

    def visit(body: Sequence[ast.stmt], actions: tuple[str, ...] | None) -> None:
        for stmt in body:
            if isinstance(stmt, ast.If):
                visit(stmt.body, actions_of(stmt.test) or actions)
                visit(stmt.orelse, None)
            elif isinstance(stmt, ast.Return) and stmt.value is not None:
                if isinstance(stmt.value, (ast.List, ast.Tuple)):
                    out.append((actions, _names(stmt.value)))
                # ``return super().get_permissions()`` falls back to the class attribute

    visit(func.body, None)
    return out


def _class_view(cls: ast.ClassDef, path: str) -> _View:
    view = _View(cls.name, path, cls.lineno, [b for b in (_name(b) for b in cls.bases) if b])
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = _name(stmt.targets[0])
            if target == "permission_classes":
                view.permissions = _names(stmt.value)
            elif target == "queryset":
                value = stmt.value
                while isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute):
                    value = value.func.value  # Model.objects.select_related(...).all()
                if isinstance(value, ast.Attribute) and value.attr == "objects":
                    view.model = _name(value.value) or None
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name == "get_permissions":
                view.get_permissions = _parse_get_permissions(stmt)
            action = _decorator_actions(stmt)
            if action is not None:
                view.actions.append(action)
            elif stmt.name in HTTP or stmt.name in _STD_ACTIONS:
                view.handlers.add(stmt.name)
    return view


def _function_view(func: ast.FunctionDef | ast.AsyncFunctionDef, path: str) -> _View | None:
    """A function view decorated with ``@api_view([...])`` (and maybe ``@permission_classes``)."""
    methods: list[str] = []
    permissions: list[str] | None = None
    for deco in func.decorator_list:
        if isinstance(deco, ast.Call) and _name(deco.func) == "api_view" and deco.args:
            methods = [v.lower() for v in (_str(e) for e in getattr(deco.args[0], "elts", [])) if v]
        elif isinstance(deco, ast.Call) and _name(deco.func) == "permission_classes" and deco.args:
            permissions = _names(deco.args[0])
    if not methods:
        return None
    view = _View(func.name, path, func.lineno, [], permissions, handlers=set(methods))
    view.is_function = True
    return view


@dataclass
class _Project:
    views: dict[str, _View] = field(default_factory=dict)
    models: dict[str, _Model] = field(default_factory=dict)
    default_permissions: list[str] = field(default_factory=list)
    default_authentication: list[str] = field(default_factory=list)
    urls: dict[str, ast.Module] = field(default_factory=dict)  # file -> parsed module
    texts: dict[str, str] = field(default_factory=dict)
    trees: dict[str, ast.Module] = field(default_factory=dict)


def _parse(root: Path, names: Sequence[str]) -> _Project:
    project = _Project()
    for name in names:
        if not name.endswith(".py") or _SKIP.search(name):
            continue
        text = _read(root, name) or ""
        if not text:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        project.texts[name] = text
        project.trees[name] = tree
        if name.endswith("urls.py"):
            project.urls[name] = tree
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                bases = [_name(b) for b in node.bases]
                if any(b.endswith(("Model", "Manager")) and b != "BaseManager" for b in bases):
                    project.models[node.name] = _model(node, name)
                if any(
                    b.endswith(("View", "ViewSet", "Mixin", "APIView")) or b in project.views
                    for b in bases
                ) or any(
                    isinstance(s, ast.Assign) and _name(s.targets[0]) == "permission_classes"
                    for s in node.body
                ):
                    project.views[node.name] = _class_view(node, name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fview = _function_view(node, name)
                if fview is not None:
                    project.views[node.name] = fview
            elif isinstance(node, ast.Assign) and _name(node.targets[0]) == "REST_FRAMEWORK":
                _settings(node.value, project)
    return project


def _settings(value: ast.AST, project: _Project) -> None:
    if not isinstance(value, ast.Dict):
        return
    for key, item in zip(value.keys, value.values, strict=False):
        which = _str(key)
        if which == "DEFAULT_PERMISSION_CLASSES":
            project.default_permissions = [
                name.rsplit(".", 1)[-1] for e in getattr(item, "elts", []) if (name := _str(e))
            ]
        elif which == "DEFAULT_AUTHENTICATION_CLASSES":
            project.default_authentication = [
                name.rsplit(".", 1)[-1] for e in getattr(item, "elts", []) if (name := _str(e))
            ]


def _model(cls: ast.ClassDef, path: str) -> _Model:
    fields: list[tuple[str, str]] = []
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            call = stmt.value
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
                kind = call.func.attr
                if kind.endswith(("Field", "Key")) and isinstance(stmt.targets[0], ast.Name):
                    fields.append((stmt.targets[0].id, kind))
    return _Model(cls.name, path, cls.lineno, fields)


# ----- inheritance ----------------------------------------------------------------------------


def _chain(project: _Project, view: _View, depth: int = 6) -> list[_View]:
    """``view`` and the project classes it inherits from, nearest first."""
    out = [view]
    for base in view.bases:
        parent = project.views.get(base)
        if parent is not None and depth > 0 and parent is not view:
            out += _chain(project, parent, depth - 1)
    return out


def _permissions(project: _Project, view: _View) -> list[str] | None:
    for item in _chain(project, view):
        if item.permissions is not None:
            return item.permissions
    return None


def _all_bases(project: _Project, view: _View) -> set[str]:
    names: set[str] = set()
    for item in _chain(project, view):
        names.update(item.bases)
    return names


def access_text(project: _Project, view: _View, action: str | None) -> str:
    """Who may call ``action`` of ``view``, in words (``IsAuthenticated + IsOwnerOrAdmin``)."""
    override = next((v.get_permissions for v in _chain(project, view) if v.get_permissions), None)
    if override and action is not None:
        for actions, names in override:
            if actions is not None and action in actions:
                return " + ".join(names) or "no permission class"
        fallback = [names for actions, names in override if actions is None]
        if fallback:
            return " + ".join(fallback[0]) or "no permission class"
    declared = _permissions(project, view)
    if declared is not None:
        return " + ".join(declared) if declared else "no permission class (open to everyone)"
    default = project.default_permissions or ["AllowAny"]
    return f"{' + '.join(default)} (the project default, nothing set on the view)"


# ----- routes ---------------------------------------------------------------------------------


def _route(text: str) -> str:
    """A ``path()`` or ``re_path()`` pattern as a readable path piece (``<pk>``)."""
    text = text.lstrip("^").rstrip("$")
    return re.sub(r"\(\?P<(\w+)>[^)]*\)", r"<\1>", text)


def _join(prefix: str, piece: str) -> str:
    return (prefix + _route(piece)).replace("//", "/")


def _module_files(project: _Project) -> dict[str, str]:
    """Dotted module name -> urls file."""
    return {name[:-3].replace("/", "."): name for name in project.urls}


def _find_module(modules: dict[str, str], dotted: str) -> str | None:
    if dotted in modules:
        return modules[dotted]
    for module, file in modules.items():
        if module.endswith("." + dotted) or dotted.endswith("." + module):
            return file
    return None


@dataclass
class _Route:
    path: str
    view: _View
    methods: list[tuple[str, str | None, int]]  # (HTTP method, action name, line)


def _expand_view(
    project: _Project, view: _View, as_view_line: int
) -> list[tuple[str, str | None, int]]:
    bases = _all_bases(project, view)
    methods: list[tuple[str, str | None, int]] = []
    if view.is_function:
        return [(m.upper(), None, view.line) for m in sorted(view.handlers)]
    brought: set[str] = set()
    for base in bases:
        brought.update(_GENERIC_METHODS.get(base, ()))
    for item in _chain(project, view):
        brought.update(h for h in item.handlers if h in HTTP)
    for method in HTTP:
        if method in brought:
            methods.append((method.upper(), method, as_view_line))
    return methods


def _viewset_routes(project: _Project, view: _View, prefix: str, base_path: str) -> list[_Route]:
    bases = _all_bases(project, view)
    supported: list[str] = []
    for base in bases:
        supported += [a for a in _BASE_ACTIONS.get(base, ()) if a not in supported]
    for item in _chain(project, view):
        supported += [h for h in item.handlers if h in _STD_ACTIONS and h not in supported]
    routes: list[_Route] = []
    collection = _join(base_path, prefix + "/")
    detail = _join(collection, "<pk>/")
    for action_name in _STD_ACTIONS:
        if action_name not in supported:
            continue
        method, on_detail = _STD_ACTIONS[action_name]
        url = detail if on_detail else collection
        routes.append(_Route(url, view, [(method, action_name, view.line)]))
    for item in _chain(project, view):
        for action in item.actions:
            url = _join(detail if action.detail else collection, action.url_path + "/")
            routes.append(
                _Route(url, view, [(m.upper(), action.name, action.line) for m in action.methods])
            )
    return routes


def _routers(tree: ast.Module) -> dict[str, list[tuple[str, str]]]:
    """``{router variable: [(prefix, viewset class)]}`` from ``router.register(...)`` calls."""
    registry: dict[str, list[tuple[str, str]]] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "register"
            and isinstance(node.func.value, ast.Name)
            and len(node.args) >= 2
        ):
            prefix = _str(node.args[0])
            viewset = _name(node.args[1])
            if prefix is not None and viewset:
                registry.setdefault(node.func.value.id, []).append((prefix.strip("/"), viewset))
    return registry


def _walk_urls(
    project: _Project,
    modules: dict[str, str],
    file: str,
    prefix: str,
    seen: tuple[str, ...],
) -> list[_Route]:
    tree = project.urls[file]
    routers = _routers(tree)
    routes: list[_Route] = []

    def from_router(var: str, base_path: str) -> None:
        for reg_prefix, viewset in routers.get(var, []):
            view = project.views.get(viewset)
            if view is not None:
                routes.extend(_viewset_routes(project, view, reg_prefix, base_path))

    def handle(entry: ast.AST, base_path: str) -> None:
        if not isinstance(entry, ast.Call) or _name(entry.func) not in ("path", "re_path", "url"):
            return
        if len(entry.args) < 2:
            return
        piece = _str(entry.args[0])
        if piece is None:
            return
        target = entry.args[1]
        here = _join(base_path, piece)
        if isinstance(target, ast.Call) and _name(target.func) == "include" and target.args:
            arg = target.args[0]
            dotted = _str(arg)
            if dotted is None and isinstance(arg, (ast.Tuple, ast.List)) and arg.elts:
                dotted = _str(arg.elts[0])
            if dotted is not None:
                child = _find_module(modules, dotted)
                if child is not None and child not in seen:
                    routes.extend(_walk_urls(project, modules, child, here, (*seen, file)))
            elif isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name):
                from_router(arg.value.id, here)
        elif isinstance(target, ast.Call) and _name(target.func) == "as_view":
            view_name = _name(target.func.value) if isinstance(target.func, ast.Attribute) else ""
            view = project.views.get(view_name)
            if view is not None:
                routes.append(_Route(here, view, _expand_view(project, view, entry.lineno)))
        elif isinstance(target, (ast.Name, ast.Attribute)):
            view = project.views.get(_name(target))
            if view is not None and view.is_function:
                routes.append(_Route(here, view, _expand_view(project, view, entry.lineno)))

    for node in tree.body:
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign) and _name(node.targets[0]) == "urlpatterns":
            targets = [node.value]
        elif isinstance(node, ast.AugAssign) and _name(node.target) == "urlpatterns":
            targets = [node.value]
            if isinstance(node.value, ast.Attribute) and isinstance(node.value.value, ast.Name):
                from_router(node.value.value.id, prefix)
        for value in targets:
            if isinstance(value, (ast.List, ast.Tuple)):
                for entry in value.elts:
                    handle(entry, prefix)
            elif isinstance(value, ast.BinOp):  # [..] + router.urls
                for part in (value.left, value.right):
                    if isinstance(part, (ast.List, ast.Tuple)):
                        for entry in part.elts:
                            handle(entry, prefix)
                    elif isinstance(part, ast.Attribute) and isinstance(part.value, ast.Name):
                        from_router(part.value.id, prefix)
    return routes


def _root_urls(project: _Project, modules: dict[str, str]) -> list[str]:
    """urls files no other urls file includes (the project's own, usually ``config/urls.py``)."""
    included: set[str] = set()
    for file, tree in project.urls.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _name(node.func) == "include" and node.args:
                arg = node.args[0]
                dotted = _str(arg)
                if dotted is None and isinstance(arg, (ast.Tuple, ast.List)) and arg.elts:
                    dotted = _str(arg.elts[0])
                if dotted:
                    child = _find_module(modules, dotted)
                    if child and child != file:
                        included.add(child)
    return sorted(set(project.urls) - included)


# ----- owner fields ---------------------------------------------------------------------------


def _owner_facts(project: _Project) -> list[InvariantFact]:
    """Fields that say who owns an object and scope queries to the user, and the places that create
    that model without setting them."""
    candidates: dict[tuple[str, str], str] = {}
    for model_info in project.models.values():
        for name, _kind in model_info.fields:
            if _OWNER_FIELDS.match(name):
                candidates[(model_info.name, name)] = model_info.path
    if not candidates:
        return []
    used: set[tuple[str, str]] = set()
    for _path, tree in project.trees.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                owners = {kw.arg for kw in node.keywords if kw.arg}
                reads_user = any(
                    "user" in ast.dump(kw.value).lower() for kw in node.keywords if kw.arg
                )
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "filter"
                    and reads_user
                ):
                    for model, name in candidates:
                        if name in owners:
                            used.add((model, name))
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id == "obj":  # has_object_permission(self, request, view, obj)
                    for model, name in candidates:
                        if node.attr == name:
                            used.add((model, name))
    out: list[InvariantFact] = []
    for model, name in sorted(used):
        sites = _creation_sites(project, model)
        missing = [site for site, keys in sites if keys is not None and name not in keys]
        if not missing:
            continue
        total = len(sites)
        out.append(
            InvariantFact(
                id=f"inv:owner:{model}.{name}",
                kind="owner",
                key=f"{model}.{name}",
                statement=(
                    f"{model}.{name} says who owns each {model} (queries scope to the current user "
                    f"with it). {len(missing)} of {total} places that create {model} objects do "
                    f"not set it, so those objects have no owner: a rule that lets only the owner "
                    f"change a {model} locks everyone out of them."
                ),
                evidence_count=total - len(missing),
                total=total,
                examples=missing[:4],
            )
        )
    return out


def _creation_sites(project: _Project, model: str) -> list[tuple[str, set[str] | None]]:
    """``("path:line", keywords or None)`` for each ``Model.objects.create(...)`` / ``Model(...)``
    call. ``None``: the keywords are not known (``**something`` that is not a dict written out)."""
    sites: list[tuple[str, set[str] | None]] = []
    for path, tree in project.trees.items():
        for func in [
            n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]:
            dicts: dict[str, set[str]] = {}
            for stmt in ast.walk(func):
                if (
                    isinstance(stmt, ast.Assign)
                    and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                    and isinstance(stmt.value, ast.Dict)
                ):
                    dicts[stmt.targets[0].id] = {k for k in (_str(x) for x in stmt.value.keys) if k}
            for call in [n for n in ast.walk(func) if isinstance(n, ast.Call)]:
                if not _is_creation(call, model):
                    continue
                keys: set[str] | None = {kw.arg for kw in call.keywords if kw.arg}
                for kw in call.keywords:
                    if kw.arg is None:  # **something
                        spread = kw.value.id if isinstance(kw.value, ast.Name) else None
                        if spread in dicts and keys is not None:
                            keys |= dicts[spread]
                        else:
                            keys = None
                sites.append((f"{path}:{call.lineno}", keys))
    return sites


def _is_creation(call: ast.Call, model: str) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id == model
    if isinstance(func, ast.Attribute) and func.attr in _CREATE_CALLS:
        owner = func.value
        return (
            isinstance(owner, ast.Attribute)
            and owner.attr == "objects"
            and _name(owner.value) == model
        )
    return False


# ----- all of it ------------------------------------------------------------------------------


@dataclass(frozen=True)
class DjangoFacts:
    entry_points: list[EntryPointFact]
    fields: list[FieldFact]
    invariants: list[InvariantFact]


def is_django(code_files: Sequence[str]) -> bool:
    return any(name.endswith("urls.py") for name in code_files) and any(
        name.endswith(("manage.py", "settings.py", "wsgi.py", "asgi.py")) for name in code_files
    )


def django_facts(root: Path, code_files: Sequence[str]) -> DjangoFacts:
    """Routes, models and owner invariants of the Django project in ``root`` (empty if none)."""
    if not is_django(code_files):
        return DjangoFacts([], [], [])
    project = _parse(root, code_files)
    modules = _module_files(project)
    routes: list[_Route] = []
    for file in _root_urls(project, modules):
        routes += _walk_urls(project, modules, file, "/", ())
    endpoints: dict[str, EntryPointFact] = {}
    for route in routes:
        for method, action, _line in route.methods:
            handler = f"{route.view.name}.{action}" if action else route.view.name
            ident = f"ep:http:{method} {route.path}"
            endpoints.setdefault(
                ident,
                EntryPointFact(
                    id=ident,
                    kind="endpoint",
                    name=f"{method} {route.path}",
                    path=route.view.path,
                    line=route.view.line,
                    access=access_text(project, route.view, action),
                    handler=handler,
                ),
            )
    fields: list[FieldFact] = []
    for model in project.models.values():
        for name, kind in model.fields:
            fields.append(
                FieldFact(
                    id=f"fld:{model.name}.{name}",
                    entity=model.name,
                    name=name,
                    type=kind,
                    path=model.path,
                )
            )
    return DjangoFacts(
        entry_points=list(endpoints.values())[:MAX_ENTRY_POINTS],
        fields=fields[:MAX_FIELDS],
        invariants=_owner_facts(project),
    )


__all__ = ["DjangoFacts", "access_text", "django_facts", "is_django"]
