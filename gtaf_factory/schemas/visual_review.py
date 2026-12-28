"""What the visual review model returns: screenshot comparisons, element by element.

Not an artefact of its own: the issues become UI findings (``VIS-10``) in the CI result, beside the
deterministic ones. Strict like every agent output: unknown keys are a contract violation.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_VISUAL_ISSUES = 15
#: ``run_metadata["purpose"]`` of the execution that compared screens with the attached mockups.
MOCKUP_PURPOSE = "mockup_check"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class VisualIssue(_Strict):
    #: The route of the changed page, as given (``/404``).
    route: str = Field(..., min_length=1)
    viewport: Literal["mobile", "desktop", "both"]
    #: The visible element, as a person would point at it ("the 'Go to Home' link").
    element: str = Field(..., min_length=1, max_length=200)
    #: What it looks like on the changed page.
    observation: str = Field(..., min_length=1, max_length=400)
    #: The same kind of element on the reference page, and how it looks there.
    reference: str = Field(..., min_length=1, max_length=300)
    suggested_fix: str = Field(..., min_length=1, max_length=400)
    blocking: bool


class VisualReview(_Strict):
    verdict: Literal["consistent", "inconsistent"]
    issues: list[VisualIssue] = Field(default_factory=list, max_length=MAX_VISUAL_ISSUES)
    summary: str = Field(..., min_length=1, max_length=600)


__all__ = ["MAX_VISUAL_ISSUES", "MOCKUP_PURPOSE", "VisualIssue", "VisualReview"]
