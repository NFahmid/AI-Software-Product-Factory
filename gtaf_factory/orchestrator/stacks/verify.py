"""Does the stack really work in the sandbox? Run it and say exactly what failed.

After the user builds the image, ``verify_stack`` proves four things, in this order, and stops at
the first that fails so the message points at the cause:

1. the image exists (``docker image inspect``; the factory never builds or pulls);
2. its toolchains answer (each toolchain's ``smoke`` commands, such as ``go version``);
3. the repository's dependencies install (the one step with network: through the install proxy);
4. the repository's own lint and test commands *run* in it.

Step 4 separates two kinds of failure. A command that is not found, writes to the read-only root,
is refused the network, or times out is the **stack's** fault: the proposal fails and goes back to
be revised. A test that simply fails is the **repository's** own state: the stack works, the
failure is reported and the workflow goes on (the engineering step has its own baseline rules).

It runs every command through the same validation engine the CI gate uses, so what is verified is
what will run.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

from gtaf_factory.schemas.stack import StackComponent, StackManifest
from gtaf_factory.stacks.render import build_command
from gtaf_factory.stacks.spec import BundleSpec, ToolchainSpec, smoke_commands
from gtaf_factory.validation_engine import parse_validation_config, run_validation
from gtaf_factory.validation_engine.models import CheckResult, CheckStatus

MAX_DETAIL_CHARS = 1_800
SMOKE_TIMEOUT_SECONDS = 60
CHECK_TIMEOUT_SECONDS = 600

TOOLCHAIN_MISSING = "TOOLCHAIN_MISSING"
READONLY_FS = "READONLY_FS"
NETWORK_REFUSED = "NETWORK_REFUSED"
TIMEOUT = "TIMEOUT"
REJECTED = "REJECTED"
COMMAND_FAILED = "COMMAND_FAILED"
IMAGE_MISSING = "IMAGE_MISSING"
SANDBOX_ERROR = "SANDBOX_ERROR"
EXEC_DENIED = "EXEC_DENIED"
#: Failures that say the image is wrong, not the repository.
STACK_FAULTS = frozenset(
    {
        TOOLCHAIN_MISSING,
        READONLY_FS,
        EXEC_DENIED,
        NETWORK_REFUSED,
        TIMEOUT,
        REJECTED,
        SANDBOX_ERROR,
    }
)

#: Output a tool prints about itself that is not why a command failed, and that would otherwise be
#: taken for the cause. Maven prints the jansi lines when it cannot load its console library from
#: a noexec temporary folder and carries on without colour; the JVM announces its option
#: variables. They are dropped before a failure is classified or shown to the model: a revision
#: that chases them fixes nothing (the first Java stack spent both automatic revisions on them
#: while the real failure, a download refused for want of a proxy, was in the part of the output
#: nobody read).
_NOISE = re.compile(
    r"^(?:Failed to load native library:\s*jansi|"
    r"java\.lang\.UnsatisfiedLinkError:.*jansi|"
    r"Picked up (?:JAVA_TOOL_OPTIONS|_JAVA_OPTIONS|JDK_JAVA_OPTIONS)\b|"
    r"\s+at (?:java|jdk|org\.fusesource\.jansi)\b)",
    re.IGNORECASE,
)
_SIGNAL = re.compile(
    r"(?i)\b(error|exception|failed|failure|denied|refused|not found|unknown host|cannot|"
    r"unable|could not|no such|timed out|resolution)\b"
)

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        READONLY_FS,
        re.compile(r"read-only file system|\bEROFS\b|read only file system", re.IGNORECASE),
    ),
    (
        # /tmp is mounted noexec: a tool that builds a program there and runs it (Go's test
        # binaries) is refused. The image must point such a tool at a place that allows execution.
        EXEC_DENIED,
        re.compile(
            r"fork/exec .*permission denied|cannot execute|exec format error|"
            r"noexec|operation not permitted",
            re.IGNORECASE,
        ),
    ),
    (
        NETWORK_REFUSED,
        re.compile(
            r"could not resolve host|no such host|temporary failure in name resolution|"
            r"connection refused|dial tcp|\bENOTFOUND\b|\bEAI_AGAIN\b|network is unreachable|"
            r"failed to connect|proxyconnect|i/o timeout|"
            r"could not transfer (?:artifact|metadata)|unknownhostexception|"
            r"no plugin found for prefix|non-resolvable (?:parent|import) pom|"
            r"could not resolve (?:dependencies|plugin)|connect to \S+ failed|"
            r"connect timed out",
            re.IGNORECASE,
        ),
    ),
    (
        TOOLCHAIN_MISSING,
        re.compile(
            r"command not found|executable file not found|not found in \$?path|"
            r"is not recognized as|"
            r"no such file or directory: ?'?(?:go|cargo|rustc|java|mvn|gradle)",
            re.IGNORECASE,
        ),
    ),
)


class _Docker(Protocol):
    def inspect_image(self, image: str) -> dict[str, Any] | None: ...


@dataclass(frozen=True, slots=True)
class StackCheck:
    name: str
    command: str
    #: ``ok``, or what failed: one of the module's codes.
    outcome: str
    detail: str = ""
    component: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome == "ok"


@dataclass(frozen=True, slots=True)
class Verification:
    image: str
    ok: bool
    #: The first stack fault (a code), or ``None``.
    fault: str | None
    summary: str
    checks: tuple[StackCheck, ...] = field(default_factory=tuple)
    #: Commands of the repository that failed on their own merits (the stack is fine).
    repository_failures: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["checks"] = [asdict(c) for c in self.checks]
        return data


def classify(result: CheckResult) -> str:
    """``ok`` for a passed check, else the code that says why it did not pass."""
    if result.status is CheckStatus.PASSED:
        return "ok"
    if result.status is CheckStatus.TIMED_OUT:
        return TIMEOUT
    if result.status is CheckStatus.REJECTED:
        return REJECTED
    if result.status is CheckStatus.ERROR:
        return SANDBOX_ERROR
    text = clean_output(f"{result.stderr}\n{result.stdout}\n{result.failure_reason or ''}")
    for code, pattern in _PATTERNS:
        if pattern.search(text):
            return code
    if result.exit_code == 127:
        return TOOLCHAIN_MISSING
    return COMMAND_FAILED


def clean_output(text: str) -> str:
    """``text`` without the lines a tool prints about itself (see ``_NOISE``)."""
    return "\n".join(line for line in text.splitlines() if not _NOISE.search(line))


def _detail(result: CheckResult) -> str:
    """What to show for a failed check: both streams (a build tool reports its errors on stdout
    and its warnings on stderr), without the noise, the lines that say what went wrong first, then
    the end of the output."""
    both = clean_output(
        "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
        or (result.failure_reason or "")
    )
    lines = [line.rstrip() for line in both.splitlines() if line.strip()]
    signal = [line for line in lines if _SIGNAL.search(line)]
    picked: list[str] = []
    for line in [*signal[:10], *lines[-6:]]:
        if line not in picked:
            picked.append(line)
    text = "\n".join(picked)
    return text[-MAX_DETAIL_CHARS:] if len(text) > MAX_DETAIL_CHARS else text


def _slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", path).strip("-")[:14] or "root"


def _config(checks: list[dict[str, Any]]) -> Any:
    return parse_validation_config(
        yaml.safe_dump({"version": 1, "stop_on_failure": False, "checks": checks}, sort_keys=False),
        source="stack verification",
    )


def _smoke_checks(toolchains: list[ToolchainSpec]) -> list[dict[str, Any]]:
    checks = []
    for spec in toolchains:
        for index, command in enumerate(smoke_commands(spec), start=1):
            checks.append(
                {
                    "name": f"{spec.name}-smoke-{index}"[:32],
                    "command": command,
                    "required": True,
                    "kind": "other",
                    "timeout_seconds": SMOKE_TIMEOUT_SECONDS,
                }
            )
    return checks


def _install_of(
    component: StackComponent, toolchains: list[ToolchainSpec]
) -> tuple[str, int] | None:
    """The install command and its time limit for ``component``: the toolchain's own (what the CI
    step and the engineering run will run, so what is verified is what runs), else the one the
    detector derived from the repository's manifest."""
    spec = next((t for t in toolchains if t.name == component.toolchain), None)
    if spec is not None and spec.install is not None and spec.tools:
        return spec.install.command.replace("{tool}", spec.tools[0]), spec.install.timeout_seconds
    if component.install_command:
        return component.install_command, CHECK_TIMEOUT_SECONDS
    return None


