"""OpenCode adapter: runs ``opencode run`` headlessly in a workspace.

All OpenCode-specific code and imports live under ``integrations/opencode/``. The
command line (an argument list, never a shell string)::

    <opencode> run --pure --dir <workspace> --format json --model=<provider>/<model> \
        -- <task.instructions>

It runs with ``cwd=<workspace>``, a closed stdin, an allowlisted environment and in its
own process group, under ``task.timeout_seconds``. ``run`` never raises: every outcome,
including launch errors and unexpected exceptions, is a ``CodingResult``.

Execution is synchronous (like the repo's git runner and sandbox). *Where* the process runs
is a ``Runtime``: ``HostRuntime`` (below; debugging and tests) or ``SandboxRuntime``
(``gtaf_factory.integrations.opencode.runtime``; the sandbox container, the production setting).
Auto-approval (``--auto``) is deliberately not passed in either runtime: OpenCode's default
permissions already allow edits and shell commands inside the working directory.
"""

from __future__ import annotations

import re
import shutil
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from gtaf_factory.agents.engineer.harness import CodingHarness
from gtaf_factory.agents.engineer.models import (
    CodingResult,
    CodingStatus,
    CodingTask,
    FailureCategory,
)
from gtaf_factory.factory_common.redaction import get_logger, scrub
from gtaf_factory.integrations.opencode.changes import changed_files, snapshot_workspace
from gtaf_factory.integrations.opencode.env import (
    DEFAULT_API_KEY_VARS,
    build_env,
    opencode_config_env,
    secret_values,
)
from gtaf_factory.integrations.opencode.events import (
    ErrorEvent,
    Usage,
    find_error,
    last_message,
    parse_events,
    permission_refusals,
    summarize,
    usage_from_events,
)
from gtaf_factory.integrations.opencode.executable import (
    ExecutableNotFoundError,
    resolve_executable,
)
from gtaf_factory.integrations.opencode.live import LiveEvents
from gtaf_factory.integrations.opencode.process import (
    DEFAULT_GRACE_SECONDS,
    ProcessOutcome,
    run_process,
)
from gtaf_factory.integrations.opencode.redaction import redact_text
from gtaf_factory.integrations.opencode.runtime import (
    INSTRUCTIONS_DIR,
    Launch,
    Runtime,
    RuntimeFailure,
    attachment_args,
    stage_attachments,
)

logger = get_logger(__name__)

# Output kept on the result (the tail wins when truncated); events are parsed from the whole.
MAX_OUTPUT_CHARS = 1_000_000
_REASON_CHARS = 400
# How much of the agent's last message a NO_CHANGES reason quotes (why it declined, usually).
_LAST_MESSAGE_CHARS = 300
# Non-zero exits whose output clearly points at the provider, model or credentials.
_MODEL_ERROR_RE = re.compile(
    r"(?i)(unauthori[sz]ed|invalid[ _-]?api[ _-]?key|incorrect api key|authentication|"
    r"api key|rate[ _-]?limit|quota|model[ _-]?not[ _-]?found|unknown model|"
    r"providermodelnotfound|credit|\b(?:401|402|403|404|429)\b)"
)


class HostRuntime:
    """Runs OpenCode as a child process of this one, with an allowlisted environment."""

    def __init__(
        self,
        command: Sequence[str] | None,
        api_key_env_vars: Sequence[str],
        grace_seconds: float,
    ) -> None:
        self._command = list(command) if command is not None else None
        self._api_key_env_vars = tuple(api_key_env_vars)
        self._grace_seconds = grace_seconds

    def launch(self, task: CodingTask, workspace: Path) -> Launch:
        env = {
            **build_env(api_key_vars=self._api_key_env_vars),
            **opencode_config_env(task.provider, task.model),
        }
        secrets = secret_values(env, self._api_key_env_vars)
        try:
            prefix = self._command or [resolve_executable(env=env)]
        except ExecutableNotFoundError as exc:
            raise RuntimeFailure(
                FailureCategory.COMMAND_FAILURE, f"OpenCode is not available: {exc}"
            ) from None
        argv = [
            *prefix,
            "run",
            "--pure",
            "--dir",
            str(workspace),
            "--format",
            "json",
            f"--model={task.provider}/{task.model}",
            *attachment_args(task, workspace.as_posix()),
            "--",  # the instructions may start with "-"
            task.instructions,
        ]
        metadata: dict[str, Any] = {
            "command": [*argv[:-1], f"<instructions: {len(task.instructions)} chars>"],
            "cwd": str(workspace),
            "env_names": sorted(env),
            "timeout_seconds": task.timeout_seconds,
        }
        return Launch(
            argv=argv,
            cwd=workspace,
            env_names=sorted(env),
            secrets=secrets,
            metadata=metadata,
            env=env,
        )

    def run(self, launch: Launch, task: CodingTask, workspace: Path) -> ProcessOutcome:
        try:
            stage_attachments(workspace, task)
            return run_process(
                launch.argv,
                cwd=workspace,
                env=launch.env,
                timeout_seconds=task.timeout_seconds,
                grace_seconds=self._grace_seconds,
            )
        finally:
            if task.attachments:
                shutil.rmtree(workspace / INSTRUCTIONS_DIR, ignore_errors=True)


