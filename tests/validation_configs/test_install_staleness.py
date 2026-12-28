"""A drafted check list whose install step differs from the stack's current one is stale."""

from gtaf_factory.orchestrator.validation_configs.service import _installs

OLD = "checks:\n- {name: install, command: 'mvn -B dependency:go-offline', kind: install}\n"
NEW = (
    "checks:\n- {name: install, command: 'mvn -B -ntp test', kind: install,timeout_seconds: 1800}\n"
)


def test_a_changed_install_step_is_noticed() -> None:
    assert _installs(OLD) != _installs(NEW)
    assert _installs(NEW) == [("mvn -B -ntp test", 1800)]
    assert _installs("not: [valid") == []
