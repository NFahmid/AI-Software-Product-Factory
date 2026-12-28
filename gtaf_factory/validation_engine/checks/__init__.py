"""Deterministic quality checks that run on the host as CI host checks.

Each module builds a ``HostCheck`` (``gtaf_factory.validation_engine.recording``): a function of the validated
checkout that returns a ``CheckResult`` and structured findings. Their mode (off, advisory,
blocking) comes from ``policies/quality_gates.yaml`` (``gtaf_factory.validation_engine.checks.gates``).
"""