def _component_checks(
    components: list[StackComponent], toolchains: list[ToolchainSpec] | None = None
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for component in components:
        slug = _slug(component.path)
        base: dict[str, Any] = {"timeout_seconds": CHECK_TIMEOUT_SECONDS}
        if component.path != ".":
            base["working_directory"] = component.path
        install = _install_of(component, toolchains or [])
        if install is not None:
            command, seconds = install
            checks.append(
                {
                    **base,
                    "timeout_seconds": seconds,
                    "name": f"{slug}-install",
                    "command": command,
                    "required": True,
                    "kind": "install",
                    "network": "proxy",
                }
            )
        for kind, check_command in (
            ("lint", component.lint_command),
            ("test", component.test_command),
        ):
            if check_command:
                checks.append(
                    {
                        **base,
                        "name": f"{slug}-{kind}",
                        "command": check_command,
                        "required": False,
                        "kind": kind,
                    }
                )
    return checks


def verify_stack(
    *,
    bundle: BundleSpec,
    toolchains: list[ToolchainSpec],
    manifest: StackManifest,
    workspace: Path,
    docker: _Docker,
    runner: Any,
    install_runner: Any | None = None,
    on_line: Callable[[str], None] | None = None,
) -> Verification:
    """Run the four steps against ``workspace`` (a checkout of the repository). ``on_line`` hears
    one line per check as it finishes (what ran and how it ended)."""

    def heard(check: Any) -> None:
        if on_line is not None:
            try:
                on_line(
                    f"{check.name}: {check.status.value}"
                    + (f", exit {check.exit_code}" if check.exit_code not in (0, None) else "")
                    + f" ({check.duration_seconds:.0f}s) {check.command}"
                )
            except Exception:  # noqa: BLE001 - an observer must not break the verification
                pass

    if docker.inspect_image(bundle.image) is None:
        return Verification(
            bundle.image,
            False,
            IMAGE_MISSING,
            f"The image {bundle.image} does not exist yet. Build it with: {build_command(bundle)}",
        )

    names = {t.name for t in toolchains}
    components = [c for c in manifest.components if c.toolchain in names]
    checks: list[StackCheck] = []

    smoke = _smoke_checks(toolchains)
    if smoke:
        run = run_validation(
            workspace, _config(smoke), runner, image=bundle.image, on_check_complete=heard
        )
        checks += [StackCheck(c.name, c.command, classify(c), _detail(c)) for c in run.checks]
        failed = next((c for c in checks if not c.ok), None)
        if failed is not None:
            return _stopped(bundle, checks, failed, "the toolchain does not answer in the image")

    repo = _component_checks(components, toolchains)
    if not repo:
        return _result(bundle, checks)
    run = run_validation(
        workspace,
        _config(repo),
        runner,
        image=bundle.image,
        install_runner=install_runner,
        on_check_complete=heard,
    )
    owner = {f"{_slug(c.path)}": c.path for c in components}
    for result in run.checks:
        slug = result.name.rsplit("-", 1)[0]
        checks.append(
            StackCheck(
                result.name, result.command, classify(result), _detail(result), owner.get(slug)
            )
        )
    stack_fault = next((c for c in checks if not c.ok and c.outcome in STACK_FAULTS), None)
    if stack_fault is not None:
        return _stopped(bundle, checks, stack_fault, "a repository command cannot run in the image")
    return _result(bundle, checks)


def _stopped(
    bundle: BundleSpec, checks: list[StackCheck], failed: StackCheck, why: str
) -> Verification:
    return Verification(
        bundle.image,
        False,
        failed.outcome,
        f"{why}: `{failed.command}` {failed.outcome}. {failed.detail}".strip(),
        tuple(checks),
        tuple(c.command for c in checks if not c.ok and c.outcome == COMMAND_FAILED),
    )


def _result(bundle: BundleSpec, checks: list[StackCheck]) -> Verification:
    own = tuple(c.command for c in checks if not c.ok and c.outcome == COMMAND_FAILED)
    if own:
        summary = (
            f"The stack works: every command ran in {bundle.image}. "
            f"{len(own)} of the repository's own command(s) failed on their merits: "
            + "; ".join(own)
        )
    else:
        summary = f"The stack works: {len(checks)} check(s) ran and passed in {bundle.image}."
    return Verification(bundle.image, True, None, summary, tuple(checks), own)


def verify_check_list(
    *,
    config_text: str,
    workspace: Path,
    docker: _Docker,
    runner: Any,
    install_runner: Any | None = None,
    default_image: str | None = None,
    on_line: Callable[[str], None] | None = None,
) -> Verification:
    """Run a repository's CI check list once on a fresh checkout, before any agent relies on it.

    Every check runs as CI will run it (the install steps through the install proxy, everything
    else offline, each in its folder, with its environment). A check that cannot run in the image
    (a tool missing, a write to the read-only root, a download refused, a time-out) is the
    environment's fault; a test that runs and fails is the repository's own state. The check list
    passes when no install, preparation or required check is the environment's fault."""
    config = parse_validation_config(config_text, source="check list verification")
    image = config.image or default_image or ""
    if image and docker.inspect_image(image) is None:
        return Verification(
            image,
            False,
            IMAGE_MISSING,
            f"The image {image} does not exist yet; it is built before the check list is run.",
        )

    def heard(check: Any) -> None:
        if on_line is not None:
            try:
                on_line(
                    f"{check.name}: {check.status.value}"
                    + (f", exit {check.exit_code}" if check.exit_code not in (0, None) else "")
                    + f" ({check.duration_seconds:.0f}s) {check.command}"
                )
            except Exception:  # noqa: BLE001 - an observer must not break the verification
                pass

    run = run_validation(
        workspace,
        config,
        runner,
        image=config.image,
        install_runner=install_runner,
        on_check_complete=heard,
    )
    by_name = {c.name: c for c in config.checks}
    checks = [
        StackCheck(r.name, r.command, classify(r), _detail(r), by_name[r.name].working_directory)
        for r in run.checks
        if r.status is not CheckStatus.SKIPPED
    ]
    skipped = [r.name for r in run.checks if r.status is CheckStatus.SKIPPED]

    def blocking(check: StackCheck) -> bool:
        source = by_name.get(check.name)
        return source is not None and (source.required or source.network == "proxy")

    fault = next(
        (c for c in checks if not c.ok and c.outcome in STACK_FAULTS and blocking(c)), None
    )
    own = tuple(c.command for c in checks if not c.ok and c.outcome == COMMAND_FAILED)
    if fault is not None:
        return Verification(
            image,
            False,
            fault.outcome,
            f"`{fault.command}` cannot run in the sandbox ({fault.outcome}). "
            f"{fault.detail}".strip(),
            tuple(checks),
            own,
        )
    summary = f"The check list runs in {image or 'the default image'}: {len(checks)} check(s) ran."
    if own:
        summary += f" {len(own)} failed on the repository's own merits: " + "; ".join(own)
    if skipped:
        summary += f" Skipped after a failure: {', '.join(skipped)}."
    return Verification(image, True, None, summary, tuple(checks), own)
