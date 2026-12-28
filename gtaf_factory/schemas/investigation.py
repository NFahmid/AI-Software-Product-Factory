"""What an investigation of the existing code found, before a story is designed.

A school-app evaluation found stories and designs written from guesses about the backend: five
actions named as "the endpoints", one marked "assumed to exist"; a second route specified for
something an existing action already did; a session mechanism written beside the helper the project
already had. The investigation reads the code the story is about first and says what it does today,
what is next to it, and what the project already has for the job. Every ``where`` is a ``path`` or
``path:line`` the service checks against the checkout before the report is used.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_ITEMS = 12


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class Behaviour(_Model):
    what: str = Field(min_length=1, max_length=400)
    where: str = Field(default="", max_length=200)


class EntryPoint(_Model):
    """A route, screen or command the story touches, or that shares a class with what it touches."""

    name: str = Field(min_length=1, max_length=200)
    where: str = Field(default="", max_length=200)
    today: str = Field(default="", max_length=400, description="What it does and who may use it.")
    relevance: Literal["must_change", "must_keep", "related"] = "related"


class Mechanism(_Model):
    """Something the project already has for what the story asks (a helper, a permission class)."""

    name: str = Field(min_length=1, max_length=200)
    where: str = Field(default="", max_length=200)
    use_for: str = Field(default="", max_length=400)


class Sibling(_Model):
    """Other code that creates the same objects, calls the same endpoints or shares the class."""

    what: str = Field(min_length=1, max_length=400)
    where: str = Field(default="", max_length=200)
    risk: str = Field(default="", max_length=400)


class Investigation(_Model):
    summary: str = Field(default="", max_length=800)
    current_behaviour: list[Behaviour] = Field(default_factory=list)
    entry_points: list[EntryPoint] = Field(default_factory=list)
    existing_mechanisms: list[Mechanism] = Field(default_factory=list)
    siblings_and_callers: list[Sibling] = Field(default_factory=list)
    open_points: list[str] = Field(default_factory=list)

    def capped(self) -> Investigation:
        """The report with every list cut to ``MAX_ITEMS`` (a model can answer with far more)."""
        return self.model_copy(
            update={
                "current_behaviour": self.current_behaviour[:MAX_ITEMS],
                "entry_points": self.entry_points[: MAX_ITEMS * 2],
                "existing_mechanisms": self.existing_mechanisms[:MAX_ITEMS],
                "siblings_and_callers": self.siblings_and_callers[:MAX_ITEMS],
                "open_points": [p[:300] for p in self.open_points[:MAX_ITEMS]],
            }
        )
