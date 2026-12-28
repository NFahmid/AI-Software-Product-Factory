"""Test-only fault injection for the engineering run.

Wrappers around the fakes of ``run_support`` that fail in a chosen way at a chosen step and
attempt ("rate-limit twice, then succeed"). They live under ``tests/`` so no shipped module can
import them, no setting or environment variable turns them on, and ``FaultInjector`` refuses to be
built outside a pytest session. ``test_fault_injection_guard`` asserts all three.

Targets (the first matching key wins):

* ``gitlab.<method>``: any method of the GitLab collaborator (``clone_repository``,
  ``push_branch``, ``verify_repository``, ...);
* ``sandbox.baseline`` / ``sandbox.post-run`` / ``sandbox.run``: a test run in the sandbox;
* ``docker.info`` / ``docker.remove``: the Docker CLI used by pre-flight and cleanup;
* ``harness``: the coding harness (raise, return a canned result, or post-process the real one).
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gtaf_factory.agents.engineer.harness import CodingHarness
from gtaf_factory.agents.engineer.models import CodingResult, CodingTask
from gtaf_factory.sandbox.models import SandboxResult, SandboxSpec

# What an effect may be: an exception to raise, a callable that raises or returns a replacement.
Effect = BaseException | Callable[..., Any]


@dataclass
class _Fault:
    target: str
    effect: Effect
    # 1-based call numbers of the target on which the fault fires.
    on_calls: frozenset[int]


@dataclass
class FaultInjector:
    """Holds the plan and counts the calls per target."""

    faults: list[_Fault] = field(default_factory=list)
    calls: dict[str, int] = field(default_factory=dict)
    fired: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if "pytest" not in sys.modules:
            raise RuntimeError("fault injection is only available inside a pytest session")

    def fail(
        self, target: str, effect: Effect, *, times: int = 1, on_calls: set[int] | None = None
    ) -> FaultInjector:
        """Fire ``effect`` on the first ``times`` calls of ``target`` (or on ``on_calls``)."""
        calls = frozenset(on_calls) if on_calls is not None else frozenset(range(1, times + 1))
        self.faults.append(_Fault(target, effect, calls))
        return self

    def always(self, target: str, effect: Effect) -> FaultInjector:
        return self.fail(target, effect, on_calls=set(range(1, 1000)))

    def _next(self, *targets: str) -> tuple[str, Effect | None]:
        for target in targets:  # count every target first, then look for a fault that fires
            self.calls[target] = self.calls.get(target, 0) + 1
        for target in targets:
            for fault in self.faults:
                if fault.target == target and self.calls[target] in fault.on_calls:
                    self.fired.append(f"{target}#{self.calls[target]}")
                    return target, fault.effect
        return targets[0], None

    def apply(self, *targets: str, **context: Any) -> Any:
        """Run the fault planned for this call, if any: raises, or returns a replacement value
        (``None`` means "no fault, carry on")."""
        _, effect = self._next(*targets)
        if effect is None:
            return None
        if isinstance(effect, BaseException):
            raise effect
        return effect(**context)


class FaultInjectingGitLab:
    def __init__(self, inner: Any, injector: FaultInjector) -> None:
        self._inner = inner
        self._injector = injector

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if name.startswith("_") or not callable(attr):
            return attr

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self._injector.apply(f"gitlab.{name}")
            return attr(*args, **kwargs)

        return wrapper


class FaultInjectingRunner:
    def __init__(self, inner: Any, injector: FaultInjector) -> None:
        self._inner = inner
        self._injector = injector

    @property
    def policy(self) -> Any:
        return self._inner.policy

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def run(self, spec: SandboxSpec, *, context: Any = "validation") -> SandboxResult:
        key = (
            "sandbox.baseline"
            if spec.run_id.endswith("-baseline")
            else "sandbox.post-run"
            if spec.run_id.endswith("-post-run")
            else "sandbox.run"
        )
        replaced = self._injector.apply(key, "sandbox.run", spec=spec)
        if replaced is not None:
            return replaced  # type: ignore[no-any-return]
        return self._inner.run(spec, context=context)  # type: ignore[no-any-return]


class FaultInjectingDockerCli:
    def __init__(self, inner: Any, injector: FaultInjector) -> None:
        self._inner = inner
        self._injector = injector

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if name.startswith("_") or not callable(attr):
            return attr

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if name == "run" and args and list(args[0])[:1] == ["info"]:
                self._injector.apply("docker.info")
            elif name == "remove":
                self._injector.apply("docker.remove")
            return attr(*args, **kwargs)

        return wrapper


class FaultInjectingHarness(CodingHarness):
    """Wraps a harness. An effect may raise, return a ``CodingResult`` to use instead, or take the
    real result (``inner``) and return a modified one."""

    name = "fault-injecting"

    def __init__(self, inner: CodingHarness, injector: FaultInjector) -> None:
        self._inner = inner
        self._injector = injector
        self.attempts: list[Path] = []

    def run(self, task: CodingTask, workspace: Path) -> CodingResult:
        self.attempts.append(workspace)
        self.name = getattr(self._inner, "name", self.name)  # type: ignore[misc]
        replaced = self._injector.apply(
            "harness", task=task, workspace=workspace, inner=self._inner
        )
        if replaced is not None:
            return replaced  # type: ignore[no-any-return]
        return self._inner.run(task, workspace)
