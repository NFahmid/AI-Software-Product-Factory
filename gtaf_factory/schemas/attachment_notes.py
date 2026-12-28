"""What the vision model returns about one attached image, and the text kept of it.

Not an artefact: the rendered text is stored with the attachment (``workflow_attachments.notes``),
where the person can rewrite it, and it is what the agents without eyes read. Strict like every
agent output: unknown keys are a contract violation, and every text is length-bounded.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

_Line = Annotated[str, Field(min_length=1, max_length=400)]


class AttachmentNotes(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    #: One to three sentences: what the picture shows.
    summary: str = Field(..., min_length=1, max_length=800)
    #: The words in the picture, as written, in reading order.
    visible_text: list[_Line] = Field(default_factory=list, max_length=80)
    #: The elements, where they are and how they are arranged.
    layout: list[_Line] = Field(default_factory=list, max_length=30)
    colours: list[_Line] = Field(default_factory=list, max_length=15)
    #: For a screenshot of a bug: what visibly looks wrong. Empty when nothing does.
    problem: str = Field(default="", max_length=800)
    #: What cannot be read or told from the picture.
    unclear: list[_Line] = Field(default_factory=list, max_length=10)


def render_notes(notes: AttachmentNotes) -> str:
    """The notes as plain text a person can read and edit; empty sections are left out."""
    parts = [notes.summary]
    for heading, lines in (
        ("Visible text", notes.visible_text),
        ("Layout and elements", notes.layout),
        ("Colours", notes.colours),
    ):
        if lines:
            parts.append("\n".join([f"{heading}:", *(f"- {line}" for line in lines)]))
    if notes.problem:
        parts.append(f"Problem shown: {notes.problem}")
    if notes.unclear:
        parts.append("\n".join(["Unclear:", *(f"- {line}" for line in notes.unclear)]))
    return "\n\n".join(parts)


__all__ = ["AttachmentNotes", "render_notes"]
