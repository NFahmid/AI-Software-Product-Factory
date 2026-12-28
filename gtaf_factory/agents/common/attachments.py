"""The files of a request, as the planning agents get them.

A declared input type like the agents' others: the orchestrator builds it from the stored files
(``gtaf_factory.orchestrator.attachments``); an agent only shows it to its model, as data.
"""

from __future__ import annotations

from dataclasses import dataclass

ATTACHMENTS_HEADING = "# Files attached to the request"


@dataclass(frozen=True, slots=True)
class RequestAttachments:
    #: The data block: each file's name, purpose and its text or description, fenced.
    block: str
    #: The contents of the text files only: words the person wrote. An image's description is a
    #: model's wording, so checks that judge the person's phrasing leave it out.
    own_words: str
    count: int


def attachments_message(attachments: RequestAttachments) -> str:
    return f"{ATTACHMENTS_HEADING}\n\n{attachments.block}"


__all__ = ["ATTACHMENTS_HEADING", "RequestAttachments", "attachments_message"]
