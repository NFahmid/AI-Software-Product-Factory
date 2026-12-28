"""A Django REST project's routes, who may call them, its models and its owner fields."""

from __future__ import annotations

from pathlib import Path

import pytest

from gtaf_factory.agents.repo_profile.django_facts import django_facts, is_django
from gtaf_factory.agents.repo_profile.grounding import collect_grounding, render_grounding

SETTINGS = """\
REST_FRAMEWORK = {
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.AllowAny"],
    "DEFAULT_AUTHENTICATION_CLASSES": ["apps.auth.backends.JWTAuthentication"],
}
"""

ROOT_URLS = """\
from django.urls import include, path
from rest_framework.routers import DefaultRouter

router = DefaultRouter()

urlpatterns = [
    path("api/", include(router.urls)),
    path("api/", include("apps.shop.urls")),
    path("api/reports/", include("apps.reports.urls")),
]
"""

SHOP_URLS = """\
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import ItemViewSet, OrderListCreateView, NoteView, health

router = DefaultRouter()
router.register(r"items", ItemViewSet, basename="item")

urlpatterns = [
    path("", include(router.urls)),
    path("orders/", OrderListCreateView.as_view(), name="orders"),
    path("orders/<int:pk>/note/", NoteView.as_view()),
    path("health/", health),
]
"""

SHOP_VIEWS = """\
from rest_framework import generics, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.views import APIView
from .models import Item, Order
from .permissions import IsOwnerOrAdmin


class ItemViewSet(viewsets.ModelViewSet):
    queryset = Item.objects.all()

    def get_permissions(self):
        if self.action in ("update", "partial_update", "destroy"):
            return [IsAuthenticated(), IsOwnerOrAdmin()]
        if self.action == "publish":
            return [IsAuthenticated()]
        return super().get_permissions()

    def get_queryset(self):
        qs = Item.objects.all()
        if self.request.query_params.get("mine"):
            qs = qs.filter(created_by=self.request.user.id)
        return qs

    @action(detail=True, methods=["post"])
    def publish(self, request, pk=None):
        return None

    @action(detail=True, methods=["post"])
    def copy(self, request, pk=None):
        draft = {"title": "copy", "price": 1}
        return Item.objects.create(**draft)

    @action(detail=False, methods=["get"], url_path="search-all")
    def search(self, request):
        return None


class OrderListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsAuthenticated]


class NoteView(APIView):
    def get(self, request, pk):
        return None

    def put(self, request, pk):
        return None


@api_view(["GET"])
@permission_classes([AllowAny])
def health(request):
    return None


def make_item(user):
    return Item.objects.create(title="x", price=2, created_by=user)
"""

SHOP_MODELS = """\
from django.db import models


class Item(models.Model):
    title = models.CharField(max_length=20)
    price = models.IntegerField()
    created_by = models.ForeignKey("auth.User", null=True, on_delete=models.SET_NULL)


class Order(models.Model):
    item = models.ForeignKey(Item, on_delete=models.CASCADE)
    quantity = models.IntegerField()
"""

SHOP_PERMISSIONS = """\
from rest_framework.permissions import BasePermission


class IsOwnerOrAdmin(BasePermission):
    def has_object_permission(self, request, view, obj):
        return obj.created_by == request.user.id
"""

REPORTS_URLS = """\
from django.urls import re_path
from .views import ReportView

urlpatterns = [re_path(r"^(?P<year>[0-9]{4})/$", ReportView.as_view())]
"""

REPORTS_VIEWS = """\
from rest_framework.views import APIView


class ReportView(APIView):
    permission_classes = []

    def get(self, request, year):
        return None
"""


