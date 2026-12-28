"""Keeping the Draft MRs in step with GitLab without a person asking (API server process).

``run_sync_once`` reads GitLab for every workflow whose MR waits for people (the same read-only
``MrLifecycleService.sync_all`` the CLI uses; the row lock keeps a laptop CLI and the server from
syncing one workflow twice). ``poll_forever`` repeats it every ``interval`` seconds in a worker
thread and never lets an error end the loop. ``sync_matching`` is what a webhook calls: it syncs
only the workflows whose open MR has the given iid.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.mr_sync import MrSyncState
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.merge_request.gitlab_factory import gitlab_provider
from gtaf_factory.orchestrator.merge_request.lifecycle import MrLifecycleService, SyncResult

logger = get_logger(__name__)

MIN_INTERVAL_SECONDS = 60
MAX_WEBHOOK_SYNC = 20

SessionFactory = Callable[[], Session]


def effective_interval(configured: int) -> int:
    """0 stays off; anything else is at least ``MIN_INTERVAL_SECONDS``."""
    return 0 if configured <= 0 else max(MIN_INTERVAL_SECONDS, int(configured))


def run_sync_once(
    session_factory: SessionFactory, workflow_ids: list[uuid.UUID] | None = None
) -> list[SyncResult]:
    db = session_factory()
    try:
        return MrLifecycleService(db, gitlab_provider(db)).sync_all(workflow_ids)
    finally:
        db.close()


def sync_matching(session_factory: SessionFactory, mr_iid: int) -> list[SyncResult]:
    """Sync the waiting workflows whose MR is ``!mr_iid`` (more than one when several repositories
    share an iid; each is checked against its own project by the sync)."""
    db = session_factory()
    try:
        ids = list(
            db.scalars(
                select(Workflow.workflow_id)
                .join(MrSyncState, MrSyncState.workflow_id == Workflow.workflow_id, isouter=True)
                .where(Workflow.current_state == WorkflowState.AWAITING_HUMAN_REVIEW)
                .where((MrSyncState.mr_iid == mr_iid) | (MrSyncState.workflow_id.is_(None)))
                .limit(MAX_WEBHOOK_SYNC)
            )
        )
    finally:
        db.close()
    return run_sync_once(session_factory, ids) if ids else []


async def poll_forever(session_factory: SessionFactory, interval: int) -> None:
    """Sync every ``interval`` seconds until cancelled. A failed round is logged and retried."""
    while True:
        try:
            results = await asyncio.to_thread(run_sync_once, session_factory)
            attention = sum(1 for r in results if r.needs_attention)
            if results:
                logger.info("MR sync: %d checked, %d need attention", len(results), attention)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the loop must survive any single failure
            logger.exception("MR sync round failed")
        await asyncio.sleep(interval)


__all__ = [
    "MIN_INTERVAL_SECONDS",
    "effective_interval",
    "poll_forever",
    "run_sync_once",
    "sync_matching",
]
