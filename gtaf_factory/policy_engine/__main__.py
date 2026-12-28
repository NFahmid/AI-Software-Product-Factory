"""Policy CLI.

    python -m gtaf_factory.policy_engine validate [--dir DIR]
    python -m gtaf_factory.policy_engine selfcheck [--online] [--dir DIR]
    python -m gtaf_factory.policy_engine check-command --context validation -- pytest -q

Exit status is non-zero on any failure. Output never contains secret values.

``selfcheck`` and ``check-command`` print readable, coloured text on a terminal (green passes, red
failures, blue suggestions, yellow warnings) and JSON when the output is piped or ``--json`` is
given, so scripts keep a stable format.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from gtaf_factory.factory_common.colour import badge, hint, paint
from gtaf_factory.policy_engine.engine import PolicyEngine
from gtaf_factory.policy_engine.errors import PolicyLoadError
from gtaf_factory.policy_engine.models import KNOWN_COMMAND_CONTEXTS
from gtaf_factory.policy_engine.selfcheck import run_selfcheck


class _NullSink:
    def emit(self, event: Any) -> None:
        return None


def _load(directory: str | None) -> PolicyEngine:
    return PolicyEngine.from_directory(directory, audit_sink=_NullSink())


def cmd_validate(args: argparse.Namespace) -> int:
    try:
        engine = _load(args.dir)
    except PolicyLoadError as exc:
        print(f"{paint('INVALID', 'fail', stream=sys.stderr)}: {exc}", file=sys.stderr)
        print(
            hint(
                "fix: correct the file named above, then run: python -m gtaf_factory.policy_engine validate",
                stream=sys.stderr,
            ),
            file=sys.stderr,
        )
        return 1
    sec = engine.security
    print(f"{paint('OK', 'pass')}: policy at {engine.directory}")
    print(f"  fingerprint: {engine.policy_hash}")
    for name, digest in engine.fingerprint.files.items():
        print(f"  {name}: {digest}")
    print(
        f"  protected branches: {sorted(engine.effective_protected_branches)} "
        f"+ globs {list(engine.protected_globs)}"
    )
    print(f"  branch prefix: {engine.branch_prefix}")
    print(f"  command contexts: {sorted(sec.commands.contexts)}")
    print(f"  timeouts: {engine.retry.timeouts_seconds.model_dump()}")
    print(f"  review loop: {engine.review_loop().model_dump()}")
    return 0


def _online_collaborators() -> tuple[Any, Any, str | None]:
    # Imported lazily: the policy engine library itself never imports these packages.
    from gtaf_factory.integrations.gitlab import GitLabService, GitLabSettings  # noqa: PLC0415
    from gtaf_factory.sandbox.config import SandboxSettings  # noqa: PLC0415
    from gtaf_factory.sandbox.docker_cli import DockerCli  # noqa: PLC0415

    engine = _load(None)
    service = GitLabService(GitLabSettings(), policy=engine)
    return service, DockerCli(), SandboxSettings().sandbox_image


_SELFCHECK_HINTS = {
    "fail": "see the detail above; the policy files are in policies/ "
    "(check them with: python -m gtaf_factory.policy_engine validate)",
}


def _as_text(report_dict: dict[str, Any]) -> str:
    lines = []
    for check in report_dict["checks"]:
        status = {"ok": "PASS", "warn": "WARN", "fail": "FAIL"}.get(check["status"], "WARN")
        lines.append(f"{badge(status)} {check['name']}  {check['detail']}")
        if check["status"] == "fail":
            lines.append(hint(f"       fix: {_SELFCHECK_HINTS['fail']}"))
    failed = sum(c["status"] == "fail" for c in report_dict["checks"])
    warned = sum(c["status"] == "warn" for c in report_dict["checks"])
    passed = sum(c["status"] == "ok" for c in report_dict["checks"])
    verdict = paint(
        f"Self-check {'PASSED' if report_dict['ok'] else 'FAILED'}",
        "pass" if report_dict["ok"] else "fail",
    )
    lines.append(
        f"\n{verdict}: {paint(f'{failed} failed', 'fail' if failed else 'muted')}, "
        f"{paint(f'{warned} warnings', 'warn' if warned else 'muted')}, "
        f"{paint(f'{passed} passed', 'pass' if passed else 'muted')}"
    )
    lines.append(paint(f"policy {report_dict['policy_hash']}", "muted"))
    return "\n".join(lines)


def _wants_json(args: argparse.Namespace) -> bool:
    """JSON when asked for or when the output is not a terminal (a script reads it)."""
    return bool(getattr(args, "json", False)) or not sys.stdout.isatty()


def cmd_selfcheck(args: argparse.Namespace) -> int:
    try:
        engine = _load(args.dir)
    except PolicyLoadError as exc:
        if _wants_json(args):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"{paint('INVALID', 'fail')}: {exc}")
            print(hint("fix: correct the file named above, then run the self-check again"))
        return 1
    gitlab = docker = image = None
    if args.online:
        try:
            gitlab, docker, image = _online_collaborators()
        except Exception as exc:  # noqa: BLE001
            message = f"cannot set up online checks: {exc}"
            if _wants_json(args):
                print(json.dumps({"ok": False, "error": message}))
            else:
                print(f"{paint('ERROR', 'fail')}: {message}")
                print(hint("fix: check the GitLab tokens in .env and that Docker is running"))
            return 1
    report = run_selfcheck(
        engine, online=args.online, gitlab_service=gitlab, docker_cli=docker, sandbox_image=image
    )
    if _wants_json(args):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(_as_text(report.to_dict()))
    return 0 if report.ok else 1


def cmd_check_command(args: argparse.Namespace) -> int:
    try:
        engine = _load(args.dir)
    except PolicyLoadError as exc:
        print(f"{paint('INVALID POLICY', 'fail', stream=sys.stderr)}: {exc}", file=sys.stderr)
        return 2
    argv = [a for a in args.argv if a != "--"] if args.argv[:1] == ["--"] else list(args.argv)
    verdict = engine.evaluate_command(argv, context=args.context)
    if _wants_json(args):
        print(
            json.dumps(
                {
                    "allowed": verdict.allowed,
                    "rule_id": verdict.rule_id,
                    "message": verdict.message,
                    "context": args.context,
                    "argv": argv,
                }
            )
        )
    elif verdict.allowed:
        print(f"{paint('ALLOWED', 'pass')} in the {args.context} context: {' '.join(argv)}")
    else:
        print(
            f"{paint('DENIED', 'fail')} in the {args.context} context: {' '.join(argv)}\n"
            f"  rule {verdict.rule_id}: {verdict.message}"
        )
        print(
            hint(
                "  fix: use a command the context allows, or change commands.contexts."
                f"{args.context} in policies/security_policy.yaml"
            )
        )
    return 0 if verdict.allowed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m gtaf_factory.policy_engine")
    parser.add_argument(
        "--dir", help="policy directory (default: FACTORY_POLICY_DIR or ./policies)"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate", help="load and validate the policy files")
    selfcheck = sub.add_parser("selfcheck", help="run the startup self-check")
    selfcheck.add_argument("--online", action="store_true", help="also check GitLab and Docker")
    selfcheck.add_argument("--json", action="store_true", help="print JSON even on a terminal")
    check = sub.add_parser("check-command", help="dry-run a command against the policy")
    check.add_argument("--context", required=True, choices=KNOWN_COMMAND_CONTEXTS)
    check.add_argument("--json", action="store_true", help="print JSON even on a terminal")
    check.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    handlers = {
        "validate": cmd_validate,
        "selfcheck": cmd_selfcheck,
        "check-command": cmd_check_command,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
