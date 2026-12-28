"""Profile v5 grounding facts (agents/repo_profile/grounding.py) on small repositories."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from gtaf_factory.agents.repo_profile.code_map import outline
from gtaf_factory.agents.repo_profile.grounding import collect_grounding, render_grounding

EVENT = """\
class Event {
  int id;
  String title;
  int? year;
  int chapter;
}
"""
CHAPTER = "class Chapter {\n  int id;\n  int book;\n  int? year;\n}\n"
DATE_UTIL = """\
String dateConverter(int? year) {
  if (year == null) return "";
  return "$year CE";
}
"""
REPO = """\
class LocalRepository {
  Future<List<Event>> a(int id) => db.rawQuery("SELECT * FROM event e JOIN chapter c "
      "WHERE c.book = $bookId and e.id = $id");
  Future<List<Event>> b() => db.rawQuery("SELECT * FROM chapter WHERE book = $book");
  Future<List<Event>> c(String q) => db.rawQuery("SELECT * FROM event e "
      "WHERE e.title MATCH '$q' "
      "AND c.book = $bookId");
  Future<int> d() => db.rawQuery("SELECT COUNT(*) FROM event WHERE era = $era");
}
"""
SCREEN_A = """\
import 'package:x/pages/detail.dart';
class ListPage extends StatelessWidget {
  Widget build(BuildContext context) {
    final s = UserDataProvider.of(context).fontSize;
    final t = UserDataProvider.of(context).fontSize;
    return Scaffold(body: InkWell(onTap: () => Routes.openRoute(context, DetailPage(id: 1))));
  }
}
class RowItem extends StatelessWidget {
  Widget build(BuildContext context) => Text(dateConverter(event.year),
      style: TextStyle(fontSize: UserDataProvider.of(context).fontSize));
}
"""
SCREEN_B = """\
class DetailPage extends StatefulWidget {
  State<DetailPage> createState() => _DetailPageState();
}
class _DetailPageState extends State<DetailPage> {
  Widget build(BuildContext context) {
    final a = UserDataProvider.of(context).fontSize;
    final b = UserDataProvider.of(context).fontSize;
    return Scaffold(body: Text(dateConverter(chapter.year)));
  }
}
"""
API = """\
from fastapi import APIRouter
router = APIRouter()

