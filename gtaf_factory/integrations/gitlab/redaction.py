"""Re-export of the shared redaction utilities (moved to ``gtaf_factory.factory_common.redaction``).

Kept so existing ``gtaf_factory.integrations.gitlab.redaction`` imports keep working.
"""

from gtaf_factory.factory_common.redaction import (
    REDACTED,
    RedactingFilter,
    Redactor,
    default_redactor,
    get_logger,
    redact,
    redact_obj,
)

__all__ = [
    "REDACTED",
    "RedactingFilter",
    "Redactor",
    "default_redactor",
    "get_logger",
    "redact",
    "redact_obj",
]
