"""Credential boundaries. Works on environment variable *names* only; values are
never read, logged or returned by this module."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from gtaf_factory.policy_engine import rules
from gtaf_factory.policy_engine.invariants import (
    ALWAYS_DENIED_ENV_PREFIXES_FOR_SANDBOX,
    ALWAYS_DENIED_ENV_SUBSTRINGS_FOR_SANDBOX,
    MIN_PRODUCTION_CREDENTIAL_PATTERNS,
    SECRET_LOOKING_ENV_SUBSTRINGS,
)
from gtaf_factory.policy_engine.models import ENV_NAME_RE, CredentialsPolicy


@dataclass(frozen=True)
class EnvFinding:
    name: str
    rule_id: str
    reason: str


def production_patterns(policy: CredentialsPolicy) -> tuple[re.Pattern[str], ...]:
    return tuple(
        re.compile(p, re.IGNORECASE)
        for p in (*MIN_PRODUCTION_CREDENTIAL_PATTERNS, *policy.additional_production_patterns)
    )


def is_production_name(name: str, patterns: Iterable[re.Pattern[str]]) -> bool:
    return any(p.search(name) for p in patterns)


def credential_names_for(component: str, policy: CredentialsPolicy) -> tuple[str, ...]:
    creds = policy.components.get(component)
    return creds.allowed if creds else ()


def sandbox_always_denied(name: str) -> bool:
    upper = name.upper()
    return upper.startswith(ALWAYS_DENIED_ENV_PREFIXES_FOR_SANDBOX) or any(
        s in upper for s in ALWAYS_DENIED_ENV_SUBSTRINGS_FOR_SANDBOX
    )


def looks_secret(name: str) -> bool:
    upper = name.upper()
    return any(s in upper for s in SECRET_LOOKING_ENV_SUBSTRINGS)


def evaluate_factory_environment(
    names: Iterable[str], policy: CredentialsPolicy
) -> list[EnvFinding]:
    patterns = production_patterns(policy)
    return [
        EnvFinding(name, rules.CREDENTIAL_PRODUCTION_PATTERN, "production credential name")
        for name in sorted(set(names))
        if is_production_name(name, patterns)
    ]


#: The one value a check's environment may give a variable whose name looks secret: a fixed text
#: that cannot carry a real secret (``SECRET_KEY`` a Django test run needs set to something).
PLACEHOLDER_VALUE = "factory-test-placeholder"


def evaluate_sandbox_environment(
    names: Iterable[str], policy: CredentialsPolicy, *, placeholders: Iterable[str] = ()
) -> list[EnvFinding]:
    """A sandbox variable must be non-secret, or an explicitly allowed sandbox secret.

    ``placeholders``: names whose value is ``PLACEHOLDER_VALUE``; a secret-looking name is allowed
    for them (never one that is always denied or matches a production pattern)."""
    placeholder_names = set(placeholders)
    patterns = production_patterns(policy)
    allowed_secrets = set(credential_names_for("sandbox_container", policy))
    findings: list[EnvFinding] = []
    for name in sorted(set(names)):
        if sandbox_always_denied(name):
            findings.append(
                EnvFinding(name, rules.CREDENTIAL_SANDBOX_DENIED, "never allowed in a sandbox")
            )
        elif is_production_name(name, patterns):
            findings.append(
                EnvFinding(name, rules.CREDENTIAL_PRODUCTION_PATTERN, "production credential name")
            )
        elif not ENV_NAME_RE.fullmatch(name):
            findings.append(EnvFinding(name, rules.CREDENTIAL_NOT_ALLOWED, "invalid name"))
        elif looks_secret(name) and name not in allowed_secrets and name not in placeholder_names:
            findings.append(
                EnvFinding(name, rules.CREDENTIAL_NOT_ALLOWED, "secret not allowed for the sandbox")
            )
    return findings
