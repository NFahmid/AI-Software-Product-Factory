"""TEST-ONLY sweep of the branches and Draft MRs that demo and evaluation runs leave behind.

    python -m tests.e2e.helpers.sweep_demo_artifacts            # list (dry run)
    python -m tests.e2e.helpers.sweep_demo_artifacts --apply    # close Draft MRs, delete branches

The shipped ``GitLabService`` cannot delete branches or close merge requests (by design), so
every run of ``gtaf_factory.engineering.demo_run`` leaves one ``ai-factory/US-...`` branch and one Draft MR.
This script removes them from the disposable demo project only.

Safety rules:
* Refuses to run unless ``GITLAB_TARGET_PROJECT`` is on ``E2E_ALLOWED_PROJECTS``.
* Dry run unless ``--apply`` is given.
* Matches only ``ai-factory/US-<3-6 digits>-<slug>`` branches (the factory's own naming).
* Closes only merge requests that are **Draft** and open and whose source branch matches.
* Never touches a branch that has a non-Draft or merged merge request, nor any branch matching
  ``--exclude`` (default ``left-open``: runs deliberately kept for inspection).
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from typing import Any

import gitlab

from gtaf_factory.engineering.guard import assert_disposable_project, configured_allowlist
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import PolicyViolationError

BRANCH_RE = re.compile(r"^ai-factory/US-\d{3,6}-[a-z0-9]+(?:-[a-z0-9]+)*$")


def select(
    branches: Sequence[str],
    mrs: Sequence[dict[str, Any]],
    *,
    exclude: re.Pattern[str],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Which branches may be deleted and which Draft MRs closed (pure, so it is unit-testable)."""
    candidate = {b for b in branches if BRANCH_RE.match(b) and not exclude.search(b)}
    blocked: set[str] = set()  # branches that have a merge request we must not touch
    closable: list[dict[str, Any]] = []
    for mr in mrs:
        source = str(mr.get("source_branch"))
        if source not in candidate:
            continue
        if mr.get("state") == "opened" and bool(mr.get("draft")):
            closable.append(mr)
        else:
            blocked.add(source)
    return sorted(candidate - blocked), closable


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    parser.add_argument(
        "--exclude",
        default="left-open",
        help="regex of branch names to keep (default: left-open)",
    )
    args = parser.parse_args(argv)

    settings = GitLabSettings()
    try:
        assert_disposable_project(settings.gitlab_target_project, configured_allowlist())
    except PolicyViolationError as exc:
        print(f"refusing to sweep: {exc.message}", file=sys.stderr)
        return 2

    gl = gitlab.Gitlab(
        settings.gitlab_url, private_token=settings.gitlab_mr_token.get_secret_value(), timeout=30
    )
    project = gl.projects.get(settings.gitlab_target_project)
    all_branches = [b.name for b in project.branches.list(get_all=True)]
    all_mrs = [dict(m.attributes) for m in project.mergerequests.list(state="all", get_all=True)]
    branches, mrs = select(all_branches, all_mrs, exclude=re.compile(args.exclude))

    print(f"project: {settings.gitlab_target_project}")
    print(f"branches to delete : {len(branches)}")
    for name in branches:
        print(f"  branch {name}")
    print(f"Draft MRs to close : {len(mrs)}")
    for mr in mrs:
        print(f"  !{mr['iid']} {mr['title']} ({mr['source_branch']})")
    if not args.apply:
        print("dry run: nothing changed (use --apply to delete)")
        return 0

    failures = 0
    for mr in mrs:
        try:
            live = project.mergerequests.get(int(mr["iid"]))
            live.state_event = "close"
            live.save()
            print(f"closed !{mr['iid']}")
        except gitlab.exceptions.GitlabError as exc:
            failures += 1
            print(f"FAILED to close !{mr['iid']}: {type(exc).__name__}", file=sys.stderr)
    for name in branches:
        try:
            project.branches.delete(name)
            print(f"deleted {name}")
        except gitlab.exceptions.GitlabError as exc:
            failures += 1
            print(f"FAILED to delete {name}: {type(exc).__name__}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