def build(tmp_path: Path, extra: dict[str, str] | None = None) -> tuple[Path, list[str]]:
    files = {
        "backend/manage.py": "",
        "backend/config/settings.py": SETTINGS,
        "backend/config/urls.py": ROOT_URLS,
        "backend/apps/shop/urls.py": SHOP_URLS,
        "backend/apps/shop/views.py": SHOP_VIEWS,
        "backend/apps/shop/models.py": SHOP_MODELS,
        "backend/apps/shop/permissions.py": SHOP_PERMISSIONS,
        "backend/apps/reports/urls.py": REPORTS_URLS,
        "backend/apps/reports/views.py": REPORTS_VIEWS,
        **(extra or {}),
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path, sorted(files)


@pytest.fixture()
def facts(tmp_path: Path):  # type: ignore[no-untyped-def]
    root, names = build(tmp_path)
    return django_facts(root, names)


def by_name(facts) -> dict[str, object]:  # type: ignore[no-untyped-def]
    return {e.name: e for e in facts.entry_points}


def test_a_project_without_urls_and_settings_is_not_django() -> None:
    assert not is_django(["src/app.py", "src/models.py"])
    assert is_django(["backend/manage.py", "backend/config/urls.py"])


def test_every_route_of_a_viewset_and_its_extra_actions_is_listed_under_the_included_prefix(
    facts,
) -> None:  # type: ignore[no-untyped-def]
    names = set(by_name(facts))

    assert {
        "GET /api/items/",
        "POST /api/items/",
        "GET /api/items/<pk>/",
        "PUT /api/items/<pk>/",
        "PATCH /api/items/<pk>/",
        "DELETE /api/items/<pk>/",
        "POST /api/items/<pk>/publish/",
        "POST /api/items/<pk>/copy/",
        "GET /api/items/search-all/",
    } <= names


def test_class_based_and_function_views_and_regex_routes_are_found(facts) -> None:  # type: ignore[no-untyped-def]
    found = by_name(facts)

    assert {"GET /api/orders/", "POST /api/orders/"} <= set(found)
    assert {"GET /api/orders/<int:pk>/note/", "PUT /api/orders/<int:pk>/note/"} <= set(found)
    assert "GET /api/health/" in found
    assert "GET /api/reports/<year>/" in found
    assert found["GET /api/orders/"].handler == "OrderListCreateView.get"  # type: ignore[attr-defined]


def test_who_may_call_a_route_comes_from_the_class_the_override_or_the_project_default(
    facts,
) -> None:  # type: ignore[no-untyped-def]
    access = {e.name: e.access for e in facts.entry_points}

    assert access["GET /api/orders/"] == "IsAuthenticated"
    assert access["PATCH /api/items/<pk>/"] == "IsAuthenticated + IsOwnerOrAdmin"
    assert access["DELETE /api/items/<pk>/"] == "IsAuthenticated + IsOwnerOrAdmin"
    assert access["POST /api/items/<pk>/publish/"] == "IsAuthenticated"
    # nothing set on the class and the override does not mention the action: the default applies
    assert access["POST /api/items/<pk>/copy/"].startswith("AllowAny (the project default")
    assert access["GET /api/orders/<int:pk>/note/"].startswith("AllowAny (the project default")
    assert access["GET /api/health/"] == "AllowAny"
    assert access["GET /api/reports/<year>/"] == "no permission class (open to everyone)"


def test_without_a_rest_framework_setting_the_default_is_allow_any(tmp_path: Path) -> None:
    root, names = build(tmp_path, {"backend/config/settings.py": "DEBUG = True\n"})

    access = {e.name: e.access for e in django_facts(root, names).entry_points}

    assert access["GET /api/orders/<int:pk>/note/"].startswith("AllowAny (the project default")


def test_a_default_that_requires_login_is_reported_as_such(tmp_path: Path) -> None:
    settings = (
        "REST_FRAMEWORK = {\n"
        '    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"]\n'
        "}\n"
    )
    root, names = build(tmp_path, {"backend/config/settings.py": settings})

    access = {e.name: e.access for e in django_facts(root, names).entry_points}

    assert access["GET /api/orders/<int:pk>/note/"].startswith(
        "IsAuthenticated (the project default"
    )


def test_models_and_their_fields_are_listed(facts) -> None:  # type: ignore[no-untyped-def]
    fields = {f.id: f.type for f in facts.fields}

    assert fields["fld:Item.title"] == "CharField"
    assert fields["fld:Item.created_by"] == "ForeignKey"
    assert fields["fld:Order.quantity"] == "IntegerField"


def test_an_owner_field_that_queries_use_is_reported_with_the_places_that_skip_it(
    facts,
) -> None:  # type: ignore[no-untyped-def]
    (owner,) = facts.invariants

    assert owner.id == "inv:owner:Item.created_by" and owner.kind == "owner"
    assert "1 of 2 places that create Item objects do not set it" in owner.statement
    assert owner.examples == ["backend/apps/shop/views.py:32"]
    assert (owner.evidence_count, owner.total) == (1, 2)


def test_creation_through_a_dict_that_sets_the_owner_is_not_reported(tmp_path: Path) -> None:
    views = SHOP_VIEWS.replace(
        '{"title": "copy", "price": 1}', '{"title": "copy", "price": 1, "created_by": 1}'
    )
    root, names = build(tmp_path, {"backend/apps/shop/views.py": views})

    assert django_facts(root, names).invariants == []


def test_creation_with_keywords_nobody_can_see_is_not_guessed_at(tmp_path: Path) -> None:
    views = SHOP_VIEWS.replace('draft = {"title": "copy", "price": 1}', "draft = build_it()")
    root, names = build(tmp_path, {"backend/apps/shop/views.py": views})

    assert django_facts(root, names).invariants == []


def test_files_that_do_not_parse_are_skipped(tmp_path: Path) -> None:
    root, names = build(tmp_path, {"backend/apps/broken.py": "def (:\n"})

    assert "GET /api/orders/" in {e.name for e in django_facts(root, names).entry_points}


def test_tests_and_migrations_are_not_read(tmp_path: Path) -> None:
    extra = {
        "backend/apps/shop/tests/test_views.py": "class FakeView(APIView):\n    pass\n",
        "backend/apps/shop/migrations/0001_initial.py": "class Migration:\n    pass\n",
    }
    root, names = build(tmp_path, extra)

    assert django_facts(root, names).entry_points


def test_the_grounding_of_a_django_project_lists_routes_with_their_access(tmp_path: Path) -> None:
    root, _ = build(tmp_path)

    grounding = collect_grounding(root, [])
    text = render_grounding(grounding)

    assert any(e.id == "ep:http:POST /api/items/<pk>/copy/" for e in grounding.entry_points)
    assert "endpoints (each route with who may call it" in text
    assert "ItemViewSet" in text and "access: IsAuthenticated + IsOwnerOrAdmin" in text
    assert "POST /api/items/<pk>/copy/ [copy]" in text
    assert "inv:owner:Item.created_by" in text
    assert "ep:http:POST /api/items/<pk>/copy/" in grounding.fact_ids()


def test_a_long_route_list_is_cut_to_a_budget(tmp_path: Path) -> None:
    from gtaf_factory.agents.repo_profile.grounding import MAX_ENDPOINT_CHARS

    views = "\n".join(
        f"class V{i}(APIView):\n"
        "    permission_classes = [IsAuthenticated]\n"
        "    def get(self, r):\n"
        "        return None\n"
        for i in range(400)
    )
    urls = (
        "urlpatterns = [\n"
        + "".join(f'    path("r{i}/", V{i}.as_view()),\n' for i in range(400))
        + "]\n"
    )
    imports = (
        "from rest_framework.views import APIView\n"
        "from rest_framework.permissions import IsAuthenticated\n"
    )
    root, names = build(
        tmp_path,
        {
            "backend/apps/shop/urls.py": "from django.urls import path\nfrom .views import *\n"
            + urls,
            "backend/apps/shop/views.py": imports + views,
        },
    )

    text = render_grounding(collect_grounding(root, []))

    section = text[text.index("endpoints (each route") :]
    assert len(section) < MAX_ENDPOINT_CHARS + 2000
    assert "more classes not listed" in section
