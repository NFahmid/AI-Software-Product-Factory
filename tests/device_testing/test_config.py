"""The ``device_tests:`` config section: strict, with clear errors."""

from __future__ import annotations

import json

import pytest

from gtaf_factory.validation_engine import ValidationConfigError, parse_validation_config

BASE = "checks:\n  - {name: build, command: 'flutter build apk --debug'}\n"
SECTION = {
    "backend": "fake",
    "kind": "robo",
    "apk": "build/app/outputs/flutter-apk/app-debug.apk",
    "devices": [{"model": "MediumPhone.arm", "version": "34"}],
}


def load(**changes):
    section = {**SECTION, **changes}
    return parse_validation_config(BASE + f"device_tests: {json.dumps(section)}\n")


def test_a_valid_section_loads_with_advisory_by_default():
    tests = load().device_tests
    assert tests is not None and tests.required is False
    assert tests.devices[0].locale == "en" and tests.timeout_seconds == 300


def test_no_section_means_no_device_tests():
    assert parse_validation_config(BASE).device_tests is None


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"kind": "instrumentation"}, "test_apk"),
        ({"test_apk": "x/test.apk"}, "only for kind: instrumentation"),
        ({"apk": "../outside.apk"}, "inside the repository"),
        ({"apk": "/abs/app.apk"}, "inside the repository"),
        ({"surprise": 1}, "surprise"),
        ({"timeout_seconds": 1500}, "max_device_minutes"),
        ({"devices": []}, "devices"),
        ({"devices": [{"model": "x", "version": "thirty"}]}, "version"),
    ],
)
def test_bad_sections_are_rejected_with_a_clear_message(changes, message):
    with pytest.raises(ValidationConfigError) as err:
        load(**changes)
    assert message in " ".join(err.value.problems)


def test_instrumentation_with_a_test_apk_is_valid():
    tests = load(kind="instrumentation", test_apk="build/**/app-debug-androidTest.apk")
    assert tests.device_tests.test_apk.endswith("androidTest.apk")