class OpenCodeHarness(CodingHarness):
    name: ClassVar[str] = "opencode"

    def __init__(
        self,
        command: Sequence[str] | None = None,
        *,
        api_key_env_vars: Sequence[str] = DEFAULT_API_KEY_VARS,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        runtime: Runtime | None = None,
    ) -> None:
        """``command`` overrides the executable prefix (used by tests); ``None`` = find OpenCode.
        ``runtime`` selects where the process runs; the default is the host."""
        self._runtime: Runtime = runtime or HostRuntime(command, api_key_env_vars, grace_seconds)

    def run(self, task: CodingTask, workspace: Path) -> CodingResult:
        started_at = datetime.now(UTC)
        clock = time.monotonic()
        stop_watching = self._watch(workspace)
        try:
            result = self._execute(task, workspace, started_at, clock)
        except Exception as exc:  # contract: never leak; KeyboardInterrupt etc. still propagate
            reason = f"unexpected {type(exc).__name__}: {redact_text(str(exc))[:200]}"
            result = _build(
                task, started_at, clock, CodingStatus.FAILED, FailureCategory.UNKNOWN, reason
            )
        finally:
            stop_watching()
        _log(task, workspace, result)
        return result

    def _watch(self, workspace: Path) -> Callable[[], None]:
        """Pass what the agent does to ``on_activity`` while it runs (only a runtime that can
        hand over output as it is written, the sandbox container, supports this). Returns the
        function that stops watching."""
        observe = getattr(self._runtime, "observe", None)
        if self.on_activity is None or observe is None:
            return lambda: None
        mount = getattr(self._runtime, "workspace_mount", None)
        prefixes = [f"{mount}/"] if mount else []
        prefixes.append(f"{workspace.resolve().as_posix()}/")
        observe(LiveEvents(self.on_activity, strip_prefixes=prefixes).feed)
        return lambda: observe(None)

    def _execute(
        self, task: CodingTask, workspace: Path, started_at: datetime, clock: float
    ) -> CodingResult:
        def fail(category: FailureCategory, reason: str, **fields: Any) -> CodingResult:
            return _build(task, started_at, clock, CodingStatus.FAILED, category, reason, **fields)

        if not workspace.is_dir():
            return fail(
                FailureCategory.COMMAND_FAILURE, f"workspace is not a directory: {workspace}"
            )
        workspace = workspace.resolve()
        try:
            launch = self._runtime.launch(task, workspace)
        except RuntimeFailure as exc:
            return fail(exc.category, exc.reason)
        secrets = launch.secrets
        metadata: dict[str, Any] = dict(launch.metadata)
        logger.debug("opencode instructions: %s", redact_text(task.instructions, secrets)[:200])

        before = snapshot_workspace(workspace)
        try:
            outcome = self._runtime.run(launch, task, workspace)
        except OSError as exc:
            detail = redact_text(str(exc), secrets)[:200]
            reason = f"could not start OpenCode ({type(exc).__name__}): {detail}"
            return fail(FailureCategory.COMMAND_FAILURE, reason, metadata=metadata)
        except RuntimeFailure as exc:
            reason = redact_text(exc.reason, secrets)[:_REASON_CHARS]
            return fail(exc.category, reason, metadata=metadata)

        metadata.update(outcome.detail)

        stdout = redact_text(outcome.stdout, secrets)
        stderr = redact_text(outcome.stderr, secrets)
        parsed = parse_events(outcome.stdout)
        usage = usage_from_events(parsed.events)
        error = find_error(parsed.events)
        after = snapshot_workspace(workspace)
        files = changed_files(before, after)
        metadata.update(
            summarize(parsed.events),
            unparsed_lines=parsed.unparsed_lines,
            change_detection="ok" if files is not None else "unavailable",
            usage_extra=usage.extra,
        )
        if files is None:
            metadata["change_detection_reason"] = before.reason or after.reason or "git failed"
        common: dict[str, Any] = {
            "exit_code": outcome.returncode,
            "stdout": _tail(stdout, metadata, "stdout"),
            "stderr": _tail(stderr, metadata, "stderr"),
            "changed_files": files or [],
            "usage": usage,
            "metadata": metadata,
        }

        if outcome.timed_out:
            return _build(
                task, started_at, clock, CodingStatus.TIMEOUT, FailureCategory.TIMEOUT,
                f"OpenCode exceeded the {task.timeout_seconds}s timeout and was killed",
                **common,
            )  # fmt: skip
        if outcome.returncode != 0:
            category, reason = _classify_failure(outcome.returncode, error, stdout, stderr, secrets)
            return fail(category, reason, **common)
        if error is not None:
            return fail(
                FailureCategory.MODEL_FAILURE,
                f"OpenCode exited 0 but reported an error: {_describe(error, secrets)}",
                **common,
            )
        if not parsed.events:
            return fail(
                FailureCategory.INVALID_RESULT,
                "OpenCode exited 0 but produced no parseable JSON events",
                **common,
            )
        if files is None:
            reason = f"could not verify changes: {metadata['change_detection_reason']}"
            return fail(FailureCategory.INVALID_RESULT, reason, **common)
        if not files:
            reason = "OpenCode exited 0 but the workspace is unchanged"
            refused = permission_refusals(parsed.events)
            if refused:
                reason += (
                    ": a request outside the repository was refused ("
                    + "; ".join(refused[:3])
                    + "), which ends a headless session"
                )
            said = last_message(parsed.events)
            if said:
                said = scrub(redact_text(said, secrets))
                if len(said) > _LAST_MESSAGE_CHARS:
                    said = said[: _LAST_MESSAGE_CHARS - 1] + "…"
                reason += f'; the agent\'s last message: "{said}"'
            return _build(
                task, started_at, clock, CodingStatus.NO_CHANGES, FailureCategory.NO_CHANGES,
                reason,
                **common,
            )  # fmt: skip
        return _build(task, started_at, clock, CodingStatus.SUCCESS, None, None, **common)


