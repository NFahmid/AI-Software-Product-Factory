"""Shared base model for artefact content schemas.

Every schema in this package validates the `Artefact.content` JSONB
payload (see database/models/artefact.py) — never the row itself.
Stable lineage identity, versioning, workflow linkage, and timestamps
already live on the `Artefact` row;
schemas intentionally do not duplicate those fields, only the
human-authored artefact ID used for human-readable traceability
(e.g. "US-001") that the SRS examples use in prose.
"""

from pydantic import BaseModel, ConfigDict


class ArtefactContentModel(BaseModel):
    """Base class for all artefact content schemas.

    `extra="forbid"` makes additional-property behavior strict: an agent
    emitting an unexpected field is a contract violation, not silently
    accepted data — required per the "avoid ambiguous fields" / "make
    validation deterministic" schema design principles.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
