"""The browser walk as data: a few steps per acceptance criterion, in a small fixed vocabulary.

A model does not write code that is then run. It writes this list of steps; a fixed, factory-owned
runner (``container_runner.py``, inside the preview image) interprets them. So the "script" that
touches the browser can only click, type, wait and look, on pages of the site under test, and a
badly worded step fails as a step, never as arbitrary code.

Limits keep a walk short and cheap: steps per criterion, criteria per walk, and the length of every
text a step carries.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

MAX_CRITERIA = 12
MAX_STEPS_PER_CRITERION = 25
MAX_TEXT = 200
_PATH = re.compile(r"^/[A-Za-z0-9_\-./%~!$&'()*+,;=:@?#\[\]]*$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,40}$")
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


class _Step(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Goto(_Step):
    op: Literal["goto"]
    #: A path on the site under test ("/books/1"), never an address.
    path: str = Field(max_length=MAX_TEXT)

    @field_validator("path")
    @classmethod
    def _site_path(cls, value: str) -> str:
        if value.startswith("//") or not _PATH.fullmatch(value):
            raise ValueError("goto takes a path on the site such as /books, not an address")
        return value


class Click(_Step):
    op: Literal["click"]
    selector: str = Field(min_length=1, max_length=MAX_TEXT)


class Fill(_Step):
    op: Literal["fill"]
    selector: str = Field(min_length=1, max_length=MAX_TEXT)
    value: str = Field(max_length=MAX_TEXT)


class Press(_Step):
    op: Literal["press"]
    key: str = Field(min_length=1, max_length=30)


class WaitText(_Step):
    op: Literal["wait_text"]
    text: str = Field(min_length=1, max_length=MAX_TEXT)


class ExpectVisible(_Step):
    op: Literal["expect_visible"]
    selector: str = Field(min_length=1, max_length=MAX_TEXT)


class ExpectText(_Step):
    op: Literal["expect_text"]
    selector: str = Field(min_length=1, max_length=MAX_TEXT)
    contains: str = Field(min_length=1, max_length=MAX_TEXT)


class ExpectUrl(_Step):
    op: Literal["expect_url"]
    contains: str = Field(min_length=1, max_length=MAX_TEXT)


class ExpectCount(_Step):
    op: Literal["expect_count"]
    selector: str = Field(min_length=1, max_length=MAX_TEXT)
    at_least: int = Field(ge=0, le=1000)


class SetViewport(_Step):
    op: Literal["viewport"]
    width: int = Field(ge=240, le=2560)
    height: int = Field(ge=320, le=4000)


class Screenshot(_Step):
    op: Literal["screenshot"]
    name: str

    @field_validator("name")
    @classmethod
    def _safe_name(cls, value: str) -> str:
        if not _NAME.fullmatch(value):
            raise ValueError("screenshot names are lower-case letters, digits, - and _")
        return value


Step = Annotated[
    Goto
    | Click
    | Fill
    | Press
    | WaitText
    | ExpectVisible
    | ExpectText
    | ExpectUrl
    | ExpectCount
    | SetViewport
    | Screenshot,
    Field(discriminator="op"),
]


class CriterionWalk(_Step):
    #: 1-based position in the story's acceptance criteria.
    index: int = Field(ge=1, le=200)
    steps: list[Step] = Field(max_length=MAX_STEPS_PER_CRITERION)


class WalkPlan(_Step):
    criteria: list[CriterionWalk] = Field(max_length=MAX_CRITERIA)

    @field_validator("criteria")
    @classmethod
    def _unique(cls, value: list[CriterionWalk]) -> list[CriterionWalk]:
        indexes = [c.index for c in value]
        if len(set(indexes)) != len(indexes):
            raise ValueError("each criterion appears once")
        return value


def parse_plan(raw: str) -> WalkPlan:
    """The plan in a model's answer (a JSON object, possibly fenced). Raises ``ValueError``."""
    text = _FENCE.sub("", raw.strip()).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("the answer holds no JSON object")
    try:
        return WalkPlan.model_validate(json.loads(text[start : end + 1]))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ValueError(str(exc)[:600]) from exc