def _classify_failure(
    exit_code: int | None,
    error: ErrorEvent | None,
    stdout: str,
    stderr: str,
    secrets: Sequence[str],
) -> tuple[FailureCategory, str]:
    # An error event means the model/provider side failed (a bad model id, for instance,
    # only surfaces as a generic "Unexpected server error"), so it is not text-matched.
    if error is not None:
        return FailureCategory.MODEL_FAILURE, (
            f"OpenCode exited {exit_code}: {_describe(error, secrets)}"
        )
    tail = redact_text(stderr.strip() or stdout.strip(), secrets)[-_REASON_CHARS:]
    category = (
        FailureCategory.MODEL_FAILURE
        if _MODEL_ERROR_RE.search(stderr + "\n" + stdout)
        else FailureCategory.COMMAND_FAILURE
    )
    return category, f"OpenCode exited {exit_code}" + (f": {tail}" if tail else "")


def _describe(error: ErrorEvent, secrets: Sequence[str]) -> str:
    status = f" (HTTP {error.status_code})" if error.status_code is not None else ""
    message = redact_text(
        error.message.strip().splitlines()[0] if error.message.strip() else "", secrets
    )
    return f"{error.name}{status}: {message[:_REASON_CHARS]}".rstrip(": ")


def _tail(text: str, metadata: dict[str, Any], key: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    metadata[f"{key}_truncated"] = True
    return text[-MAX_OUTPUT_CHARS:]


def _build(
    task: CodingTask,
    started_at: datetime,
    clock: float,
    status: CodingStatus,
    category: FailureCategory | None,
    reason: str | None,
    *,
    exit_code: int | None = None,
    stdout: str = "",
    stderr: str = "",
    changed_files: list[str] | None = None,
    usage: Usage | None = None,
    metadata: dict[str, Any] | None = None,
) -> CodingResult:
    usage = usage or Usage()
    return CodingResult(
        status=status,
        failure_category=category,
        failure_reason=reason,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        started_at=started_at,
        ended_at=max(datetime.now(UTC), started_at),
        duration_seconds=time.monotonic() - clock,
        changed_files=changed_files or [],
        model=task.model,
        provider=task.provider,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        estimated_cost_usd=usage.estimated_cost_usd,
        harness_name=OpenCodeHarness.name,
        raw_metadata=metadata or {},
    )


def _log(task: CodingTask, workspace: Path, result: CodingResult) -> None:
    logger.info(
        "opencode run finished task_id=%s workflow_id=%s model=%s/%s workspace=%s status=%s "
        "duration=%.1fs exit_code=%s changed_files=%d",
        task.task_id,
        task.workflow_id,
        task.provider,
        task.model,
        workspace,
        result.status,
        result.duration_seconds,
        result.exit_code,
        len(result.changed_files),
    )