@router.get("/books/{book_id}/events")
def events(book_id: int): ...
"""
SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS users (\n  id INTEGER PRIMARY KEY,\n  email TEXT NOT NULL\n);\n"
)


def _repo(tmp_path: Path) -> Path:
    files = {
        "lib/model/Event.dart": EVENT,
        "lib/model/Chapter.dart": CHAPTER,
        "lib/util/DateUtil.dart": DATE_UTIL,
        "lib/repository/LocalRepository.dart": REPO,
        "lib/pages/list.dart": SCREEN_A,
        "lib/pages/detail.dart": SCREEN_B,
        "api/routes.py": API,
        "migrations/001_users.sql": SCHEMA_SQL,
    }
    for path, text in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    db = tmp_path / "assets" / "app.db"
    db.parent.mkdir()
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE event (id INTEGER, year INTEGER, user_email TEXT)")
    con.executemany(
        "INSERT INTO event VALUES (?, ?, ?)",
        [(1, -2000, "a@x.org"), (2, 570, "b@x.org"), (3, 632, None), (4, None, None)],
    )
    con.commit()
    con.close()
    return tmp_path


def test_grounding_facts_on_a_small_repository(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    g = collect_grounding(root, outline(root)[0])

    fields = {f.id: f.type for f in g.fields}
    assert fields["fld:Event.year"] == "int?"
    assert fields["fld:Chapter.book"] == "int"

    (sqlite,) = [s for s in g.data_sources if s.kind == "sqlite"]
    (table,) = sqlite.tables
    year = next(c for c in table.columns if c.name == "year")
    assert (year.minimum, year.maximum, year.null_ratio) == ("-2000", "632", 0.25)
    email = next(c for c in table.columns if c.name == "user_email")
    assert email.samples == ["[masked]"] and email.minimum is None  # personal data never read
    (sql,) = [s for s in g.data_sources if s.kind == "sql"]
    assert [c.name for c in sql.tables[0].columns] == ["id", "email"]

    (formatter,) = g.formatters
    assert formatter.id == "fmt:dateConverter"
    assert set(formatter.fields) == {"fld:Event.year", "fld:Chapter.year"}

    scope = [i for i in g.invariants if i.kind == "scope"]
    assert scope and scope[0].id == "inv:scope:book" and scope[0].evidence_count >= 3
    assert any(i.id == "inv:setting:fontSize" for i in g.invariants)

    terms = {t.id: t.symbols for t in g.glossary}
    assert "Event" in terms["term:event"] and "Chapter" in terms["term:chapter"]

    eps = {e.id: e for e in g.entry_points}
    assert set(eps) >= {
        "ep:screen:ListPage",
        "ep:screen:DetailPage",
        "ep:http:GET /books/_book_id_/events",
    }
    assert "ep:screen:RowItem" not in eps  # no Scaffold of its own: not a screen
    assert eps["ep:screen:ListPage"].navigates_to == ["ep:screen:DetailPage"]


def test_samples_can_be_turned_off_and_rendering_names_the_ids(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    g = collect_grounding(root, outline(root)[0], samples=False)
    sqlite_source = next(s for s in g.data_sources if s.kind == "sqlite")
    assert all(not c.samples and c.minimum is None for c in sqlite_source.tables[0].columns)
    text = render_grounding(g)
    for fact_id in ("ent:Event", "fmt:dateConverter", "inv:scope:book", "ep:screen:ListPage"):
        assert fact_id in text
    assert "stored data" in text
    assert "stored data" not in render_grounding(g, samples=False)


def test_an_empty_repository_gives_empty_facts(tmp_path: Path) -> None:
    g = collect_grounding(tmp_path, [])
    assert g.fact_ids() == set()
    assert render_grounding(g) == ""


NEXT_PREVIOUS = """\
class NextPreviousButtonWidget extends StatelessWidget {
  Widget build(BuildContext context) => Row(children: [Text('PREVIOUS'), Text('NEXT')]);
}
"""
READING = """\
class ReadingView extends StatefulWidget {
  State<ReadingView> createState() => _ReadingViewState();
}
class _ReadingViewState extends State<ReadingView> {
  Widget build(BuildContext context) =>
      Scaffold(body: Column(children: [NextPreviousButtonWidget()]));
}
"""


def test_the_components_that_exist_are_listed_with_who_uses_them(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    for path, text in {
        "lib/widget/NextPrevious.dart": NEXT_PREVIOUS,
        "lib/widget/ReadingView.dart": READING,
    }.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    g = collect_grounding(root, outline(root)[0])

    by_id = {c.id: c for c in g.components}
    nav = by_id["cmp:NextPreviousButtonWidget"]
    assert nav.path == "lib/widget/NextPrevious.dart" and nav.line == 1
    assert nav.used_by == ["ReadingView"]
    assert "cmp:RowItem" in by_id  # a small piece that is not a screen
    assert (
        "cmp:ReadingView" not in by_id and "cmp:ListPage" not in by_id
    )  # screens are entry points
    assert "cmp:NextPreviousButtonWidget" in g.fact_ids()  # so a story can cite it
    text = render_grounding(g)
    assert "components (UI pieces that already exist" in text
    assert (
        "- cmp:NextPreviousButtonWidget (lib/widget/NextPrevious.dart:1), used by ReadingView"
        in text
    )


def test_an_older_profile_without_components_still_loads() -> None:
    from gtaf_factory.schemas.repo_profile import GroundingFacts

    assert GroundingFacts.model_validate({"fields": []}).components == []


def test_a_component_used_only_by_a_class_of_its_own_file_still_has_its_user(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    target = root / "lib/widget/ReadingView.dart"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        READING + NEXT_PREVIOUS, encoding="utf-8"
    )  # the screen and its helper widget share a file

    g = collect_grounding(root, outline(root)[0])

    nav = {c.id: c for c in g.components}["cmp:NextPreviousButtonWidget"]
    assert nav.used_by == ["ReadingView"]  # the State class is reported as its widget
