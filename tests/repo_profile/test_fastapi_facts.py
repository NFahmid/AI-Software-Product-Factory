"""A FastAPI service's routes, who may call them, and its models."""

from __future__ import annotations

from pathlib import Path

from gtaf_factory.agents.repo_profile.fastapi_facts import fastapi_facts, is_fastapi
from gtaf_factory.agents.repo_profile.grounding import collect_grounding

MAIN = """\
from fastapi import FastAPI, Depends
from .routers import users, items
from .deps import get_current_user

app = FastAPI()
app.include_router(users.router, prefix="/api")
app.include_router(items.router, prefix="/api/items", dependencies=[Depends(get_current_user)])


@app.get("/health")
async def health():
    return {"ok": True}
"""

USERS = """\
from fastapi import APIRouter, Depends
from ..deps import get_current_admin

router = APIRouter(prefix="/users", tags=["users"])


@router.get("/")
def list_users():
    ...


@router.post("/", status_code=201)
def create_user(admin=Depends(get_current_admin)):
    ...
"""

ITEMS = """\
from typing import Annotated
from fastapi import APIRouter

router = APIRouter()


@router.get("/{item_id}")
def read_item(item_id: int):
    ...


@router.api_route("/bulk", methods=["PUT", "PATCH"])
def bulk():
    ...
"""

MODELS = """\
from pydantic import BaseModel
from sqlalchemy import Column, Integer, String
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


class ItemOut(BaseModel):
    id: int
    title: str | None = None


class Item(Base):
    __tablename__ = "items"
    id = Column(Integer, primary_key=True)
    title = Column(String)
"""


def write(root: Path, files: dict[str, str]) -> list[str]:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return sorted(files)


def project(root: Path) -> list[str]:
    return write(
        root,
        {
            "app/main.py": MAIN,
            "app/routers/users.py": USERS,
            "app/routers/items.py": ITEMS,
            "app/models.py": MODELS,
            "app/deps.py": "def get_current_user(): ...\ndef get_current_admin(): ...\n",
        },
    )


def test_routes_are_joined_through_every_mount(tmp_path: Path) -> None:
    names = project(tmp_path)
    assert is_fastapi(tmp_path, names)
    facts = fastapi_facts(tmp_path, names)
    access = {e.name: e.access for e in facts.entry_points}
    assert access["GET /health"] == "public (no auth dependency)"
    assert access["GET /api/users"] == "public (no auth dependency)"
    assert access["POST /api/users"] == "requires get_current_admin"
    assert access["GET /api/items/{item_id}"] == "requires get_current_user"
    assert access["PUT /api/items/bulk"] == "requires get_current_user"
    assert access["PATCH /api/items/bulk"] == "requires get_current_user"
    handlers = {e.name: e.handler for e in facts.entry_points}
    assert handlers["POST /api/users"] == "create_user"


def test_models_become_fields(tmp_path: Path) -> None:
    names = project(tmp_path)
    fields = {f.id: f.type for f in fastapi_facts(tmp_path, names).fields}
    assert fields["fld:ItemOut.title"] == "str | None"
    assert fields["fld:Item.title"] == "Column"


def test_a_project_without_fastapi_has_no_facts(tmp_path: Path) -> None:
    names = write(tmp_path, {"app.py": "import flask\napp = flask.Flask(__name__)\n"})
    assert not is_fastapi(tmp_path, names)
    facts = fastapi_facts(tmp_path, names)
    assert facts.entry_points == [] and facts.fields == []


def test_the_profile_lists_them_beside_everything_else(tmp_path: Path) -> None:
    project(tmp_path)
    grounding = collect_grounding(tmp_path, [])
    assert any(e.id == "ep:http:POST /api/users" for e in grounding.entry_points)


def test_route_access_check_reports_opened_closed_and_unprotected_routes() -> None:
    from gtaf_factory.validation_engine.checks.fastapi_access import findings_for

    before = {
        "GET /items": "requires get_current_user",
        "GET /health": "public (no auth dependency)",
        "DELETE /legacy": "public (no auth dependency)",
    }
    after = {
        "GET /items": "public (no auth dependency)",  # opened
        "GET /health": "requires get_current_user",  # closed
        "DELETE /legacy": "public (no auth dependency)",  # still open
        "POST /items": "public (no auth dependency)",  # new and open
    }
    findings = findings_for(before, after, blocking=True)
    by_rule: dict[str, list] = {}
    for finding in findings:
        by_rule.setdefault(finding.rule, []).append(finding)
    assert [f.path for f in by_rule["AP-01"]] == ["GET /items"]
    assert [f.path for f in by_rule["AP-02"]] == ["GET /health"]
    open_rows = {f.path: f.blocking for f in by_rule["AP-03"]}
    assert open_rows == {"POST /items": True, "DELETE /legacy": False}


def test_route_access_reads_a_checkout(tmp_path: Path) -> None:
    from gtaf_factory.validation_engine.checks.fastapi_access import route_access

    project(tmp_path)
    access = route_access(tmp_path)
    assert access is not None and access["POST /api/users"] == "requires get_current_admin"
    assert route_access(tmp_path / "missing") is None
