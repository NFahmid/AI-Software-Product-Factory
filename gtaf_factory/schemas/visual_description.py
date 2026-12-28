"""What the visual description model returns: a short "what changed" per page.

Not an artefact: the text is stored in the screenshot manifest next to the before/after images and
shown as data in the review viewer. Strict like every agent output: unknown keys are a contract
violation, and every text is length-bounded.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_DESCRIBED_PAGES = 12


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PageDescription(_Strict):
    #: The route of the page, as given (``/about``).
    route: str = Field(..., min_length=1, max_length=300)
    viewport: Literal["mobile", "desktop", "both"]
    #: One or two sentences: what a person sees differently after the change.
    summary: str = Field(..., min_length=1, max_length=600)
    #: The visible differences, one short line each, most noticeable first.
    changes: list[str] = Field(default_factory=list, max_length=8)


class VisualDescription(_Strict):
    pages: list[PageDescription] = Field(default_factory=list, max_length=MAX_DESCRIBED_PAGES)


__all__ = ["MAX_DESCRIBED_PAGES", "PageDescription", "VisualDescription"]
