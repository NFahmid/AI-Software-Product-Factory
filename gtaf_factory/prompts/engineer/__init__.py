"""Versioned Engineering task template (the current one is ``gtaf_factory.prompts.engineer.v13``;
every earlier version stays importable so a stored task can be traced to its exact text)."""

from gtaf_factory.prompts.engineer.v13 import TEMPLATE_VERSION as CURRENT_TEMPLATE_VERSION

#: The current template plus the section about files attached to the request.
from gtaf_factory.prompts.engineer.v14 import TEMPLATE_VERSION as ATTACHMENTS_TEMPLATE_VERSION

#: The current template for a round that answers review comments on the merge request.
from gtaf_factory.prompts.engineer.v15 import TEMPLATE_VERSION as MR_COMMENTS_TEMPLATE_VERSION

__all__ = [
    "ATTACHMENTS_TEMPLATE_VERSION",
    "CURRENT_TEMPLATE_VERSION",
    "MR_COMMENTS_TEMPLATE_VERSION",
]
