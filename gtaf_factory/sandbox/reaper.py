"""Removal of orphaned sandbox containers (crash recovery).

Only containers carrying the ``ai-factory.sandbox=true`` label are ever touched.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Protocol

from gtaf_factory.factory_common.audit import AuditEvent, AuditSink
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.sandbox.command_builder import CONTAINER_NAME_PREFIX
from gtaf_factory.sandbox.policies import (
    CONTAINER_LABEL,
    COPY_ID_LABEL,
    KIND_APP,
    KIND_GATEWAY,
    SESSION_KIND_LABEL,
)

logger = get_logger(__name__)

REAPER_WORKFLOW_ID = "sandbox-reaper"
ACTOR_ID = "docker_sandbox"


class _ReaperCli(Protocol):
    def list_labelled(self, label: str) -> list[dict[str, str]]: ...
    def remove(self, name: str) -> None: ...


def _labels(raw: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    for part in raw.split(","):
        key, sep, value = part.partition("=")
        if sep:
            labels[key.strip()] = value.strip()
    return labels


def reap_run_containers(cli: _ReaperCli, workflow_id: str, run_prefix: str) -> list[str]:
    """Remove the labelled sandbox containers of one workflow whose run id starts with
    ``run_prefix`` (a capture being abandoned on exit); other containers are left alone."""
    removed: list[str] = []
    for row in cli.list_labelled(f"{CONTAINER_LABEL}=true"):
        name = row.get("Names", "").split(",")[0].strip()
        labels = _labels(row.get("Labels", ""))
        if labels.get(CONTAINER_LABEL) != "true" or not name.startswith(CONTAINER_NAME_PREFIX):
            continue
        if labels.get("ai-factory.workflow_id") != workflow_id:
            continue
        if not labels.get("ai-factory.run_id", "").startswith(run_prefix):
            continue
        cli.remove(name)
        removed.append(name)
    return removed


def reap_preview_sessions(
    cli: _ReaperCli,
    copy_is_free: Callable[[str], bool],
    audit_sink: AuditSink | None = None,
    *,
    only_copy: str | None = None,
    on_reaped: Callable[[str], None] | None = None,
) -> list[str]:
    """Remove the preview-session containers (gateways first, then apps) whose local copy is no
    longer held by a running CLI. ``copy_is_free(copy_id)`` says whether the copy's lock can be
    taken, i.e. the CLI that started the session is gone; a session whose CLI is alive is never
    touched. ``only_copy`` limits the sweep to one copy (before starting a session in it).
    ``on_reaped(copy_id)`` is called once per copy that had containers removed: their run never
    reached the check at the end of a session, so the caller checks the copy then."""
    removed: list[str] = []
    reaped_copies: list[str] = []
    free: dict[str, bool] = {}
    for kind in (KIND_GATEWAY, KIND_APP):
        for row in cli.list_labelled(f"{SESSION_KIND_LABEL}={kind}"):
            name = row.get("Names", "").split(",")[0].strip()
            labels = _labels(row.get("Labels", ""))
            if (
                labels.get(CONTAINER_LABEL) != "true"
                or labels.get(SESSION_KIND_LABEL) != kind
                or not name.startswith(CONTAINER_NAME_PREFIX)
            ):
                continue
            copy_id = labels.get(COPY_ID_LABEL, "")
            if only_copy is not None and copy_id != only_copy:
                continue
            if copy_id not in free:
                free[copy_id] = bool(copy_id) and copy_is_free(copy_id)
            if not free[copy_id]:
                continue
            cli.remove(name)
            removed.append(name)
            if copy_id not in reaped_copies:
                reaped_copies.append(copy_id)
    if on_reaped is not None:
        for copy_id in reaped_copies:
            try:
                on_reaped(copy_id)
            except Exception:
                logger.exception("Check after reaping a preview session failed")
    if removed:
        logger.warning("Reaped %d orphaned preview session container(s)", len(removed))
        if audit_sink is not None:
            try:
                audit_sink.emit(
                    AuditEvent(
                        workflow_id=REAPER_WORKFLOW_ID,
                        event_type="sandbox.preview_sessions_reaped",
                        actor_id=ACTOR_ID,
                        metadata={"containers": removed},
                    )
                )
            except Exception:
                logger.exception("Audit sink failed for sandbox.preview_sessions_reaped")
    return removed


def reap_orphaned_containers(
    cli: _ReaperCli,
    older_than_seconds: float = 0,
    audit_sink: AuditSink | None = None,
    *,
    now: float | None = None,
) -> list[str]:
    """Remove labelled sandbox containers created more than ``older_than_seconds`` ago."""
    current = now if now is not None else time.time()
    removed: list[str] = []
    for row in cli.list_labelled(f"{CONTAINER_LABEL}=true"):
        name = row.get("Names", "").split(",")[0].strip()
        labels = _labels(row.get("Labels", ""))
        # Belt and braces: the filter already matched, but re-check label and name.
        if labels.get(CONTAINER_LABEL) != "true" or not name.startswith(CONTAINER_NAME_PREFIX):
            continue
        if labels.get(SESSION_KIND_LABEL) in {KIND_APP, KIND_GATEWAY}:
            continue  # a preview session outlives a run: reap_preview_sessions decides
        try:
            created = float(labels.get("ai-factory.created_at", ""))
        except ValueError:
            created = 0.0  # unknown age: treat as old
        if current - created < older_than_seconds:
            continue
        cli.remove(name)
        removed.append(name)
    if removed:
        logger.warning("Reaped %d orphaned sandbox container(s)", len(removed))
        if audit_sink is not None:
            try:
                audit_sink.emit(
                    AuditEvent(
                        workflow_id=REAPER_WORKFLOW_ID,
                        event_type="sandbox.orphans_reaped",
                        actor_id=ACTOR_ID,
                        metadata={"containers": removed, "older_than_seconds": older_than_seconds},
                    )
                )
            except Exception:
                logger.exception("Audit sink failed for sandbox.orphans_reaped")
    return removed
