"""Which pages to screenshot for an iteration, and the keys their screenshots are stored under.

The pages are the ones the change touched: changed page files, pages that use a changed component
(the same reading of the repository's UI index the visual check uses), new pages, and the routes the
person always wants (``preview.routes``). Dynamic routes need a value from ``preview.route_params``;
without one they are listed as not captured, with the name that is missing. At most ``max_routes``
changed pages are captured, the rest are listed so nothing is silently dropped.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from gtaf_factory.agents.repo_profile.ui_structure import route_of
from gtaf_factory.factory_common.ui_check.changes import ChangedFile
from gtaf_factory.factory_common.ui_check.core import is_page
from gtaf_factory.orchestrator.local_copies.shots.models import Kind

DEFAULT_PAGE_DIRS = ("pages", "app", "routes", "views", "screens")
_DYNAMIC = re.compile(r"\[([^\]]+)\]")
MAX_EXTRA_ROUTES = 10


def route_hash(route: str) -> str:
    return hashlib.sha256(route.encode("utf-8")).hexdigest()[:16]


def missing_params(route: str, params: Mapping[str, str]) -> list[str]:
    return [m.lstrip(".") for m in _DYNAMIC.findall(route) if m.lstrip(".") not in params]


def fill(route: str, params: Mapping[str, str]) -> str | None:
    """``/books/[bookId]`` and ``{"bookId": "1"}`` give ``/books/1``; None if a value is missing."""
    if missing_params(route, params):
        return None
    return _DYNAMIC.sub(lambda m: params[m.group(1).lstrip(".")], route)


@dataclass(frozen=True)
class ShotTarget:
    route: str
    path: str  # the page file ("" for a configured extra route)
    kind: Kind
    key: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", route_hash(self.route))


@dataclass(frozen=True)
class Skipped:
    route: str | None
    path: str
    reason: str


@dataclass
class TargetPlan:
    targets: list[ShotTarget] = field(default_factory=list)
    not_captured: list[Skipped] = field(default_factory=list)
    removed: list[Skipped] = field(default_factory=list)

    @property
    def has_ui(self) -> bool:
        return bool(self.targets or self.not_captured or self.removed)


def plan_targets(
    files: Sequence[ChangedFile],
    style: Mapping[str, Any],
    params: Mapping[str, str],
    extra_routes: Sequence[str] = (),
    max_routes: int = 5,
    page_dirs: Sequence[str] = DEFAULT_PAGE_DIRS,
) -> TargetPlan:
    """The pages of an iteration to screenshot, from the files it changed against its baseline."""
    index = {str(e["path"]): e for e in style.get("ui_index") or []}
    names = {str(c.get("path")): str(c.get("name")) for c in style.get("components") or []}
    changed_pages: list[tuple[str, str]] = []  # (path, "changed" | "new")
    changed_components: set[str] = set()
    plan = TargetPlan()
    for f in files:
        if is_page(f.path, page_dirs):
            route = route_of(f.path)
            if f.status == "deleted":
                if route:
                    plan.removed.append(Skipped(route, f.path, "the page was removed"))
            else:
                changed_pages.append((f.path, "new" if f.status == "added" else "changed"))
        elif f.status != "deleted" and f.path in names:
            changed_components.add(names[f.path])
    already = {path for path, _ in changed_pages}
    for entry in index.values():  # pages that use a changed component
        if entry.get("kind") == "page" and changed_components & set(entry.get("imports") or []):
            if str(entry["path"]) not in already:
                changed_pages.append((str(entry["path"]), "changed"))
                already.add(str(entry["path"]))

    seen: set[str] = set()
    for path, kind in changed_pages:
        route = route_of(path)
        if route is None:
            plan.not_captured.append(Skipped(None, path, "this file does not serve a route"))
            continue
        filled = fill(route, params)
        if filled is None:
            needed = ", ".join(missing_params(route, params))
            plan.not_captured.append(
                Skipped(route, path, f"not captured: needs a value for {needed} (route_params)")
            )
            continue
        if filled in seen:
            continue
        if len(seen) >= max_routes:
            plan.not_captured.append(
                Skipped(filled, path, f"not captured: over the limit of {max_routes} pages")
            )
            continue
        seen.add(filled)
        plan.targets.append(ShotTarget(filled, path, "new" if kind == "new" else "changed"))
    for extra in list(extra_routes)[:MAX_EXTRA_ROUTES]:
        if extra not in seen:
            seen.add(extra)
            plan.targets.append(ShotTarget(extra, "", "extra"))
    return plan
