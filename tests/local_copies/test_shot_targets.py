"""Which pages get screenshots, and under which keys (P3-WU-2, LC-40, LC-41, LC-45)."""

from __future__ import annotations

from gtaf_factory.factory_common.ui_check.changes import ChangedFile
from gtaf_factory.orchestrator.local_copies.shots.targets import fill, missing_params, plan_targets, route_hash

STYLE = {
    "ui_index": [
        {"path": "pages/index.tsx", "kind": "page", "imports": ["Layout", "Button"]},
        {"path": "pages/about.tsx", "kind": "page", "imports": ["Layout"]},
        {"path": "pages/books/[bookId].tsx", "kind": "page", "imports": ["Layout", "Card"]},
        {"path": "components/Button.tsx", "kind": "component", "imports": []},
    ],
    "components": [
        {"path": "components/Button.tsx", "name": "Button"},
        {"path": "components/Layout.tsx", "name": "Layout"},
        {"path": "components/Card.tsx", "name": "Card"},
    ],
}


def f(path: str, status: str = "modified") -> ChangedFile:
    return ChangedFile(path=path, status=status)


def routes(plan) -> list[tuple[str, str]]:  # type: ignore[no-untyped-def]
    return [(t.route, t.kind) for t in plan.targets]


def test_a_changed_page_is_a_target() -> None:
    plan = plan_targets([f("pages/about.tsx")], STYLE, {})
    assert routes(plan) == [("/about", "changed")]
    assert plan.not_captured == [] and plan.removed == [] and plan.has_ui


def test_a_changed_component_brings_the_pages_that_use_it() -> None:
    plan = plan_targets([f("components/Button.tsx")], STYLE, {})
    assert routes(plan) == [("/", "changed")]  # only index imports Button


def test_a_widely_used_component_brings_all_its_pages() -> None:
    plan = plan_targets([f("components/Layout.tsx")], STYLE, {"bookId": "1"})
    assert sorted(r for r, _ in routes(plan)) == ["/", "/about", "/books/1"]


def test_a_new_page_is_marked_new() -> None:
    plan = plan_targets([f("pages/contact.tsx", "added")], STYLE, {})
    assert routes(plan) == [("/contact", "new")]


def test_a_deleted_page_is_listed_as_removed_and_not_captured() -> None:
    plan = plan_targets([f("pages/about.tsx", "deleted")], STYLE, {})
    assert plan.targets == []
    assert [(r.route, r.path) for r in plan.removed] == [("/about", "pages/about.tsx")]
    assert plan.has_ui


def test_a_dynamic_route_needs_a_value_and_says_which() -> None:
    plan = plan_targets([f("pages/books/[bookId].tsx")], STYLE, {})
    assert plan.targets == []
    (skipped,) = plan.not_captured
    assert skipped.route == "/books/[bookId]" and "needs a value for bookId" in skipped.reason
    filled = plan_targets([f("pages/books/[bookId].tsx")], STYLE, {"bookId": "42"})
    assert routes(filled) == [("/books/42", "changed")]
    assert filled.not_captured == []


def test_filling_routes() -> None:
    assert fill("/a/[x]/b/[y]", {"x": "1", "y": "2"}) == "/a/1/b/2"
    assert fill("/a/[x]", {}) is None
    assert fill("/docs/[...slug]", {"slug": "intro"}) == "/docs/intro"
    assert missing_params("/a/[x]/[y]", {"x": "1"}) == ["y"]
    assert fill("/plain", {}) == "/plain"


def test_more_pages_than_the_limit_are_listed_not_dropped() -> None:
    files = [f(f"pages/p{i}.tsx") for i in range(4)]
    plan = plan_targets(files, STYLE, {}, max_routes=2)
    assert len(plan.targets) == 2 and len(plan.not_captured) == 2
    assert all("over the limit of 2" in s.reason for s in plan.not_captured)


def test_extra_routes_are_always_captured_on_top_of_the_limit() -> None:
    files = [f(f"pages/p{i}.tsx") for i in range(3)]
    plan = plan_targets(files, STYLE, {}, extra_routes=["/", "/pricing"], max_routes=1)
    kinds = routes(plan)
    assert (
        ("/p0", "changed") in kinds and ("/", "extra") in kinds and ("/pricing", "extra") in kinds
    )
    assert len(plan.not_captured) == 2


def test_an_extra_route_that_is_also_a_changed_page_is_captured_once() -> None:
    plan = plan_targets([f("pages/about.tsx")], STYLE, {}, extra_routes=["/about"])
    assert routes(plan) == [("/about", "changed")]


def test_a_file_that_serves_no_route_is_not_captured_and_says_so() -> None:
    plan = plan_targets([f("views/Home.tsx")], STYLE, {}, page_dirs=("views",))
    assert plan.targets == [] and len(plan.not_captured) == 1
    assert "does not serve a route" in plan.not_captured[0].reason


def test_files_that_are_not_ui_leave_nothing_to_capture() -> None:
    plan = plan_targets([f("README.md"), f("lib/util.ts"), f("package.json")], STYLE, {})
    assert plan.targets == [] and plan.not_captured == [] and plan.removed == [] and not plan.has_ui


def test_two_files_for_one_route_make_one_target() -> None:
    plan = plan_targets([f("pages/about.tsx"), f("components/Layout.tsx")], STYLE, {"bookId": "1"})
    assert [r for r, _ in routes(plan)].count("/about") == 1


def test_route_keys_are_stable_distinct_and_filename_safe() -> None:
    assert route_hash("/about") == route_hash("/about")
    assert route_hash("/about") != route_hash("/about/")
    key = route_hash("/books/42?x=../../etc")
    assert len(key) == 16 and all(c in "0123456789abcdef" for c in key)
    assert plan_targets([f("pages/about.tsx")], STYLE, {}).targets[0].key == route_hash("/about")
