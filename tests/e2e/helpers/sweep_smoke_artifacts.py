"""TEST-ONLY sweep of smoke-test leftovers in the disposable demo repository.

    python -m tests.e2e.helpers.sweep_smoke_artifacts            # list (dry run)
    python -m tests.e2e.helpers.sweep_smoke_artifacts --apply    # close MRs, delete branches

Matches only branches ``ai-factory/US-9xxxxx-smoke-check`` and open MRs titled
``Draft: ... smoke-check ...`` whose source branch is such a branch. Refuses to run
unless the target project is on the E2E_ALLOWED_PROJECTS allowlist.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

import gitlab

from gtaf_factory.engineering.guard import assert_disposable_project, configured_allowlist
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import PolicyViolationError
from tests.e2e.helpers.gitlab_probe import Probe


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    args = parser.parse_args(argv)

    settings = GitLabSettings()
    try:
        assert_disposable_project(settings.gitlab_target_project, configured_allowlist())
    except PolicyViolationError as exc:
        print(f"refusing to sweep: {exc.message}", file=sys.stderr)
        return 2

    probe = Probe(settings)
    branches = probe.smoke_branches()
    mrs = probe.smoke_open_mrs()
    print(f"project: {settings.gitlab_target_project}")
    print(f"smoke branches : {len(branches)}")
    for name in branches:
        print(f"  branch {name}")
    print(f"smoke open MRs : {len(mrs)}")
    for mr in mrs:
        print(f"  !{mr['iid']} {mr['title']} ({mr['source_branch']})")
    if not args.apply:
        print("dry run: nothing changed (use --apply to delete)")
        return 0

    failures = 0
    for mr in mrs:
        try:
            probe.close_mr(int(mr["iid"]))
            print(f"closed !{mr['iid']}")
        except (gitlab.exceptions.GitlabError, RuntimeError) as exc:
            failures += 1
            print(f"FAILED to close !{mr['iid']}: {type(exc).__name__}", file=sys.stderr)
    for name in branches:
        try:
            probe.delete_branch(name)
            print(f"deleted {name}")
        except (gitlab.exceptions.GitlabError, RuntimeError) as exc:
            failures += 1
            print(f"FAILED to delete {name}: {type(exc).__name__}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
