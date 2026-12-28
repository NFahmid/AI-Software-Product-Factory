"""The access probe: the report's comparison, the host check around it and a real Django project."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gtaf_factory.factory_common.access_probe import BEGIN, END, compare
from gtaf_factory.schemas.ci_result import CheckStatus
from gtaf_factory.validation_engine.checks.access_probe import (
    RULE_CLOSED,
    RULE_OPEN,
    RULE_OPENED,
    access_probe_check,
    findings_from,
    has_django_project,
    parse_output,
    write_base_tree,
)
from gtaf_factory.validation_engine.checks.gates import GateMode
from tests.quality.support import commit, git, write

ROLES = ["anonymous", "admin", "teacher", "student", "other_teacher"]


def statuses(anonymous: object, student: object = 200, teacher: object = 200) -> dict[str, object]:
    return {
        "anonymous": anonymous,
        "admin": 200,
        "teacher": teacher,
        "student": student,
        "other_teacher": teacher,
    }


GET = "GET /api/notes/"
PUBLISH = "POST /api/notes/<pk>/publish/"


def head_base(head: dict[str, dict[str, object]], base: dict[str, dict[str, object]] | None):
    h = {"routes": head, "roles": ROLES, "objects": 1}
    b = None if base is None else {"routes": base, "roles": ROLES, "objects": 1}
    return compare(h, b)


# ----- the comparison ------------------------------------------------------------------------


def test_a_role_the_base_refused_and_the_branch_answers_is_a_loosened_route() -> None:
    report = head_base({GET: statuses(200, student=200)}, {GET: statuses(200, student=403)})

    assert report["changed"] == [
        {"route": GET, "role": "student", "before": 403, "after": 200, "direction": "loosened"}
    ]


def test_a_role_the_base_let_in_and_the_branch_refuses_is_a_tightened_route() -> None:
    report = head_base({GET: statuses(401, teacher=403)}, {GET: statuses(200, teacher=200)})

    assert {(c["role"], c["direction"]) for c in report["changed"]} == {
        ("anonymous", "tightened"),
        ("teacher", "tightened"),
        ("other_teacher", "tightened"),
    }


def test_a_different_status_that_is_not_a_change_of_access_is_not_reported() -> None:
    report = head_base({GET: statuses(401, student=404)}, {GET: statuses(403, student=200)})

    assert report["changed"] == []


def test_a_crash_answers_nothing_about_access() -> None:
    report = head_base({GET: statuses("error")}, {GET: statuses(403)})

    assert not any(c["role"] == "anonymous" for c in report["changed"])
    assert report["open"] == []


def test_routes_the_change_added_are_listed_with_their_answers() -> None:
    report = head_base({GET: statuses(401), PUBLISH: statuses(401)}, {GET: statuses(401)})

    assert [n["route"] for n in report["new"]] == [PUBLISH]


def test_a_route_that_changes_data_and_answers_anyone_is_open_unless_it_is_a_login() -> None:
    report = head_base(
        {PUBLISH: statuses(404), "POST /api/auth/login/": statuses(200), GET: statuses(200)},
        {PUBLISH: statuses(404), "POST /api/auth/login/": statuses(200), GET: statuses(200)},
    )

    assert [o["route"] for o in report["open"]] == [PUBLISH]
    assert report["open"][0]["base_anonymous"] == 404 and not report["open"][0]["is_new"]


def test_without_a_base_only_the_open_routes_are_reported() -> None:
    report = head_base({PUBLISH: statuses(200)}, None)

    assert report["compared_with_base"] is False
    assert report["changed"] == [] and len(report["open"]) == 1


# ----- findings --------------------------------------------------------------------------------


def test_the_findings_say_which_roles_were_let_in_and_which_were_shut_out() -> None:
    report = head_base(
        {GET: statuses(200, student=200), PUBLISH: statuses(401, teacher=403)},
        {GET: statuses(200, student=403), PUBLISH: statuses(200, teacher=200)},
    )

    findings = findings_from(report, blocking=False)

    by_rule = {f.rule: f for f in findings}
    assert by_rule[RULE_OPENED].path == GET and "student" in by_rule[RULE_OPENED].message
    assert by_rule[RULE_CLOSED].path == PUBLISH and "teacher" in by_rule[RULE_CLOSED].message
    assert not any(f.blocking for f in findings)


def test_only_a_new_open_route_blocks_when_the_gate_blocks() -> None:
    report = head_base(
        {GET: statuses(401), PUBLISH: statuses(200), "PUT /api/notes/new/": statuses(200)},
        {GET: statuses(401), PUBLISH: statuses(200)},
    )

    opens = [f for f in findings_from(report, blocking=True) if f.rule == RULE_OPEN]

    assert {(f.path, f.blocking) for f in opens} == {
        (PUBLISH, False),
        ("PUT /api/notes/new/", True),
    }
    assert opens[0].path == "PUT /api/notes/new/"  # a new one is listed before an old one


def test_more_open_routes_than_the_cap_are_summarised() -> None:
    routes = {f"POST /api/r{i}/": statuses(200) for i in range(12)}

    findings = findings_from(head_base(routes, routes), blocking=False)

    assert len(findings) == 9 and findings[-1].path == "4 more routes"


# ----- the script's output -------------------------------------------------------------------


def test_the_report_is_read_from_between_the_markers() -> None:
    text = "noise\n" + BEGIN + json.dumps({"routes": 3}) + END + "\nmore"

    assert parse_output(text) == {"routes": 3}
    assert parse_output("nothing") is None
    assert parse_output(BEGIN + "{broken" + END) is None


# ----- the host check -------------------------------------------------------------------------


def repo_with(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo, git(repo, "rev-parse", "HEAD")


def runner_answering(report: dict[str, object] | None, calls: list[list[str]] | None = None):
    def run(argv: list[str], workspace: Path) -> tuple[int | None, str]:
        if calls is not None:
            calls.append(argv)
        return 0, ("" if report is None else BEGIN + json.dumps(report) + END)

    return run


def test_a_repository_without_django_adds_nothing(tmp_path: Path) -> None:
    repo, base = repo_with(tmp_path, {"app.py": "x = 1\n"})
    check = access_probe_check(
        run_in_sandbox=runner_answering({}), base_branch=None, base_candidates=[base]
    )

    assert not has_django_project(repo)
    assert check is not None and check(repo) is None


def test_the_gate_off_or_no_sandbox_gives_no_check() -> None:
    assert access_probe_check(run_in_sandbox=None, base_branch=None) is None
    assert (
        access_probe_check(run_in_sandbox=runner_answering({}), base_branch=None, mode=GateMode.OFF)
        is None
    )


def test_the_script_and_the_base_files_are_placed_for_the_sandbox_and_removed(
    tmp_path: Path,
) -> None:
    repo, base = repo_with(tmp_path, {"backend/manage.py": "# base\n", "backend/a.py": "A = 1\n"})
    commit(repo, {"backend/a.py": "A = 2\n"})
    calls: list[list[str]] = []
    seen: dict[str, str] = {}

    def run(argv: list[str], workspace: Path) -> tuple[int | None, str]:
        calls.append(argv)
        tree = workspace / ".git" / "ai-factory" / "base-tree" / "backend" / "a.py"
        seen["base"] = tree.read_text(encoding="utf-8")
        seen["script"] = str((workspace / ".git" / "ai-factory" / "access_probe.py").is_file())
        return 0, BEGIN + json.dumps(
            head_base({PUBLISH: statuses(401)}, {PUBLISH: statuses(401)})
        ) + END

    check = access_probe_check(run_in_sandbox=run, base_branch=None, base_candidates=[base])
    produced = check(repo)

    assert calls[0][:2] == ["python3", ".git/ai-factory/access_probe.py"]
    assert "--base-tree" in calls[0]
    assert seen == {"base": "A = 1\n", "script": "True"}
    assert not (repo / ".git" / "ai-factory" / "base-tree").exists()
    assert produced is not None and produced[0].status is CheckStatus.PASSED


def test_findings_make_an_advisory_failed_row_with_the_structured_findings(tmp_path: Path) -> None:
    repo, base = repo_with(tmp_path, {"manage.py": "# base\n"})
    report = head_base({PUBLISH: statuses(200)}, {PUBLISH: statuses(200)})
    check = access_probe_check(
        run_in_sandbox=runner_answering(report), base_branch=None, base_candidates=[base]
    )

    result, found = check(repo)  # type: ignore[misc]

    assert result.name == "access-probe" and not result.required
    assert result.status is CheckStatus.FAILED
    assert "AP-03" in result.failure_reason and "advisory" in result.failure_reason
    assert [f["rule"] for f in found] == ["AP-03"]


def test_blocking_mode_makes_the_check_required(tmp_path: Path) -> None:
    repo, base = repo_with(tmp_path, {"manage.py": "# base\n"})
    report = head_base({PUBLISH: statuses(200)}, {})
    check = access_probe_check(
        run_in_sandbox=runner_answering(report),
        base_branch=None,
        base_candidates=[base],
        mode=GateMode.BLOCKING,
    )

    result, found = check(repo)  # type: ignore[misc]

    assert result.required and found[0]["blocking"] is True


@pytest.mark.parametrize(
    "answer",
    [None, {"error": "no DJANGO_SETTINGS_MODULE found"}, {"error": "branch: ImportError: django"}],
)
def test_a_project_the_probe_cannot_set_up_is_skipped_not_failed(
    tmp_path: Path, answer: dict[str, object] | None
) -> None:
    repo, base = repo_with(tmp_path, {"manage.py": "# base\n"})
    check = access_probe_check(
        run_in_sandbox=runner_answering(answer), base_branch=None, base_candidates=[base]
    )

    result, found = check(repo)  # type: ignore[misc]

    assert result.status is CheckStatus.SKIPPED and not result.required and found == []
    assert "could not set the project up" in result.failure_reason


def test_a_sandbox_that_raises_is_skipped_not_failed(tmp_path: Path) -> None:
    repo, base = repo_with(tmp_path, {"manage.py": "# base\n"})

    def boom(argv: list[str], workspace: Path) -> tuple[int | None, str]:
        raise RuntimeError("docker is gone")

    check = access_probe_check(run_in_sandbox=boom, base_branch=None, base_candidates=[base])

    result, _ = check(repo)  # type: ignore[misc]

    assert result.status is CheckStatus.SKIPPED


def test_the_base_files_are_exactly_the_commit(tmp_path: Path) -> None:
    repo, base = repo_with(tmp_path, {"a.txt": "one\n"})
    commit(repo, {"a.txt": "two\n", "b.txt": "new\n"})
    tree = tmp_path / "tree"

    assert write_base_tree(repo, base, tree)
    assert (tree / "a.txt").read_text() == "one\n" and not (tree / "b.txt").exists()
    assert not write_base_tree(repo, "0" * 40, tree)


# ----- a real Django project ------------------------------------------------------------------


def _django_python() -> str | None:
    """An interpreter with Django and DRF: $ACCESS_PROBE_PYTHON, else this one."""
    candidates = [os.environ.get("ACCESS_PROBE_PYTHON"), sys.executable]
    for python in filter(None, candidates):
        done = subprocess.run(
            [python, "-c", "import django, rest_framework"], capture_output=True, check=False
        )
        if done.returncode == 0:
            return python
    return None


DJANGO_PYTHON = _django_python()

SETTINGS = """\
SECRET_KEY = "x"
DEBUG = False
ALLOWED_HOSTS = ["*"]
INSTALLED_APPS = [
    "django.contrib.auth", "django.contrib.contenttypes", "rest_framework", "notes",
]
AUTH_USER_MODEL = "notes.User"
ROOT_URLCONF = "proj.urls"
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": "db.sqlite3"}}
MIDDLEWARE = []
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
REST_FRAMEWORK = {"DEFAULT_AUTHENTICATION_CLASSES": [], "UNAUTHENTICATED_USER": None}
"""

MODELS = """\
from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    role = models.CharField(
        max_length=20,
        choices=[("student", "s"), ("teacher", "t"), ("admin", "a")],
        default="student",
    )


