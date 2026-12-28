"""Size budgets for the Engineering context, and the visible-truncation helper.

Limits are in characters (the unit the rendered text is measured in). Required
sections (story, acceptance criteria, design) are never truncated: exceeding their
limit raises ``ContextTooLargeError`` so an oversized design is noticed, not clipped.
Optional sections (review feedback, repository material) are truncated, always with a
visible ``[truncated: N bytes omitted]`` marker.

Every limit can be overridden with an ``ENGINEER_CONTEXT_<FIELD>`` environment variable
(or ``.env`` entry), e.g. ``ENGINEER_CONTEXT_TOTAL_MAX_CHARS=80000``.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ContextTooLargeError(Exception):
    """The required sections alone do not fit the budget (nothing was truncated)."""

    def __init__(self, message: str, sizes: dict[str, int], limits: dict[str, int]) -> None:
        self.sizes = sizes
        self.limits = limits
        super().__init__(message)


class ContextBudget(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ENGINEER_CONTEXT_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Whole rendered instructions. Roughly 28k tokens at the chars/4 estimate.
    total_max_chars: int = Field(default=110_000, gt=0)
    # Required sections: exceeding any of these is an error, never a truncation.
    story_max_chars: int = Field(default=8_000, gt=0)
    acceptance_criteria_max_chars: int = Field(default=8_000, gt=0)
    # A UI change that touches the whole app (a theme, a layout) yields a 30-40k design; below
    # that it was refused outright and the workflow failed at the engineering context step.
    design_max_chars: int = Field(default=50_000, gt=0)
    # The list of the request's files with the descriptions the person corrected (five images of
    # 4,000 characters fit).
    attachments_max_chars: int = Field(default=24_000, gt=0)
    # Optional: truncated visibly. Feedback is kept even when it must be clipped.
    feedback_max_chars: int = Field(default=8_000, gt=0)
    feedback_item_max_chars: int = Field(default=600, gt=0)
    feedback_max_items_per_kind: int = Field(default=20, gt=0)
    # The project style guide (design system, code style, example files): its own budget, so it
    # neither crowds out the contracts nor is crowded out by them. 0 leaves it out.
    style_guide_max_chars: int = Field(default=20_000, ge=0)
    # The existing pages and components closest to the story, verbatim (the files the change is
    # built like). 0 leaves them out.
    reference_files_max_chars: int = Field(default=16_000, ge=0)
    repo_instructions_max_chars: int = Field(default=12_000, ge=0)
    repo_instruction_file_max_chars: int = Field(default=6_000, gt=0)
    file_tree_max_chars: int = Field(default=3_000, ge=0)
    file_tree_max_entries: int = Field(default=200, ge=0)
    file_tree_max_depth: int = Field(default=3, ge=1)

    def limits(self) -> dict[str, int]:
        return self.model_dump()


def estimate_tokens(chars: int) -> int:
    """Rough token estimate (chars / 4, rounded up). An estimate, not a tokenizer count."""
    return (chars + 3) // 4


def truncate_text(text: str, max_chars: int) -> tuple[str, int]:
    """Cut ``text`` to ``max_chars`` and append a visible marker.

    Returns ``(text, omitted_bytes)``; ``omitted_bytes`` is 0 when nothing was cut. The
    marker counts UTF-8 bytes omitted, and is included within ``max_chars`` where the
    limit leaves room for it.
    """
    if len(text) <= max_chars:
        return text, 0
    marker_room = 48  # "\n[truncated: 12345678 bytes omitted]" fits comfortably
    keep = max(0, max_chars - marker_room)
    kept = text[:keep]
    omitted = len(text.encode("utf-8")) - len(kept.encode("utf-8"))
    return f"{kept}\n[truncated: {omitted} bytes omitted]", omitted
