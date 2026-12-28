"""Pluggable on-device testing: one interface, any backend (Firebase Test Lab, a KVM emulator).

``DeviceTestBackend`` is the contract; ``run_device_tests`` drives it; ``device_tests_check``
(``gtaf_factory.device_testing.check``) turns the outcome into a CI host check. Credentials stay on the host:
the sandbox only builds the APK. See ``docs/validation-engine.md`` (the ``device_tests:`` section).
"""

from gtaf_factory.device_testing.backend import (
    BackendUnavailable,
    DeviceTestBackend,
    DeviceTestTimeout,
)
from gtaf_factory.device_testing.fake import FakeBackend
from gtaf_factory.device_testing.models import (
    BackendStatus,
    DeviceResult,
    DeviceSpec,
    DeviceTestRequest,
    DeviceTestResult,
    RunHandle,
    RunProgress,
    RunState,
    TestCaseResult,
    Verdict,
)
from gtaf_factory.device_testing.registry import (
    UnknownBackend,
    available_backends,
    create_backend,
    register_backend,
)
from gtaf_factory.device_testing.runner import run_device_tests

register_backend("fake", FakeBackend)

__all__ = [
    "BackendStatus",
    "BackendUnavailable",
    "DeviceResult",
    "DeviceSpec",
    "DeviceTestBackend",
    "DeviceTestRequest",
    "DeviceTestResult",
    "DeviceTestTimeout",
    "FakeBackend",
    "RunHandle",
    "RunProgress",
    "RunState",
    "TestCaseResult",
    "UnknownBackend",
    "Verdict",
    "available_backends",
    "create_backend",
    "register_backend",
    "run_device_tests",
]
