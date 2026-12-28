"""Turn a ``ValidationRunResult`` into the content of a ``CI_RESULT`` artefact.

Pure functions: no database, no Docker. Two things are produced from one run:

* the ``CI_RESULT`` content (``gtaf_factory.schemas.ci_result.CiResultArtefact``): per-check detail with each
  output stream capped to a head and a tail, and
* the content of a separate logs artefact (``CiLogsArtefact``) with the full redacted output.

Rules applied to every piece of text that is stored:

* **Redaction first.** Registered secrets, token patterns and secret-looking ``KEY=value``
  pairs are masked (``gtaf_factory.factory_common.redaction``), then the result is scanned
  (``gtaf_factory.engineering.secret_scan``); if the scanner still finds something, the text is withheld and
  replaced by a marker. A secret therefore never reaches the store, capped or not.
* **Truncation is never silent.** A capped stream keeps its head and tail, carries an inline
  marker with the number of omitted characters, and records ``truncated``, ``omitted_chars`` and
  ``original_chars``. ``source_truncated`` says the sandbox had already cut the stream.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from gtaf_factory.engineering.secret_scan import scan_text
from gtaf_factory.factory_common.redaction import REDACTED, default_redactor, redact_secrets
from gtaf_factory.schemas.ci_result import CI_LOGS_SCHEMA, CI_RESULT_SCHEMA, CheckStatus
from gtaf_factory.validation_engine.models import CheckResult, ValidationRunResult

# What one stream may take up inside the CI_RESULT artefact. The tail gets the larger share:
# the end of the output is where a failure is explained.
HEAD_CHARS = 2_000
TAIL_CHARS = 6_000
MAX_EXCERPT_CHARS = HEAD_CHARS + TAIL_CHARS

WITHHELD = "[output withheld: a secret scan matched]"


def truncation_marker(omitted: int) -> str:
    return f"\n[... {omitted} characters omitted ...]\n"


@dataclass(frozen=True)
class CleanText:
    text: str
    redacted: bool  # something was masked, or the whole text was withheld


def clean_text(text: str, known_secrets: Iterable[str] = ()) -> CleanText:
    """Mask secrets in ``text``; withhold it entirely if a scan still finds one."""
    known = [s for s in known_secrets if s]
    masked = redact_secrets(default_redactor.redact(text), known)
    if scan_text(masked, known=known):
        return CleanText(WITHHELD, True)
    # The engine already masked what the shared redactor knows, so a marker counts too.
    return CleanText(masked, masked != text or REDACTED in masked)


def cap_text(text: str, head: int = HEAD_CHARS, tail: int = TAIL_CHARS) -> tuple[str, int]:
    """``(text, omitted_chars)``: the text itself when it fits, else head + marker + tail."""
    if len(text) <= head + tail:
        return text, 0
    omitted = len(text) - head - tail
    return text[:head] + truncation_marker(omitted) + (text[-tail:] if tail else ""), omitted


def _excerpt(stream: CleanText, *, source_truncated: bool) -> dict[str, Any]:
    text, omitted = cap_text(stream.text)
    return {
        "text": text,
        "truncated": omitted > 0,
        "original_chars": len(stream.text),
        "omitted_chars": omitted,
        "source_truncated": source_truncated,
        "redacted": stream.redacted,
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _check_content(check: CheckResult, known: list[str]) -> dict[str, Any]:
    reason = clean_text(check.failure_reason, known).text if check.failure_reason else None
    return {
        "name": check.name,
        "kind": check.kind.value,
        "command": clean_text(check.command, known).text,
        "required": check.required,
        "working_directory": check.working_directory,
        "timeout_seconds": check.timeout_seconds,
        "status": check.status.value,
        "exit_code": check.exit_code,
        "started_at": _iso(check.started_at),
        "ended_at": _iso(check.ended_at),
        "duration_seconds": round(check.duration_seconds, 3),
        "failure_category": check.failure_category.value if check.failure_category else None,
        "failure_reason": reason,
        "stdout": _excerpt(
            clean_text(check.stdout, known), source_truncated=check.stdout_truncated
        ),
        "stderr": _excerpt(
            clean_text(check.stderr, known), source_truncated=check.stderr_truncated
        ),
        **(
            {"fails_on_base": check.fails_on_base, "base_commit": check.base_commit}
            if check.fails_on_base is not None
            else {}
        ),
    }


def build_logs_content(
    run: ValidationRunResult,
    *,
    workflow_id: str,
    run_id: str,
    iteration: int,
    known_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """Content of the logs artefact: the full redacted output of every check."""
    known = [s for s in known_secrets if s]
    return {
        "schema_version": CI_LOGS_SCHEMA,
        "run_id": run_id,
        "workflow_id": workflow_id,
        "iteration": iteration,
        "checks": [
            {
                "name": c.name,
                "stdout": clean_text(c.stdout, known).text,
                "stderr": clean_text(c.stderr, known).text,
                "stdout_source_truncated": c.stdout_truncated,
                "stderr_source_truncated": c.stderr_truncated,
            }
            for c in run.checks
        ],
    }


def build_ci_result_content(
    run: ValidationRunResult,
    *,
    workflow_id: str,
    run_id: str,
    iteration: int,
    source_engineering_run_id: str,
    source_engineering_run_version: int,
    image: str | None,
    network_mode: str,
    full_logs_artefact_id: str | None,
    known_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """Content of the ``CI_RESULT`` artefact. Not validated here: the caller validates it."""
    known = [s for s in known_secrets if s]
    by_status = Counter(c.status for c in run.checks)
    return {
        "schema_version": CI_RESULT_SCHEMA,
        "run_id": run_id,
        "workflow_id": workflow_id,
        "iteration": iteration,
        "source_engineering_run_id": source_engineering_run_id,
        "source_engineering_run_version": source_engineering_run_version,
        "status": run.status.value,
        "started_at": run.started_at.isoformat(),
        "ended_at": run.ended_at.isoformat(),
        "duration_seconds": round(run.duration_seconds, 3),
        "counts": {
            "total": len(run.checks),
            **{status.value: by_status.get(status, 0) for status in CheckStatus},
        },
        "required_checks": [c.name for c in run.checks if c.required],
        "failed_required_checks": run.required_failures,
        "checks": [_check_content(c, known) for c in run.checks],
        "output_limits": {
            "max_excerpt_chars": MAX_EXCERPT_CHARS,
            "head_chars": HEAD_CHARS,
            "tail_chars": TAIL_CHARS,
        },
        "environment": {"image": image, "network_mode": network_mode},
        "full_logs_artefact_id": full_logs_artefact_id,
        "ui_findings": [_finding(f, known) for f in run.ui_findings],
    }


def _finding(finding: dict[str, Any], known: list[str]) -> dict[str, Any]:
    """A UI finding as stored: its text fields cleaned like any other output."""
    out = dict(finding)
    for key in ("message", "fix", "snippet"):
        if isinstance(out.get(key), str):
            out[key] = clean_text(out[key], known).text
    return out