class Note(models.Model):
    title = models.CharField(max_length=50, default="t")
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, null=True)
"""

VIEWS = """\
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from .models import Note


class NoteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Note
        fields = ["id", "title"]


class NoteViewSet(viewsets.ModelViewSet):
    queryset = Note.objects.all()
    serializer_class = NoteSerializer
    permission_classes = [{LIST_PERMISSION}]

    @action(detail=True, methods=["post"], permission_classes=[{PUBLISH_PERMISSION}])
    def publish(self, request, pk=None):
        return Response({"ok": True})
"""

URLS = """\
from django.urls import include, path
from rest_framework.routers import DefaultRouter

from notes.views import NoteViewSet

router = DefaultRouter()
router.register("notes", NoteViewSet, basename="note")
urlpatterns = [path("api/", include(router.urls))]
"""


def django_project(list_permission: str, publish_permission: str) -> dict[str, str]:
    return {
        "manage.py": (
            "import os\nos.environ.setdefault('DJANGO_SETTINGS_MODULE', 'proj.settings')\n"
        ),
        "proj/__init__.py": "",
        "proj/settings.py": SETTINGS,
        "proj/urls.py": URLS,
        "notes/__init__.py": "",
        "notes/models.py": MODELS,
        "notes/views.py": VIEWS.replace("{LIST_PERMISSION}", list_permission).replace(
            "{PUBLISH_PERMISSION}", publish_permission
        ),
    }


needs_django = pytest.mark.skipif(
    DJANGO_PYTHON is None, reason="no interpreter with Django and DRF (set ACCESS_PROBE_PYTHON)"
)


def local_sandbox(argv: list[str], workspace: Path) -> tuple[int | None, str]:
    """Run the probe here, with the interpreter that has Django, standing in for the sandbox."""
    assert DJANGO_PYTHON is not None
    done = subprocess.run(
        [DJANGO_PYTHON, *argv[1:]],
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env={k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"},
    )
    return done.returncode, done.stdout


@needs_django
def test_the_probe_finds_what_a_change_opened_and_what_it_closed(tmp_path: Path) -> None:
    repo, base = repo_with(tmp_path, django_project("IsAuthenticated", "AllowAny"))
    commit(repo, django_project("AllowAny", "IsAuthenticated"))
    check = access_probe_check(
        run_in_sandbox=local_sandbox, base_branch=None, base_candidates=[base]
    )

    result, found = check(repo)  # type: ignore[misc]

    assert result.status is CheckStatus.FAILED, result.stdout
    by = {(f["rule"], f["path"]): f for f in found}
    assert (RULE_OPENED, "GET /api/notes/") in by
    assert "anonymous" in by[(RULE_OPENED, "GET /api/notes/")]["message"]
    assert (RULE_CLOSED, "POST /api/notes/<pk>/publish/") in by


@needs_django
def test_the_probe_reports_a_sibling_action_the_change_left_open(tmp_path: Path) -> None:
    repo, base = repo_with(tmp_path, django_project("AllowAny", "AllowAny"))
    check = access_probe_check(
        run_in_sandbox=local_sandbox, base_branch=None, base_candidates=[base]
    )

    result, found = check(repo)  # type: ignore[misc]

    opens = {f["path"] for f in found if f["rule"] == RULE_OPEN}
    assert {"POST /api/notes/", "POST /api/notes/<pk>/publish/"} <= opens, result.stdout


@needs_django
def test_a_protected_project_has_nothing_to_report(tmp_path: Path) -> None:
    repo, base = repo_with(tmp_path, django_project("IsAuthenticated", "IsAuthenticated"))
    check = access_probe_check(
        run_in_sandbox=local_sandbox, base_branch=None, base_candidates=[base]
    )

    result, found = check(repo)  # type: ignore[misc]

    assert result.status is CheckStatus.PASSED, result.stdout
    assert found == []


def test_the_probe_script_imports_without_django() -> None:
    assert importlib.util.find_spec("gtaf_factory.factory_common.access_probe") is not None
