"""Stack proposals: store a drafted proposal, take a person's decision, write what they approved.

The life of one proposal (``gtaf_factory.database.models.stack_proposal``)::

    propose            -> DRAFT      (stored; nothing is written anywhere)
    decide(approve)    -> APPROVED   (a person said yes to exactly these files)
    apply              -> APPLIED    (the files are in the factory repository; the registry reloads)
    record_verification-> VERIFIED   (the built image works in the sandbox) or FAILED
    decide(reject)     -> REJECTED

``apply`` refuses anything that is not an approved proposal whose files still hash to what was
approved, so what is written is what the person saw. Auditing is attached to the workflow that
needed the stack, when there is one; the factory never commits or pushes anything.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.stack_proposal import StackProposal, StackProposalStatus
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.stacks.drafting import StackDraft
from gtaf_factory.schemas.stack import StackManifest
from gtaf_factory.stacks import (
    Registry,
    StackRegistryError,
    get_registry,
    load_registry,
    reset_registry_cache,
)
from gtaf_factory.stacks.proposal import Change, apply_files, render_diff, summarize

ACTOR_ID = "stack_onboarding"


class StackProposalError(Exception):
    """A proposal cannot be decided, written or verified in its current state."""


def files_hash(files: dict[str, str]) -> str:
    blob = json.dumps(files, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class StackProposalService:
    def __init__(self, db: Session, *, sandbox_root: Path | None = None) -> None:
        self._db = db
        self._audit = AuditService(db)
        self._root = sandbox_root

    @property
    def root(self) -> Path:
        return self._root if self._root is not None else get_registry().root

    # ----- reading ---------------------------------------------------------------------------

    def get(self, proposal_id: uuid.UUID) -> StackProposal | None:
        return self._db.get(StackProposal, proposal_id)

    def latest(self, project_path: str) -> StackProposal | None:
        return self._db.scalars(
            select(StackProposal)
            .where(StackProposal.project_path == project_path)
            .order_by(StackProposal.created_at.desc())
        ).first()

    def open_for(self, project_path: str) -> StackProposal | None:
        """The proposal still on its way, if there is one.

        Not a rejected or verified one, nor one that failed to be written. A written one that
        failed verification stays open: the registry already has its stack, so without this the
        next assessment would call the stack covered and nobody would ever verify it.
        """
        row = self.latest(project_path)
        if row is None or row.status in (
            StackProposalStatus.REJECTED,
            StackProposalStatus.VERIFIED,
        ):
            return None
        if row.status is StackProposalStatus.FAILED and row.applied_at is None:
            return None
        return row

    def unverified(self, project_path: str) -> StackProposal | None:
        """The latest proposal whose stack was written but never passed its check, if no later
        proposal was verified. A revision that could not be written (FAILED, never applied) leaves
        the earlier written stack in the registry and still unverified."""
        row = self._db.scalars(
            select(StackProposal)
            .where(
                StackProposal.project_path == project_path,
                StackProposal.applied_at.is_not(None),
            )
            .order_by(StackProposal.created_at.desc())
        ).first()
        if row is None or row.status not in (
            StackProposalStatus.APPLIED,
            StackProposalStatus.FAILED,
        ):
            return None
        return row

    def supersede(self, row: StackProposal, reason: str) -> None:
        """Retire a proposal that was never written because something better replaced it (the
        stack already on disk passed its check, or a fresh revision is about to be drafted)."""
        if row.applied_at is not None or row.status in (
            StackProposalStatus.VERIFIED,
            StackProposalStatus.REJECTED,
        ):
            return
        row.status = StackProposalStatus.REJECTED
        row.error_message = reason[:2000]
        self._db.flush()

    def failed_attempts(self, project_path: str, limit: int = 4) -> list[StackProposal]:
        """Proposals for this repository whose stack was written and then failed its check,
        newest first: what the next revision must not repeat."""
        return list(
            self._db.scalars(
                select(StackProposal)
                .where(
                    StackProposal.project_path == project_path,
                    StackProposal.status == StackProposalStatus.FAILED,
                    StackProposal.applied_at.is_not(None),
                )
                .order_by(StackProposal.created_at.desc())
                .limit(limit)
            )
        )

    def recent(self, limit: int = 20) -> list[StackProposal]:
        return list(
            self._db.scalars(
                select(StackProposal).order_by(StackProposal.created_at.desc()).limit(limit)
            )
        )

    # ----- writing ---------------------------------------------------------------------------

    def propose(
        self,
        *,
        project_path: str,
        manifest: StackManifest,
        draft: StackDraft,
        registry: Registry,
        workflow_id: uuid.UUID | None = None,
        profile_id: uuid.UUID | None = None,
    ) -> StackProposal:
        usage: dict[str, Any] | None = None
        if draft.used_a_model:
            usage = {
                "model": draft.model,
                "prompt_version": draft.prompt_version,
                "input_tokens": draft.input_tokens,
                "output_tokens": draft.output_tokens,
                "estimated_cost_usd": draft.estimated_cost_usd,
            }
        row = StackProposal(
            project_path=project_path,
            workflow_id=workflow_id,
            source_profile_id=profile_id,
            status=StackProposalStatus.DRAFT,
            bundle_id=draft.bundle.id,
            image=draft.bundle.image,
            needed=list(draft.plan.needed),
            added=[t.name for t in draft.new_toolchains],
            manifest=manifest.model_dump(mode="json"),
            files=dict(draft.files),
            files_hash=files_hash(draft.files),
            diff=render_diff(self.root, draft.files),
            summary=summarize(_with(registry, draft), draft.bundle),
            findings=[str(f) for f in draft.findings],
            refusals=list(draft.refusals),
            attempts=draft.attempts,
            usage=usage,
            # The column default is the transaction's start; steps of one proposal's life can share
            # a transaction, and the latest proposal must still be the latest.
            created_at=datetime.now(UTC),
        )
        self._db.add(row)
        self._db.flush()
        self._record(
            workflow_id,
            AuditEventType.TOOL_INVOCATION,
            "stack_proposed",
            proposal_id=str(row.proposal_id),
            project=project_path,
            bundle=row.bundle_id,
            image=row.image,
            added=row.added,
            attempts=row.attempts,
            used_a_model=draft.used_a_model,
        )
        return row

    def decide(
        self,
        proposal_id: uuid.UUID,
        *,
        approve: bool,
        by: str,
        workflow_id: uuid.UUID | None = None,
    ) -> StackProposal:
        row = self._require(proposal_id)
        if row.status is not StackProposalStatus.DRAFT:
            raise StackProposalError(
                f"proposal {proposal_id} is already {row.status.value.lower()}"
            )
        if not by.strip():
            raise StackProposalError("a decision needs who decided it")
        if files_hash(row.files) != row.files_hash:
            raise StackProposalError("the stored files no longer match their hash")
        row.status = StackProposalStatus.APPROVED if approve else StackProposalStatus.REJECTED
        row.decided_by = by
        row.decided_at = datetime.now(UTC)
        self._db.flush()
        self._record(
            workflow_id or row.workflow_id,
            AuditEventType.HUMAN_APPROVAL if approve else AuditEventType.HUMAN_REJECTION,
            "stack_proposal_approved" if approve else "stack_proposal_rejected",
            actor=by,
            proposal_id=str(row.proposal_id),
            files_hash=row.files_hash,
        )
        return row

    def apply(
        self, proposal_id: uuid.UUID, *, workflow_id: uuid.UUID | None = None
    ) -> list[Change]:
        """Write the approved files into the factory repository and reload the registry."""
        row = self._require(proposal_id)
        if row.status is not StackProposalStatus.APPROVED:
            raise StackProposalError(
                f"only an approved proposal can be written; this one is {row.status.value.lower()}"
            )
        if files_hash(row.files) != row.files_hash:
            raise StackProposalError("the stored files no longer match what was approved")
        try:
            changes = apply_files(self.root, row.files, overwrite=self._ours(row))
        except Exception as exc:
            row.status = StackProposalStatus.FAILED
            row.error_message = str(exc)[:2000]
            self._db.flush()
            self._record(
                workflow_id or row.workflow_id,
                AuditEventType.FAILURE,
                "stack_apply_failed",
                proposal_id=str(row.proposal_id),
                message=str(exc)[:500],
            )
            raise StackProposalError(str(exc)) from exc
        reset_registry_cache()
        row.status = StackProposalStatus.APPLIED
        row.applied_at = datetime.now(UTC)
        self._db.flush()
        self._record(
            workflow_id or row.workflow_id,
            AuditEventType.TOOL_INVOCATION,
            "stack_applied",
            proposal_id=str(row.proposal_id),
            files=[c.path for c in changes if c.status != "unchanged"],
        )
        return changes

    def record_verification(
        self,
        proposal_id: uuid.UUID,
        result: dict[str, Any],
        *,
        ok: bool,
        workflow_id: uuid.UUID | None = None,
    ) -> StackProposal:
        row = self._require(proposal_id)
        if row.status not in (StackProposalStatus.APPLIED, StackProposalStatus.FAILED):
            raise StackProposalError(
                f"only a written proposal can be verified; this one is {row.status.value.lower()}"
            )
        row.verification = result
        row.status = StackProposalStatus.VERIFIED if ok else StackProposalStatus.FAILED
        row.verified_at = datetime.now(UTC) if ok else None
        row.error_message = None if ok else str(result.get("summary", "verification failed"))[:2000]
        self._db.flush()
        self._record(
            workflow_id or row.workflow_id,
            AuditEventType.TOOL_INVOCATION if ok else AuditEventType.FAILURE,
            "stack_verified" if ok else "stack_verification_failed",
            proposal_id=str(row.proposal_id),
            image=row.image,
            summary=str(result.get("summary", ""))[:500],
        )
        return row

    # ----- internals -------------------------------------------------------------------------

    def _ours(self, row: StackProposal) -> frozenset[str]:
        """Files this proposal may replace: ones an earlier proposal for the same bundle wrote and
        nobody has touched since (a revision of a stack that failed verification). Anything else
        that exists and differs is somebody's, and is never overwritten."""
        earlier = self._db.scalars(
            select(StackProposal).where(
                StackProposal.project_path == row.project_path,
                StackProposal.bundle_id == row.bundle_id,
                StackProposal.proposal_id != row.proposal_id,
                StackProposal.applied_at.is_not(None),
            )
        )
        ours: set[str] = set()
        # A stack written for this bundle that never passed its check is work in progress, not
        # somebody's finished work (it may even have been hand-corrected to get it working): its
        # files are what a revision is for. Without this, a hand-edited unverified stack could be
        # neither verified nor revised, and the workflow was stuck on "already exists and differs".
        pending = self.unverified(row.project_path)
        if pending is not None and pending.bundle_id == row.bundle_id:
            ours.update(p for p in row.files if (self.root / p).is_file())
        for old in earlier:
            for path, text in old.files.items():
                target = self.root / path
                if path in row.files and target.is_file():
                    if target.read_text(encoding="utf-8") == text:
                        ours.add(path)
        # A generated bundle's Dockerfile and build script are derived from its toolchains, and the
        # registry load already guarantees they are exactly that, so they are never somebody's
        # work: a revision may replace them (they differ from what the earlier proposal wrote
        # whenever the renderer has improved since, and ``gtaf_factory.stacks.regenerate`` rewrote them).
        try:
            current = load_registry(self.root)
        except StackRegistryError:
            return frozenset(ours)
        for bundle in current.bundles.values():
            if bundle.source == "rendered":
                ours.update(
                    p for p in (bundle.dockerfile, bundle.build_script) if p and p in row.files
                )
        return frozenset(ours)

    def _require(self, proposal_id: uuid.UUID) -> StackProposal:
        row = self._db.get(StackProposal, proposal_id)
        if row is None:
            raise StackProposalError(f"no stack proposal {proposal_id}")
        return row

    def _record(
        self, workflow_id: uuid.UUID | None, event: AuditEventType, name: str, **metadata: Any
    ) -> None:
        if workflow_id is None:
            return  # a proposal made outside a workflow (the /stacks screen) has no trail to join
        actor = metadata.pop("actor", None)
        self._audit.record(
            workflow_id=workflow_id,
            event_type=event,
            actor_type=AuditActorType.HUMAN if actor else AuditActorType.SYSTEM,
            actor_id=actor or ACTOR_ID,
            metadata={"event": name, **metadata},
        )


def _with(registry: Registry, draft: StackDraft) -> Registry:
    """``registry`` as if the proposal's new toolchains were in it (for the summary of what the
    proposal widens)."""
    from types import MappingProxyType

    toolchains = {**registry.toolchains, **{t.name: t for t in draft.new_toolchains}}
    bundles = {**registry.bundles, draft.bundle.id: draft.bundle}
    return Registry(registry.root, MappingProxyType(toolchains), MappingProxyType(bundles))


__all__ = ["StackProposalError", "StackProposalService", "files_hash"]
