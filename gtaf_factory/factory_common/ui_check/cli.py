"""``python .git/ai-factory/ui_check.py``: the Engineer's self-check, run inside the sandbox.

Standard library only (see ``classes``). Reads the project's measured look from
``ui-vocab.json`` next to the launcher, compares the working tree with the base commit recorded
there, prints every violation with its fix and exits 1 when any is blocking. The host runs the same
``check`` on the pushed branch; this only lets the Engineer find the problems first.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .changes import collect_changes
from .core import check, summary


def main(argv: list[str] | None = None, *, default_vocab: Path | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ui_check", description="Check that the change looks like the rest of the project."
    )
    parser.add_argument("--vocab", type=Path, default=default_vocab, help="ui-vocab.json")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="repository checkout")
    parser.add_argument("--base", default=None, help="base commit (default: from the vocab)")
    parser.add_argument("--json", action="store_true", help="print violations as JSON")
    parser.add_argument("--all", action="store_true", help="also print advisory findings")
    args = parser.parse_args(argv)
    if args.vocab is None or not args.vocab.is_file():
        print("ui_check: no ui-vocab.json found; nothing to check against.", file=sys.stderr)
        return 0
    vocab = json.loads(args.vocab.read_text(encoding="utf-8"))
    base = args.base or vocab.get("base")
    if not base:
        print("ui_check: no base commit given.", file=sys.stderr)
        return 2
    try:
        files = collect_changes(args.repo, base, include_worktree=True)
    except RuntimeError as exc:
        print(f"ui_check: {exc}", file=sys.stderr)
        return 2
    violations = check(files, vocab)
    if args.json:
        print(json.dumps([v.as_dict() for v in violations], indent=2))
    else:
        shown = [v for v in violations if v.blocking or args.all]
        for violation in shown:
            print(violation.as_line())
        print(f"ui_check: {summary(violations)} ({len(files)} changed files).")
        if not args.all and any(not v.blocking for v in violations):
            print("ui_check: run with --all to see the advisory findings.")
    return 1 if any(v.blocking for v in violations) else 0


#: Written as ``.git/ai-factory/ui_check.py`` in the Engineer's workspace (with this package under
#: ``.git/ai-factory/lib/ui_check``): outside the work tree, so it never shows up in the change.
LAUNCHER = '''\
"""Run the factory's UI consistency check on this checkout (see factory_common.ui_check)."""
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
sys.path.insert(0, str(here / "lib"))
from ui_check.cli import main  # noqa: E402

raise SystemExit(main(sys.argv[1:], default_vocab=here / "ui-vocab.json"))
'''


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
