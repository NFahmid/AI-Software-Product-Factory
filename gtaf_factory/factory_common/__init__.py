"""Neutral shared types used by the GitLab integration, the sandbox and the policy engine.

Lives outside ``integrations/`` and ``sandbox/`` so that ``policy_engine`` can
use the redactor and audit types without importing either package (they import
the policy engine, never the reverse).
"""
