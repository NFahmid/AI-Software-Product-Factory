"""Run a walk plan in the preview image (Playwright + Chromium) and bring the results out safely.

Ported from the earlier live-check walk. The browser runs in a throw-away container as a non-root
user with no capabilities; its input is the plan (read-only mount), its output a folder. What
comes out is untrusted: ``results.json`` is size-capped and re-validated, and only regular ``.png``
files of a sane size are copied out (no links, no other names).

How the container reaches the app (``network``):
* ``host``: the container shares the host's network, so ``base_url`` is the app's own URL
  (Linux Docker Engine, e.g. on the server);
* ``host-gateway``: the container reaches the host as ``host.docker.internal`` (Docker Desktop);
* any other value: a Docker network name.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.orchestrator.self_improve.live.runtime import LocalRuntime, Runtime
from gtaf_factory.orchestrator.self_improve.live.walk.plan import WalkPlan

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_PNG_BYTES = 10 * 1024 * 1024
MAX_RESULTS_BYTES = 1024 * 1024
MAX_FILES = 60
RUNNER = Path(__file__).with_name("container_runner.py")
#: The uid of the preview image's ``sandbox`` user; it must be able to write the output folder.
IMAGE_USER = "10001:10001"


@dataclass(frozen=True)
class StepOutcome:
    op: str
    ok: bool
    error: str = ""


@dataclass
class CriterionOutcome:
    index: int
    status: str  # "passed" | "failed" | "not_run"
    steps: list[StepOutcome] = field(default_factory=list)
    console_errors: list[str] = field(default_factory=list)
    failed_requests: list[str] = field(default_factory=list)
    screenshots: list[Path] = field(default_factory=list)

    @property
    def first_error(self) -> str:
        return next((s.error for s in self.steps if not s.ok), "")


@dataclass
class WalkOutcome:
    criteria: list[CriterionOutcome] = field(default_factory=list)
    #: Why nothing ran (container failed, timed out, no results); empty when results exist.
    error: str = ""

    def by_index(self) -> dict[int, CriterionOutcome]:
        return {c.index: c for c in self.criteria}


def docker_network_mode(runtime: Runtime | None = None) -> str:
    """``host-gateway`` under Docker Desktop (a VM), else ``host`` (Docker Engine on Linux)."""
    rt = runtime or LocalRuntime()
    info = rt.run(["docker", "info", "--format", "{{.OperatingSystem}}"], timeout=20)
    return "host-gateway" if "docker desktop" in info.stdout.lower() else "host"


def browser_base_url(app_url: str, network: str) -> str:
    """The address the browser in the container uses for an app at ``app_url`` on the host."""
    if network != "host-gateway":
        return app_url
    for local in ("127.0.0.1", "localhost", "0.0.0.0"):
        if f"//{local}" in app_url:
            return app_url.replace(f"//{local}", "//host.docker.internal", 1)
    return app_url


class WalkExecutor:
    def __init__(
        self,
        *,
        image: str,
        network: str,
        work_root: Path,
        runtime: Runtime | None = None,
        memory: str = "1g",
        timeout_seconds: float = 300.0,
    ) -> None:
        self._rt = runtime or LocalRuntime()
        self._image = image
        self._network = network
        self._work_root = work_root
        self._memory = memory
        self._timeout = timeout_seconds

    def docker_args(self, name: str, work: Path, base_url: str) -> list[str]:
        args = ["docker", "run", "--rm", "--name", name]
        if self._network == "host-gateway":
            args += ["--add-host", "host.docker.internal:host-gateway"]
        else:
            args += ["--network", self._network]
        args += [
            "--user", IMAGE_USER, "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", self._memory, "--pids-limit", "512", "--shm-size", "512m",
            "--label", "gtaf.factory=1",
            "-e", f"BASE_URL={base_url}",
            "-v", f"{(work / 'in').resolve()}:/work:ro",
            "-v", f"{(work / 'out').resolve()}:/out",
            # The runner is copied into the work folder (under the user's data folder): Docker
            # Desktop shares the home folder, not necessarily where the factory is installed.
            self._image, "python3", "/work/container_runner.py",
        ]  # fmt: skip
        return args

    def run(
        self, plan: WalkPlan, base_url: str, evidence_dir: Path, *, tag: str = "a1"
    ) -> WalkOutcome:
        """Run ``plan`` against ``base_url``; PNGs end up in ``evidence_dir`` as ``<tag>-<name>``."""
        runnable = WalkPlan(criteria=[c for c in plan.criteria if c.steps])
        if not runnable.criteria:
            return WalkOutcome(error="no criterion needs the browser")
        evidence_dir.mkdir(parents=True, exist_ok=True)
        self._work_root.mkdir(parents=True, exist_ok=True)
        # Under the user's data folder: Docker Desktop shares the home folder, not /tmp.
        work = Path(tempfile.mkdtemp(prefix="walk-", dir=self._work_root))
        name = f"gtaf-walk-{uuid.uuid4().hex[:10]}"
        try:
            (work / "in").mkdir()
            (work / "out").mkdir()
            (work / "in" / "plan.json").write_text(runnable.model_dump_json(), encoding="utf-8")
            shutil.copyfile(RUNNER, work / "in" / "container_runner.py")
            try:
                os.chmod(work, 0o755)
                os.chmod(work / "in", 0o755)
                os.chmod(work / "out", 0o777)
                os.chmod(work / "in" / "plan.json", 0o644)
                os.chmod(work / "in" / "container_runner.py", 0o644)
            except OSError:
                pass
            done = self._rt.run(self.docker_args(name, work, base_url), timeout=self._timeout)
            if done.timed_out:
                self._rt.run(["docker", "rm", "-f", name], timeout=30)
                return WalkOutcome(error="the browser walk ran out of time")
            if not done.ok:
                return WalkOutcome(error=f"the browser walk failed to start\n{done.tail(1500)}")
            return self._collect(work / "out", evidence_dir, tag)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # ----- reading what the container wrote (untrusted) ------------------------------------------

    def _collect(self, out: Path, evidence_dir: Path, tag: str) -> WalkOutcome:
        results = out / "results.json"
        try:
            if results.is_symlink() or not results.is_file():
                return WalkOutcome(error="the browser walk wrote no results")
            if results.stat().st_size > MAX_RESULTS_BYTES:
                return WalkOutcome(error="the browser walk's results were too large")
            data = json.loads(results.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return WalkOutcome(error="the browser walk's results could not be read")
        rows = data.get("criteria") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return WalkOutcome(error="the browser walk's results have the wrong shape")
        copied = 0
        outcome = WalkOutcome()
        for row in rows[:12]:
            if not isinstance(row, dict) or not isinstance(row.get("index"), int):
                continue
            criterion = CriterionOutcome(
                index=row["index"],
                status="passed" if row.get("status") == "passed" else "failed",
                steps=[
                    StepOutcome(
                        op=str(s.get("op", ""))[:30],
                        ok=bool(s.get("ok")),
                        error=scrub(str(s.get("error", "")))[:300],
                    )
                    for s in row.get("steps") or []
                    if isinstance(s, dict)
                ][:30],
                console_errors=[scrub(str(m))[:300] for m in row.get("console_errors") or []][:20],
                failed_requests=[scrub(str(m))[:300] for m in row.get("failed_requests") or []][
                    :20
                ],
            )
            for shot in row.get("screenshots") or []:
                if copied >= MAX_FILES:
                    break
                saved = self._copy_png(out, str(shot), evidence_dir, tag)
                if saved is not None:
                    criterion.screenshots.append(saved)
                    copied += 1
            outcome.criteria.append(criterion)
        return outcome

    @staticmethod
    def _copy_png(out: Path, name: str, evidence_dir: Path, tag: str) -> Path | None:
        if Path(name).name != name or not name.endswith(".png"):
            return None
        source = out / name
        try:
            if source.is_symlink() or not source.is_file() or source.stat().st_size > MAX_PNG_BYTES:
                return None
            with source.open("rb") as handle:
                if handle.read(8) != PNG_MAGIC:
                    return None
            target = evidence_dir / f"{tag}-{name}"
            shutil.copyfile(source, target)
            return target
        except OSError:
            return None
