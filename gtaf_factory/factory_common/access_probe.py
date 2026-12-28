"""Who can call what: probe every route of a Django project as each kind of user.

This file is copied into the repository's checkout (``.git/ai-factory/access_probe.py``) and run in
the sandbox with the project's own Python and Django, like the UI self-check; it uses only the
standard library, Django and (when the project has it) Django REST framework.

Reading the code cannot tell what a route answers. Four merge requests of a school-app evaluation
protected what their story named and the tests they wrote passed; the routes they left open, the
read that a student lost, the copy nobody owned were found only by sending requests. The probe
sends them: for every route it creates users for each role of the project's user model (plus a
second user of the owner role), best-effort objects for the routes that take an id, and sends the
route's methods as anonymous and as each user, in a throwaway in-memory SQLite database. It does
this for the branch and for the commit it started from, and reports

* ``changed``: a route that now refuses (401/403) someone it let in, or lets in someone it refused;
* ``open``: a route that changes data and still answers an anonymous request;
* ``new``: routes the change added, with what each answers.

Usage (the CI check does this)::

    python .git/ai-factory/access_probe.py --root . --base-tree .git/ai-factory/base-tree

It prints one JSON object between the markers ``ACCESS_PROBE_BEGIN`` and ``ACCESS_PROBE_END``.
Nothing is written to the repository. The base commit's files are put in ``--base-tree`` by the
caller (``git archive`` on the host: the sandbox needs no git).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

BEGIN = "ACCESS_PROBE_BEGIN"
END = "ACCESS_PROBE_END"
REFUSED = (401, 403, 302)
MUTATING = ("POST", "PUT", "PATCH", "DELETE")
DUMMY_UUID = "00000000-0000-4000-8000-000000000001"
OWNER_ROLES = ("teacher", "owner", "author", "creator", "editor", "member", "user")
OWNER_FIELDS = re.compile(
    r"^(created_by|owner|user|author|uploaded_by|submitted_by|teacher|student_user)(_id)?$"
)
SKIP_ROUTES = re.compile(r"^(admin|media|static|__debug__|schema|docs|swagger|redoc)(/|$)")
#: Routes that are public on purpose; reported as open to anonymous only if they change data.
PUBLIC_WORDS = re.compile(
    r"login|register|signup|sign-up|refresh|logout|token|health|ping|ws-ticket"
)


# ----- finding the project ----------------------------------------------------------------------


def find_project(root: Path) -> Path | None:
    """The folder with ``manage.py`` (the root, else the shallowest one below it)."""
    if (root / "manage.py").is_file():
        return root
    found = sorted(
        (p.parent for p in root.glob("*/manage.py")), key=lambda p: (len(p.parts), str(p))
    ) or sorted((p.parent for p in root.glob("*/*/manage.py")), key=lambda p: str(p))
    return found[0] if found else None


def settings_module(project: Path) -> str | None:
    env = os.environ.get("DJANGO_SETTINGS_MODULE")
    if env:
        return env
    text = (project / "manage.py").read_text(encoding="utf-8", errors="replace")
    match = re.search(r"DJANGO_SETTINGS_MODULE['\"],\s*['\"]([\w.]+)['\"]", text)
    return match.group(1) if match else None


# ----- the matrix of one tree ----------------------------------------------------------------


def _piece(pattern: Any) -> str:
    text = str(pattern)
    if text.startswith("^") or "(?P<" in text:
        text = text.lstrip("^").rstrip("$")
        text = re.sub(r"\(\?P<(\w+)>[^)]*\)", r"<\1>", text)
    return text


def _walk(patterns: Any, prefix: str = "") -> Any:
    from django.urls import URLPattern, URLResolver

    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            yield from _walk(pattern.url_patterns, prefix + _piece(pattern.pattern))
        elif isinstance(pattern, URLPattern):
            yield prefix + _piece(pattern.pattern), pattern


def _methods(callback: Any) -> list[str]:
    actions = getattr(callback, "actions", None)
    if actions:
        return sorted(m.upper() for m in actions)
    cls = getattr(callback, "cls", None) or getattr(callback, "view_class", None)
    if cls is not None:
        names = getattr(cls, "http_method_names", ())
        return sorted(
            m.upper() for m in names if m not in ("options", "head", "trace") and hasattr(cls, m)
        )
    return ["GET"]


def _model_of(callback: Any) -> Any:
    cls = getattr(callback, "cls", None) or getattr(callback, "view_class", None)
    queryset = getattr(cls, "queryset", None)
    if queryset is not None:
        return queryset.model
    serializer = getattr(cls, "serializer_class", None)
    return getattr(getattr(serializer, "Meta", None), "model", None)


def _filler(model: Any, owner: Any, users: dict[str, Any], depth: int = 0) -> Any:
    """Create one ``model`` instance with plausible values (``None`` when it cannot be done)."""
    from django.db import models, transaction

    if depth > 3:
        return None
    values: dict[str, Any] = {}
    for field in model._meta.concrete_fields:
        if field.primary_key and (field.has_default() or field.auto_created):
            continue
        if field.has_default() or field.null or getattr(field, "auto_now", False):
            if OWNER_FIELDS.match(field.name) and owner is not None and not field.is_relation:
                values[field.attname] = owner.pk
            elif OWNER_FIELDS.match(field.name) and owner is not None and field.is_relation:
                values[field.name] = owner
            continue
        if field.auto_created or getattr(field, "auto_now_add", False):
            continue
        if field.choices:
            values[field.name] = field.choices[0][0]
        elif field.is_relation and field.many_to_one or field.one_to_one:
            related = field.related_model
            user_model = type(owner) if owner is not None else None
            if user_model is not None and related is user_model:
                values[field.name] = owner
            else:
                made = _filler(related, owner, users, depth + 1) or related.objects.first()
                if made is None:
                    return None
                values[field.name] = made
        elif isinstance(field, (models.FileField, models.ImageField)):
            return None
        elif isinstance(field, models.UUIDField):
            values[field.name] = uuid.uuid4()
        elif isinstance(field, models.BooleanField):
            values[field.name] = False
        elif isinstance(field, (models.IntegerField, models.FloatField, models.DecimalField)):
            values[field.name] = 1
        elif isinstance(field, models.DateTimeField):
            from django.utils import timezone

            values[field.name] = timezone.now()
        elif isinstance(field, models.DateField):
            from django.utils import timezone

            values[field.name] = timezone.now().date()
        elif isinstance(field, models.JSONField):
            values[field.name] = {}
        else:
            values[field.name] = f"probe-{uuid.uuid4().hex[:8]}"[
                : getattr(field, "max_length", 30) or 30
            ]
    try:
        with transaction.atomic():
            return model.objects.create(**values)
    except Exception:  # noqa: BLE001 - a model the probe cannot fill is probed with dummy ids
        return None


def _params(route: str, instance: Any) -> str:
    def value(match: re.Match[str]) -> str:
        converter, _, name = match.group(1).rpartition(":")
        if instance is not None and (name in ("pk", "id") or name.endswith("_id")):
            return str(instance.pk)
        return DUMMY_UUID if converter == "uuid" else ("1" if converter == "int" else "x")

    return "/" + re.sub(r"<([^>]+)>", value, route).lstrip("/")


def run_matrix(project: Path, settings: str) -> dict[str, Any]:
    """``{"routes": {"METHOD route": {role: status}}, "roles": [...], "objects": n}``."""
    os.chdir(project)
    sys.path.insert(0, str(project))
    scratch = Path(tempfile.mkdtemp(prefix="probe-settings-"))
    (scratch / "probe_settings.py").write_text(
        f"from {settings} import *  # noqa\n"
        "DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}\n"
        "CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}\n"
        "ALLOWED_HOSTS = ['*']\nSECURE_SSL_REDIRECT = False\nDEBUG = False\n"
        "CELERY_TASK_ALWAYS_EAGER = True\nCELERY_BROKER_URL = 'memory://'\n"
        "try:\n    import channels  # noqa\n"
        "    CHANNEL_LAYERS = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}\n"
        "except ImportError:\n    pass\n",
        encoding="utf-8",
    )
    sys.path.insert(0, str(scratch))
    os.environ["DJANGO_SETTINGS_MODULE"] = "probe_settings"
    import django

    django.setup()
    from django.contrib.auth import get_user_model
    from django.db import connection
    from django.test.utils import setup_test_environment
    from django.urls import get_resolver

    setup_test_environment()
    connection.creation.create_test_db(verbosity=0, autoclobber=True)
    try:
        from rest_framework.test import APIClient

        make_client: Any = APIClient
    except ImportError:  # plain Django: a session login does the same job
        from django.test import Client

        make_client = Client

    user_model = get_user_model()
    role_field = next((f for f in user_model._meta.fields if f.name == "role" and f.choices), None)
    roles = [c[0] for c in role_field.choices] if role_field else ["user", "staff", "superuser"]
    owner_role = next(
        (r for r in OWNER_ROLES if r in roles), next((r for r in roles if r != "admin"), roles[0])
    )
    users: dict[str, Any] = {}
    for role in roles:
        extra: dict[str, Any] = {}
        if role_field:
            extra["role"] = role
        elif role in ("staff", "superuser"):
            extra["is_staff"] = True
            extra["is_superuser"] = role == "superuser"
        users[role] = user_model.objects.create_user(
            username=f"probe_{role}", password="probe-pass-1", **extra
        )
    users[f"other_{owner_role}"] = user_model.objects.create_user(
        username=f"probe_other_{owner_role}",
        password="probe-pass-1",
        **({"role": owner_role} if role_field else {}),
    )
    owner = users[owner_role]
    clients: dict[str, Any] = {"anonymous": make_client()}
    for name, user in users.items():
        client = make_client()
        if hasattr(client, "force_authenticate"):
            client.force_authenticate(user=user)
        else:
            client.force_login(user)
        clients[name] = client

    instances: dict[Any, Any] = {}
    routes: dict[str, dict[str, Any]] = {}
    for route, pattern in _walk(get_resolver().url_patterns):
        if SKIP_ROUTES.match(route) or "<format>" in route:
            continue
        model = _model_of(pattern.callback)
        instance = None
        if model is not None and "<" in route:
            if model not in instances:
                instances[model] = _filler(model, owner, users)
            instance = instances[model]
        url = _params(route, instance)
        for method in _methods(pattern.callback):
            statuses: dict[str, Any] = {}
            for who, client in clients.items():
                try:
                    response = client.generic(
                        method, url, data="{}", content_type="application/json"
                    )
                    statuses[who] = response.status_code
                except Exception:  # noqa: BLE001 - a crash is an answer too
                    statuses[who] = "error"
            routes[f"{method} /{route.lstrip('/')}"] = statuses
    return {
        "routes": routes,
        "roles": list(clients),
        "owner_role": owner_role,
        "objects": sum(1 for v in instances.values() if v is not None),
    }


# ----- base against branch ----------------------------------------------------------------------


def _refused(status: Any) -> bool:
    return status in REFUSED


def compare(head: dict[str, Any], base: dict[str, Any] | None) -> dict[str, Any]:
    """The differences between the two matrices, and the mutating routes still open to anyone."""
    changed: list[dict[str, Any]] = []
    new: list[dict[str, Any]] = []
    open_routes: list[dict[str, Any]] = []
    base_routes = (base or {}).get("routes", {})
    for key, statuses in head["routes"].items():
        method, _, route = key.partition(" ")
        if method in MUTATING and not PUBLIC_WORDS.search(route):
            anonymous = statuses.get("anonymous")
            if isinstance(anonymous, int) and anonymous not in REFUSED:
                was = base_routes.get(key, {}).get("anonymous") if base else None
                open_routes.append(
                    {
                        "route": key,
                        "anonymous": anonymous,
                        "base_anonymous": was,
                        "is_new": base is not None and key not in base_routes,
                    }
                )
        if base is None:
            continue
        before = base_routes.get(key)
        if before is None:
            new.append({"route": key, "statuses": statuses})
            continue
        for who, status in statuses.items():
            old = before.get(who)
            if not isinstance(old, int) or not isinstance(status, int):
                continue
            if old == status or _refused(old) == _refused(status):
                continue
            changed.append(
                {
                    "route": key,
                    "role": who,
                    "before": old,
                    "after": status,
                    "direction": "tightened" if _refused(status) else "loosened",
                }
            )
    return {
        "routes": len(head["routes"]),
        "roles": head["roles"],
        "objects": head["objects"],
        "compared_with_base": base is not None,
        "changed": changed,
        "new": new,
        "open": open_routes,
    }


def _phase(project: Path, out: Path) -> int:
    settings = settings_module(project)
    if settings is None:
        out.write_text(json.dumps({"error": "no DJANGO_SETTINGS_MODULE found"}))
        return 2
    try:
        out.write_text(json.dumps(run_matrix(project, settings), default=str))
    except Exception as exc:  # noqa: BLE001 - reported, the caller decides what it means
        out.write_text(json.dumps({"error": f"{type(exc).__name__}: {str(exc)[:300]}"}))
        return 3
    return 0


def _run_phase(project: Path, timeout: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="probe-out-") as scratch:
        out = Path(scratch) / "matrix.json"
        try:
            subprocess.run(
                [
                    sys.executable,
                    os.path.abspath(__file__),
                    "--phase",
                    "--project",
                    str(project),
                    "--out",
                    str(out),
                ],
                timeout=timeout,
                check=False,
                capture_output=True,
            )
        except subprocess.TimeoutExpired:
            return {"error": f"timed out after {timeout}s"}
        if not out.is_file():
            return {"error": "the probe produced no result"}
        return json.loads(out.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".")
    parser.add_argument("--base-tree", default="")
    parser.add_argument("--project", default="")
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--phase", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--out", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.phase:
        return _phase(Path(args.project), Path(args.out))
    root = Path(args.root).resolve()
    project = (root / args.project) if args.project else find_project(root)
    if project is None or not (project / "manage.py").is_file():
        print(BEGIN + json.dumps({"error": "no Django project (manage.py) found"}) + END)
        return 0
    head = _run_phase(project, args.timeout)
    if "error" in head:
        print(BEGIN + json.dumps({"error": f"branch: {head['error']}"}) + END)
        return 0
    base: dict[str, Any] | None = None
    note = ""
    if args.base_tree:
        tree = Path(args.base_tree).resolve()
        relative = project.relative_to(root)
        if (tree / relative / "manage.py").is_file():
            found = _run_phase(tree / relative, args.timeout)
            if "error" in found:
                note = f"the base commit could not be probed ({found['error']})"
            else:
                base = found
        else:
            note = "the base commit has no Django project at this path"
    result = compare(head, base)
    if note:
        result["note"] = note
    print(BEGIN + json.dumps(result) + END)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
