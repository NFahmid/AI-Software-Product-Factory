"""The live check of one workflow on its repository's demo copy.

``live_session`` is a context manager:

    lock -> recover a leftover change -> fetch the branch -> pause a standing app (optional)
    -> apply base..head -> install (if dependency files changed) -> build -> start -> wait ready
    -> check routes -> YIELD (the caller walks the app and reads the code)
    -> stop -> restore the copy (verified by hash) -> reinstall/rebuild if needed
    -> resume a standing app (optional) -> unlock

A failed install/build/start does not raise: the session reports ``build_failed`` or
``start_failed`` with the output tail (the judge then treats the change as not running). Stop,
restore and unlock always run.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from gtaf_factory.orchestrator.self_improve.live.demo_config import DemoConfig
from gtaf_factory.orchestrator.self_improve.live.demo_copy import (
    AppliedChange,
    DemoCopy,
    DemoCopyError,
    StepResult,
)


@dataclass
class LiveSession:
    config: DemoConfig
    copy: DemoCopy
    status: str = "not_run_live"  # run_live | build_failed | start_failed | walk_failed
    applied: AppliedChange | None = None
    steps: list[StepResult] = field(default_factory=list)
    health_status: int | None = None
    route_statuses: list[tuple[str, int | None]] = field(default_factory=list)
    failure: str | None = None
    failure_log: str = ""
    app_log_tail: str = ""
    restored_cleanly: bool = True
    restore_notes: list[str] = field(default_factory=list)

    @property
    def running(self) -> bool:
        return self.status == "run_live"

    def summary_text(self) -> str:
        cfg = self.config
        lines = [
            f"Demo copy: {cfg.project} at {cfg.location}:{cfg.path} "
            f"(container: {cfg.container}); app URL {cfg.url}",
            f"Live status: {self.status}",
        ]
        if self.applied is not None:
            lines.append(
                f"Change applied: {len(self.applied.added)} added, {len(self.applied.modified)} "
                f"modified, {len(self.applied.deleted)} deleted"
                + (f"; dependency files changed: {', '.join(self.applied.dependencies)}"
                   if self.applied.dependencies else "")
            )  # fmt: skip
        for step in self.steps:
            lines.append(f"{step.name}: ok in {step.seconds:.0f}s")
        if self.failure:
            lines.append(f"FAILED: {self.failure}")
            if self.failure_log:
                lines.append("--- output tail ---\n" + self.failure_log[-2500:])
        if self.health_status is not None:
            lines.append(f"health {cfg.health_path}: HTTP {self.health_status}")
        for route, status in self.route_statuses:
            lines.append(f"route:{route} -> HTTP {status if status is not None else 'no answer'}")
        if self.app_log_tail and self.status == "run_live":
            errors = [
                line
                for line in self.app_log_tail.splitlines()
                if any(word in line.lower() for word in ("error", "warn", "exception", "failed"))
            ]
            if errors:
                lines.append("server log (errors/warnings):\n" + "\n".join(errors[-20:]))
        return "\n".join(lines)

    @property
    def refs(self) -> set[str]:
        return {f"route:{route}" for route, _ in self.route_statuses}


@contextmanager
def live_session(
    config: DemoConfig,
    *,
    base_sha: str,
    head_sha: str,
    branch: str | None,
    local_state_root: Path,
    fetch_sources: list[tuple[str, str]] | None = None,
    owner: str,
    extra_routes: list[str] | None = None,
    copy: DemoCopy | None = None,
    progress: Callable[[str], None] = lambda _m: None,
) -> Iterator[LiveSession]:
    demo = copy or DemoCopy(
        config, local_state_root=local_state_root, owner=owner, progress=progress
    )
    session = LiveSession(config=config, copy=demo)
    progress(f"Locking the demo copy ({config.location}:{config.path})...")
    demo.lock()
    try:
        recovered = demo.recover()
        if recovered.get("restored"):
            progress("Restored a change an earlier run had left in the demo copy.")
        demo.fetch(branch, head_sha, base_sha, fetch_sources)
        demo.pause_standing_app()
        try:
            progress(f"Applying {base_sha[:10]}..{head_sha[:10]} to the demo copy...")
            try:
                session.applied = demo.apply(base_sha, head_sha)
            except DemoCopyError:
                demo.restore()  # a half-applied change is put back straight away
                raise
            try:
                _bring_up(session, demo, config, extra_routes)
                yield session
            finally:
                _tear_down(session, demo, config, progress)
        finally:
            try:
                demo.resume_standing_app()
            except DemoCopyError as exc:
                session.restore_notes.append(f"resume: {exc}")
    finally:
        demo.unlock()


def _bring_up(
    session: LiveSession, demo: DemoCopy, config: DemoConfig, extra_routes: list[str] | None
) -> None:
    assert session.applied is not None
    try:
        session.steps = demo.prepare(install=bool(session.applied.dependencies), build=True)
    except DemoCopyError as exc:
        session.status, session.failure, session.failure_log = "build_failed", str(exc), exc.log
        return
    try:
        demo.start()
        session.health_status = demo.wait_ready()
    except DemoCopyError as exc:
        session.status, session.failure, session.failure_log = "start_failed", str(exc), exc.log
        return
    session.status = "run_live"
    routes = list(dict.fromkeys([*config.routes, *(extra_routes or [])]))[:12]
    for route in routes:
        session.route_statuses.append((route, demo.http_status(route)))


def _tear_down(
    session: LiveSession, demo: DemoCopy, config: DemoConfig, progress: Callable[[str], None]
) -> None:
    session.app_log_tail = demo.app_log()
    try:
        demo.stop()
    except Exception as exc:  # noqa: BLE001
        session.restore_notes.append(f"stop: {exc}")
    progress("Restoring the demo copy...")
    restored = demo.restore()
    session.restored_cleanly = bool(restored.get("restored_cleanly", False))
    if not session.restored_cleanly:
        session.restore_notes.append(
            "restore mismatches: "
            + ("; ".join(restored.get("mismatches") or []) or str(restored.get("error")))
        )
        return
    if restored.get("dependencies") or config.resume:
        try:
            demo.prepare(reason="restore", install=bool(restored.get("dependencies")), build=True)
        except DemoCopyError as exc:
            session.restore_notes.append(f"rebuild after restore: {exc}")
