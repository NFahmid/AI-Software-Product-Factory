"""The manifest of one iteration's screenshots, validated on the host before it is used.

The PNGs and the numbers come out of a sandbox run over untrusted repository content, so the host
re-validates the manifest with this schema (strict, bounded) and only serves files it names whose
names match ``FILE_RE``.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SCHEMA: Literal["local-shots/1"] = "local-shots/1"
FILE_RE = re.compile(r"[0-9a-f]{16}-\d{3,4}x\d{3,4}-(?:before|after|diff)\.png")
MAX_ENTRIES = 80
MAX_TEXT = 400

State = Literal[
    "compared",  # before and after rendered; a difference image exists
    "new_page",  # no page at the baseline
    "removed",  # the page is gone after the change
    "after_failed",  # rendered before, not after: the most useful case
    "before_failed",  # could not render at the baseline
    "failed",  # neither rendered, or the capture itself failed
]
Kind = Literal["changed", "new", "extra"]
Status = Literal["done", "skipped", "failed", "no_ui"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ShotEntry(_Strict):
    route: str = Field(max_length=300)
    route_hash: str = Field(pattern=r"^[0-9a-f]{16}$")
    kind: Kind
    viewport: list[int] = Field(min_length=2, max_length=2)
    state: State
    before: str | None = None
    after: str | None = None
    diff: str | None = None
    changed_ratio: float | None = Field(default=None, ge=0, le=1)
    boxes: list[list[int]] = Field(default_factory=list, max_length=20)
    size_changed: bool | None = None
    status_before: int | None = None
    status_after: int | None = None
    #: Console errors of the page after the change (the first few), shown as data.
    errors_after: list[str] = Field(default_factory=list, max_length=5)
    error: str | None = Field(default=None, max_length=MAX_TEXT)

    @field_validator("before", "after", "diff")
    @classmethod
    def _file(cls, value: str | None) -> str | None:
        if value is not None and not FILE_RE.fullmatch(value):
            raise ValueError("not a screenshot file name")
        return value

    @field_validator("errors_after")
    @classmethod
    def _short(cls, value: list[str]) -> list[str]:
        return [v[:MAX_TEXT] for v in value]


class NotCaptured(_Strict):
    route: str | None = Field(default=None, max_length=300)
    path: str = Field(max_length=300)
    reason: str = Field(max_length=MAX_TEXT)


class Description(_Strict):
    route: str = Field(max_length=300)
    viewport: str = Field(max_length=20)
    summary: str = Field(max_length=600)
    changes: list[str] = Field(default_factory=list, max_length=8)


class Manifest(_Strict):
    schema_version: Literal["local-shots/1"] = SCHEMA
    iteration: int = Field(ge=1)
    baseline_sha: str | None = Field(default=None, max_length=40)
    commit_sha: str = Field(max_length=40)
    created_at: str = Field(max_length=40)
    status: Status
    reason: str | None = Field(default=None, max_length=MAX_TEXT)
    entries: list[ShotEntry] = Field(default_factory=list, max_length=MAX_ENTRIES)
    not_captured: list[NotCaptured] = Field(default_factory=list, max_length=50)
    removed_pages: list[NotCaptured] = Field(default_factory=list, max_length=20)
    descriptions: list[Description] = Field(default_factory=list, max_length=MAX_ENTRIES)
    description_note: str | None = Field(default=None, max_length=MAX_TEXT)

    def files(self) -> set[str]:
        return {
            name for e in self.entries for name in (e.before, e.after, e.diff) if name is not None
        }
