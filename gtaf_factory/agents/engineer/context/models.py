"""Typed values passed between the context-assembly steps. No secrets, no workflow history."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from gtaf_factory.agents.engineer.models import CodingTask, RepositoryMetadata


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class MrComment(_Frozen):
    """One review discussion from the open Draft MR (untrusted text, already scrubbed and capped)."""

    discussion_id: str
    author: str
    body: str
    file_path: str | None = None
    line: int | None = None


class InstructionFile(_Frozen):
    """One repository instruction file, already redacted and size-limited."""

    path: str
    text: str
    size_bytes: int
    omitted_bytes: int = 0

    @property
    def truncated(self) -> bool:
        return self.omitted_bytes > 0


class RepositoryContext(_Frozen):
    """Small, typed view of a checked-out repository. All text is untrusted data."""

    metadata: RepositoryMetadata
    marker_files: list[str] = Field(default_factory=list)
    instruction_files: list[InstructionFile] = Field(default_factory=list)
    # Files that exist on the allowlist but were not loaded, with the reason.
    skipped_files: list[str] = Field(default_factory=list)
    file_tree: list[str] = Field(default_factory=list)
    tree_omitted_entries: int = 0
    tree_source: Literal["git", "walk", "none"] = "none"


FeedbackKind = Literal["criterion", "blocking", "test_gap", "security", "non_blocking", "ci_check"]


class FeedbackItem(_Frozen):
    kind: FeedbackKind
    text: str

    def render(self) -> str:
        return f"[{self.kind}] {self.text}"


class ReviewFeedback(_Frozen):
    """The actionable part of the latest review (empty on iteration 1)."""

    review_artefact_id: str | None = None
    review_id: str | None = None
    review_version: int | None = None
    # What the review decided and which iteration it judged (None when a review/1 has no iteration).
    review_decision: str | None = None
    review_iteration: int | None = None
    items: list[FeedbackItem] = Field(default_factory=list)
    omitted_items: int = 0

    def as_strings(self) -> list[str]:
        return [item.render() for item in self.items]


class ArtefactRef(_Frozen):
    """Identifies exactly which artefact version an input came from."""

    artefact_id: str
    version: int
    content_hash: str | None = None


class ContextManifest(_Frozen):
    """What was sent to the Engineer and which artefacts produced it."""

    workflow_id: str
    iteration: int
    template_version: str
    strategy: str
    story: ArtefactRef
    design: ArtefactRef
    review: ArtefactRef | None = None
    instructions_sha256: str
    section_chars: dict[str, int]
    total_chars: int
    # chars / 4, an estimate and not a tokenizer count.
    estimated_tokens: int
    truncations: dict[str, bool]
    repository: dict[str, object]
    limits: dict[str, int]
    model: str
    provider: str
    timeout_seconds: int
    validation_commands: list[str] = Field(default_factory=list)


class AssembledContext(_Frozen):
    """The finished ``CodingTask`` plus its manifest."""

    task: CodingTask
    manifest: ContextManifest
    # The persisted ENGINEERING_TASK artefact (lineage id), when it was recorded.
    manifest_artefact_id: str | None = None
