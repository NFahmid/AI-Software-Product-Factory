"""The visual UI check: render the pages a change touched and compare them with the product.

The UI consistency check (``service``) reads the code; this one looks at the result. For a
repository whose validation config has a ``preview`` section, in the CI checkout:

1. **Routes.** The pages the change touched (and pages using a changed component), each with a
   reference page to compare against: the design's reference files, else the pages closest to the
   story (``gtaf_factory.agents.common.ui_references``). Dynamic segments are filled from ``route_params``.
2. **Install** the project's dependencies in the preview image, through the preview proxy (npm
   registry only; never the coding sandbox's proxy).
3. **Render** with no network: start the configured server, open each route at each viewport,
   record status, console errors, horizontal overflow and the computed colours / fonts / radii of
   visible elements, and take full-page screenshots (``sandbox/preview/capture.py``).
4. **Before the change.** A changed page that does not render is opened again as it was at the base
   commit. A page that already failed there (typically one that loads data from an API the sandbox
   cannot reach) is reported as not verified: it is no finding, and the vision model never sees it,
   because its advice on an error page is to hide the error.
5. **Judge.** Deterministic findings: a changed page that does not render although it did before,
   or, for a new page, although the reference page does (VIS-01, blocking), console errors only the changed page has (VIS-02), horizontal overflow
   on mobile only the changed page has (VIS-03, blocking), colours that are neither in the palette
   nor on the reference page (VIS-04). Then a vision model compares each changed page with its
   reference page (VIS-10, blocking where a person would see at a glance that it does not
   belong).
6. **Mockups.** When the request came with mockups, a second vision call compares the changed
   screens with them (VIS-11). It is always advisory, and its failure costs the check nothing.

Fail open: when the environment cannot render the project at all (install fails, the server never
answers, no changed page renders for a reason the change did not cause), the check is recorded as skipped with the
reason. It never blocks a change for something the change did not cause.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tarfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.agents.common.ui_references import select_references, story_text
from gtaf_factory.agents.repo_profile.ui_structure import route_of
from gtaf_factory.agents.visual_review.agent import (
    AGENT_TYPE,
    MAX_IMAGES,
    MAX_MOCKUPS,
    Shot,
    VisualReviewAgent,
    VisualReviewOutput,
)
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.workflow_attachment import AttachmentKind, AttachmentPurpose
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.factory_common.ui_check.changes import ChangedFile, collect_changes
from gtaf_factory.factory_common.ui_check.core import is_page
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.attachments.service import AttachmentService
from gtaf_factory.orchestrator.repo_profile.references import design_choices, pinned_style
from gtaf_factory.orchestrator.ui_check import flutter_preview as flutter
from gtaf_factory.orchestrator.ui_check.service import HostCheck, engineering_base, resolve_base
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.schemas.ci_result import (
    VISUAL_CHECK_NAME,
    CheckKind,
    CheckStatus,
    CiFailureCategory,
)
from gtaf_factory.schemas.visual_review import MOCKUP_PURPOSE
from gtaf_factory.validation_engine.config import PreviewConfig
from gtaf_factory.validation_engine.models import CheckResult
from gtaf_factory.validation_engine.runner import SandboxRunner

logger = get_logger(__name__)

PREVIEW_DIR = ".ai-factory-preview"
MAX_CHANGED_ROUTES = 3
MOBILE_MAX_WIDTH = 500
BASE_DIR = "base"
#: A server log line of a page that could not reach its data source.
_UNREACHABLE = re.compile(
    r"ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ENETUNREACH|EHOSTUNREACH|getaddrinfo|"
    r"Connection refused|Name or service not known|Temporary failure in name resolution",
)
_DYNAMIC = re.compile(r"\[([^\]]+)\]")
_RGB = re.compile(r"rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)")
_HEX = re.compile(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})\b")


@dataclass
class PreviewDeps:
    """What the visual check needs besides the database."""

    runner: SandboxRunner
    image: str
    report_dir: Path
    agent: VisualReviewAgent | None = None
    model: str = ""
    #: Runs the repository's own image (the validation runner: no network, the image allowed by
    #: name), for stacks drawn by their own tooling instead of the preview image (Flutter).
    stack_runner: SandboxRunner | None = None


@dataclass
class _Target:
    route: str
    path: str  # the page file
    reference_route: str | None = None
    reference_path: str | None = None
    new: bool = False  # the page file does not exist before the change


@dataclass
class _Outcome:
    findings: list[dict[str, Any]] = field(default_factory=list)
    skipped: str | None = None
    lines: list[str] = field(default_factory=list)


# ----- routes ------------------------------------------------------------------------------------


def fill_route(route: str, params: Mapping[str, str]) -> str | None:
    """``/books/[bookId]`` with ``{"bookId": "1"}`` -> ``/books/1``; None if a value is missing."""

    def value(match: re.Match[str]) -> str:
        name = match.group(1).lstrip(".")
        if name not in params:
            raise KeyError(name)
        return params[name]

    try:
        return _DYNAMIC.sub(value, route)
    except KeyError:
        return None


def pick_targets(
    files: Sequence[ChangedFile],
    style: Mapping[str, Any],
    design: Mapping[str, Any] | None,
    story: Mapping[str, Any] | None,
    params: Mapping[str, str],
    page_dirs: Sequence[str] = ("pages", "app", "routes", "views", "screens"),
) -> list[_Target]:
    """The changed pages to render and, for each, the reference page to compare with."""
    index = {str(e["path"]): e for e in style.get("ui_index") or []}
    names = {str(c.get("path")): str(c.get("name")) for c in style.get("components") or []}
    changed_pages: list[str] = []
    changed_components: set[str] = set()
    for f in files:
        if f.status == "deleted":
            continue
        if is_page(f.path, page_dirs):
            changed_pages.append(f.path)
        elif f.path in names:
            changed_components.add(names[f.path])
    for entry in index.values():  # pages that use a changed component
        if entry.get("kind") == "page" and changed_components & set(entry.get("imports") or []):
            if entry["path"] not in changed_pages:
                changed_pages.append(str(entry["path"]))

    chosen, build_with = design_choices(design)
    references = [
        c.path
        for c in select_references(
            style, story_text(story, design), chosen=chosen, build_with=build_with, limit=8
        )
    ]
    reference_pages = [
        p
        for p in [*chosen, *references, *(str(e["path"]) for e in index.values())]
        if index.get(p, {}).get("kind") == "page"
    ]
    added = {f.path for f in files if f.status == "added"}
    targets: list[_Target] = []
    for path in changed_pages:
        route = route_of(path)
        filled = fill_route(route, params) if route else None
        if filled is None:
            continue
        target = _Target(route=filled, path=path, new=path in added)
        for candidate in reference_pages:
            if candidate == path or candidate in changed_pages:
                continue
            ref_route = route_of(candidate)
            ref_filled = fill_route(ref_route, params) if ref_route else None
            if ref_filled:
                target.reference_route, target.reference_path = ref_filled, candidate
                break
        targets.append(target)
        if len(targets) >= MAX_CHANGED_ROUTES:
            break
    return targets


# ----- colours -----------------------------------------------------------------------------------


def _rgb(value: str) -> tuple[int, int, int] | None:
    match = _RGB.search(value)
    if match:
        if match.group(4) is not None and float(match.group(4)) == 0:
            return None  # transparent
        return int(match.group(1)), int(match.group(2)), int(match.group(3))
    match = _HEX.search(value)
    if match:
        h = match.group(1)
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return None


def palette(style: Mapping[str, Any]) -> set[tuple[int, int, int]]:
    """The RGB values of the project's defined, working colour tokens (plus black and white)."""
    colours = {(0, 0, 0), (255, 255, 255)}
    for token in style.get("defined_tokens") or []:
        if token.get("theme_key") == "colors" and not token.get("broken"):
            rgb = _rgb(str(token.get("value", "")))
            if rgb:
                colours.add(rgb)
    return colours


def _near(rgb: tuple[int, int, int], known: set[tuple[int, int, int]], tolerance: int = 6) -> bool:
    return any(all(abs(a - b) <= tolerance for a, b in zip(rgb, k, strict=True)) for k in known)


# ----- judging the manifest ----------------------------------------------------------------------


def _ok(record: Mapping[str, Any] | None) -> bool:
    """The page rendered something other than an error (a not-found page answers 404)."""
    if record is None or record.get("error") or int(record.get("text_chars") or 0) <= 0:
        return False
    status = int(record.get("status") or 0)
    not_found_page = str(record.get("route", "")).rstrip("/").endswith(("404", "not-found"))
    return status < 400 or (status == 404 and not_found_page)


def failed_targets(manifest: Mapping[str, Any], targets: Sequence[_Target]) -> list[int]:
    """The targets whose changed page did not render at one or more viewports."""
    failed = {str(r["id"]) for r in manifest.get("pages") or [] if not _ok(r)}
    return [i for i in range(len(targets)) if f"c{i}" in failed]


def judge(
    manifest: Mapping[str, Any],
    targets: Sequence[_Target],
    known_colours: set[tuple[int, int, int]],
    rendered_before: Mapping[int, bool] | None = None,
    *,
    unreachable: bool = False,
) -> _Outcome:
    """Deterministic findings from what was rendered (VIS-01 .. VIS-04).

    ``rendered_before``: for a target whose changed page failed, whether the page rendered at the
    base commit; a target that is missing could not be tried there. ``unreachable``: the server log
    shows a data source the sandbox cannot reach.
    """
    outcome = _Outcome()
    if manifest.get("error"):
        outcome.skipped = f"the project could not be rendered: {str(manifest['error'])[:300]}"
        return outcome
    before = rendered_before or {}
    pages: dict[tuple[str, int], Mapping[str, Any]] = {}
    for record in manifest.get("pages") or []:
        pages[(str(record["id"]), int(record["viewport"][0]))] = record

    def not_caused(i: int, reference: Mapping[str, Any] | None) -> str | None:
        """Why a failure of target ``i`` says nothing about the change; None when it does."""
        if i in before:
            return None if before[i] else "it did not render before the change either"
        if targets[i].reference_route and not _ok(reference):
            return "its reference page did not render either"
        if unreachable:
            return "it loads data the sandbox cannot reach"
        if reference is None:
            return "no page rendered that shows the environment works"
        return None

    unverified: dict[str, str] = {}
    rendered = False
    widths = sorted({w for _, w in pages})
    for i, target in enumerate(targets):
        for width in widths:
            changed = pages.get((f"c{i}", width))
            reference = pages.get((f"r{i}", width)) if target.reference_route else None
            label = f"{target.route} at {width}px"
            if not _ok(changed):
                reason = (changed or {}).get("error") or f"HTTP {(changed or {}).get('status')}"
                excuse = not_caused(i, reference)
                if excuse is not None:
                    unverified[target.route] = f"{reason}; {excuse}"
                    continue
                outcome.findings.append(
                    _finding(
                        "VIS-01",
                        True,
                        target.path,
                        f"{label} did not render ({reason}).",
                        "find what in the change breaks the page. Do not hide the error, for "
                        "example by returning empty data",
                    )
                )
                continue
            assert changed is not None
            rendered = True
            if (
                width <= MOBILE_MAX_WIDTH
                and changed.get("overflow_x")
                and not (reference or {}).get("overflow_x")
            ):
                outcome.findings.append(
                    _finding(
                        "VIS-03",
                        True,
                        target.path,
                        f"{label} overflows horizontally (content wider than the screen).",
                        "use the responsive classes the reference page uses so nothing is "
                        "wider than a phone screen",
                    )
                )
            new_errors = _page_errors(changed) - _page_errors(reference)
            if new_errors:
                outcome.findings.append(
                    _finding(
                        "VIS-02",
                        False,
                        target.path,
                        f"{label} logs errors the reference page does not: "
                        f"{sorted(new_errors)[0][:200]}",
                        "fix the error in the changed code",
                    )
                )
            reference_colours = {
                c
                for el in (reference or {}).get("elements") or []
                for c in (_rgb(str(el.get("color", ""))), _rgb(str(el.get("background", ""))))
                if c
            }
            for element in changed.get("elements") or []:
                for prop in ("color", "background"):
                    rgb = _rgb(str(element.get(prop, "")))
                    if rgb and not _near(rgb, known_colours | reference_colours):
                        text = str(element.get("text") or element.get("selector"))[:40]
                        outcome.findings.append(
                            _finding(
                                "VIS-04",
                                False,
                                target.path,
                                f"{label}: {prop} rgb{rgb} of <{element.get('selector')}> "
                                f"'{text}' is neither a palette colour nor used on the "
                                "reference page.",
                                "use a colour token from the palette",
                            )
                        )
                        break
    if unverified and not rendered and not outcome.findings:
        outcome.skipped = "no changed page could be rendered: " + "; ".join(
            f"{route} ({why})" for route, why in unverified.items()
        )
        return outcome
    for route, why in unverified.items():
        outcome.lines.append(
            f"not verified: {route} did not render ({why}). This is not a fault of the change and "
            "needs no fix; do not add a fallback for it."
        )
    return outcome


def _rendered(record: Mapping[str, Any]) -> bool:
    status = int(record.get("status") or 0)
    return not record.get("error") and status < 400 and int(record.get("text_chars") or 0) > 0


#: Console noise that says nothing about the change: rendering is offline, assets may 404.
_NOISE = ("net::ERR_", "Failed to load resource")


def _page_errors(record: Mapping[str, Any] | None) -> set[str]:
    return {
        e for e in (record or {}).get("console_errors") or [] if not any(n in e for n in _NOISE)
    }


def _finding(rule: str, blocking: bool, path: str, message: str, fix: str) -> dict[str, Any]:
    return {
        "rule": rule,
        "blocking": blocking,
        "path": path,
        "line": 0,
        "message": message[:600],
        "fix": fix[:400],
        "snippet": "",
    }


# ----- the pages before the change ----------------------------------------------------------------


def _unpack_commit(repo: Path, commit: str, target: Path) -> None:
    """The files of ``commit`` in ``target``, with a link to the checkout's ``node_modules``."""
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    archive = target.parent / f"{target.name}.tar"
    subprocess.run(  # noqa: S603
        ["git", "--no-optional-locks", "archive", "--format=tar", "-o", str(archive), commit],
        cwd=repo,
        capture_output=True,
        timeout=120,
        check=True,
    )
    with tarfile.open(archive) as tar:
        tar.extractall(target, filter="data")
    archive.unlink()
    if not (target / "node_modules").exists():
        up = Path(*[".."] * len(target.relative_to(repo).parts))
        (target / "node_modules").symlink_to(up / "node_modules", target_is_directory=True)


def _data_unreachable(log: Path) -> bool:
    try:
        return bool(_UNREACHABLE.search(log.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return False


# ----- running in the preview image (shared with the before/after screenshots) --------------------


def capped_timeout(runner: SandboxRunner, wanted: int) -> int:
    """``wanted``, capped at the runner's timeout ceiling (a spec above it is refused)."""
    policy = getattr(runner, "policy", None)
    ceiling = getattr(policy, "effective_timeout_ceiling", None)
    return min(wanted, ceiling) if isinstance(ceiling, int) else wanted


def install_dependencies(
    runner: SandboxRunner,
    image: str,
    repo: Path,
    config: PreviewConfig,
    workflow_id: str,
    *,
    run_prefix: str = "preview-install",
) -> str | None:
    """Install the project's dependencies in the preview image, through the preview proxy.

    ``None``: installed, or ``node_modules`` already holds something. Otherwise the reason it
    failed, as a sentence ready to be shown (``installing the dependencies failed: ...``).

    An empty ``node_modules`` is not an install: a check that installed onto a Docker volume
    (``sandbox/deps.py``) leaves the folder it was mounted on, owned by root, and the preview
    image does not see that volume. It is removed so that the install can create its own.
    """
    modules = repo / "node_modules"
    if modules.is_dir():
        try:
            if any(modules.iterdir()):
                return None
            modules.rmdir()
        except OSError as exc:
            return f"installing the dependencies failed: node_modules cannot be used ({exc})"
    installed = runner.run(
        SandboxSpec(
            workflow_id=workflow_id,
            run_id=f"{run_prefix}-{uuid.uuid4().hex[:8]}",
            workspace_path=repo,
            command=config.install_argv,
            image=image,
            env={"NPM_CONFIG_CACHE": f"/workspace/{PREVIEW_DIR}/npm-cache"},
            timeout_seconds=capped_timeout(runner, config.install_timeout_seconds),
            memory="4g",
            network_mode=NetworkMode.PROXY,
        ),
        context="validation",
    )
    if installed.exit_code != 0:
        tail = (installed.stderr or installed.stdout)[-300:]
        return f"installing the dependencies failed: {tail}"
    return None


# ----- the check ---------------------------------------------------------------------------------


class VisualCheck:
    """Builds the ``ui-visual`` host check for one engineering run."""

    def __init__(self, db: Session, deps: PreviewDeps) -> None:
        self._db = db
        self._deps = deps

    def host_check(
        self, workflow_id: uuid.UUID, run: Artefact, config: PreviewConfig | None
    ) -> HostCheck | None:
        if config is None:
            return None
        base_branch, candidates = engineering_base(run)
        iteration = run.content.get("iteration")
        if config.kind == "flutter":

            def run_it(repo: Path) -> tuple[_Outcome, bool]:
                return self._run_flutter(
                    repo, workflow_id, iteration, config, base_branch, candidates
                )

        else:
            style = pinned_style(self._db, workflow_id)
            if style is None:
                return None

            def run_it(repo: Path) -> tuple[_Outcome, bool]:
                return self._run(
                    repo, workflow_id, iteration, style, config, base_branch, candidates
                )

        def check(repo: Path) -> tuple[CheckResult, list[dict[str, Any]]] | None:
            started = datetime.now(UTC)
            clock = time.monotonic()
            try:
                outcome, ran = run_it(repo)
            except Exception as exc:  # noqa: BLE001 - the visual check never fails CI by crashing
                logger.exception("visual check crashed")
                outcome, ran = (
                    _Outcome(skipped=f"the visual check crashed: {type(exc).__name__}"),
                    True,
                )
            if not ran:
                return None
            return _result(outcome, config, started, clock), outcome.findings

        return check

    def _run(
        self,
        repo: Path,
        workflow_id: uuid.UUID,
        iteration: Any,
        style: Mapping[str, Any],
        config: PreviewConfig,
        base_branch: str | None,
        candidates: Sequence[str | None],
    ) -> tuple[_Outcome, bool]:
        base = resolve_base(repo, candidates, base_branch)
        if base is None:
            return _Outcome(skipped="the checkout does not hold the base commit"), True
        files = collect_changes(repo, base, include_worktree=False)
        design = self._latest(workflow_id, ArtefactType.DESIGN)
        story = self._latest(workflow_id, ArtefactType.USER_STORY)
        targets = pick_targets(files, style, design, story, config.route_params)
        if not targets:
            return _Outcome(), False  # no page to look at: nothing to record
        work = repo / PREVIEW_DIR
        out = work / "out"
        out.mkdir(parents=True, exist_ok=True)
        routes = []
        for i, target in enumerate(targets):
            routes.append({"id": f"c{i}", "route": target.route})
            if target.reference_route:
                routes.append({"id": f"r{i}", "route": target.reference_route})
        for j, extra in enumerate(config.routes):
            routes.append({"id": f"x{j}", "route": extra})
        request = {
            "start": config.start_argv,
            "port": config.port,
            "ready_path": config.ready_path,
            "routes": routes,
            "viewports": config.viewports,
            "env": config.env,
            "out_dir": f"/workspace/{PREVIEW_DIR}/out",
            "start_timeout": min(300, self._timeout(config.capture_timeout_seconds) // 2),
            "page_timeout": 120,
        }
        (work / "request.json").write_text(json.dumps(request), encoding="utf-8")
        wf = str(workflow_id)
        failure = install_dependencies(self._deps.runner, self._deps.image, repo, config, wf)
        if failure is not None:
            return _Outcome(skipped=failure), True
        captured = self._capture(wf, repo, config, f"{PREVIEW_DIR}/request.json", "preview-capture")
        manifest_path = out / "manifest.json"
        if not manifest_path.is_file():
            tail = (captured.stderr or captured.stdout)[-300:]
            return _Outcome(skipped=f"rendering produced no result: {tail}"), True
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        kept = self._keep(out, workflow_id, iteration)
        rendered_before: dict[int, bool] = {}
        failed = failed_targets(manifest, targets) if not manifest.get("error") else []
        if failed:
            rendered_before = self._render_before(repo, base, targets, failed, config, wf)
        outcome = judge(
            manifest,
            targets,
            palette(style),
            rendered_before,
            unreachable=bool(failed) and _data_unreachable(out / "server.log"),
        )
        outcome.lines.append(f"screenshots: {kept}")
        if outcome.skipped is None and config.vision and self._deps.agent is not None:
            screens = self._vision(outcome, manifest, targets, out, design, workflow_id, style)
            self._compare_mockups(
                outcome,
                screens,
                story,
                {t.route: t.path for t in targets},
                targets[0].path,
                workflow_id,
                iteration,
            )
        return outcome, True

    def _capture(
        self, workflow_id: str, repo: Path, config: PreviewConfig, request: str, run_prefix: str
    ) -> Any:
        """One rendering run in the preview image; ``request``: its request file in ``repo``."""
        return self._deps.runner.run(
            SandboxSpec(
                workflow_id=workflow_id,
                run_id=f"{run_prefix}-{uuid.uuid4().hex[:8]}",
                workspace_path=repo,
                command=["python3", "/opt/ai-factory/capture.py", f"/workspace/{request}"],
                image=self._deps.image,
                env={"NEXT_TELEMETRY_DISABLED": "1"},
                timeout_seconds=self._timeout(config.capture_timeout_seconds),
                memory="4g",
                network_mode=(
                    NetworkMode.PROXY if config.render_network == "proxy" else NetworkMode.NONE
                ),
            ),
            context="validation",
        )

    def _render_before(
        self,
        repo: Path,
        base: str,
        targets: Sequence[_Target],
        failed: Sequence[int],
        config: PreviewConfig,
        workflow_id: str,
    ) -> dict[int, bool]:
        """Whether each page in ``failed`` rendered at the ``base`` commit.

        The base is unpacked beside the checkout's own files (which stay as they are) and uses the
        dependencies already installed. A page that could not be tried is left out of the answer:
        a new page, or any page when the base cannot be started.
        """
        wanted = [i for i in failed if not targets[i].new]
        if not wanted:
            return {}
        work = repo / PREVIEW_DIR
        try:
            _unpack_commit(repo, base, work / BASE_DIR)
            out = work / "out" / BASE_DIR
            out.mkdir(parents=True, exist_ok=True)
            request = {
                "start": [
                    "sh",
                    "-c",
                    'cd "$0" && exec "$@"',
                    f"/workspace/{PREVIEW_DIR}/{BASE_DIR}",
                    *config.start_argv,
                ],
                "port": config.port,
                "ready_path": config.ready_path,
                "routes": [{"id": f"c{i}", "route": targets[i].route} for i in wanted],
                "viewports": config.viewports[:1],
                "env": config.env,
                "out_dir": f"/workspace/{PREVIEW_DIR}/out/{BASE_DIR}",
                "start_timeout": min(300, self._timeout(config.capture_timeout_seconds) // 2),
                "page_timeout": 120,
            }
            (work / "request-base.json").write_text(json.dumps(request), encoding="utf-8")
            self._capture(
                workflow_id, repo, config, f"{PREVIEW_DIR}/request-base.json", "preview-base"
            )
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - not knowing is an answer; judge() handles it
            logger.warning("the pages could not be rendered before the change", exc_info=True)
            return {}
        if manifest.get("error"):
            return {}
        return {int(str(r["id"])[1:]): _ok(r) for r in manifest.get("pages") or []}

    def _timeout(self, wanted: int) -> int:
        return capped_timeout(self._deps.runner, wanted)

    def _run_flutter(
        self,
        repo: Path,
        workflow_id: uuid.UUID,
        iteration: Any,
        config: PreviewConfig,
        base_branch: str | None,
        candidates: Sequence[str | None],
    ) -> tuple[_Outcome, bool]:
        """The visual check of a Flutter repository (see ``flutter_preview``)."""
        base = resolve_base(repo, candidates, base_branch)
        if base is None:
            return _Outcome(skipped="the checkout does not hold the base commit"), True
        files = collect_changes(repo, base, include_worktree=False)
        widgets = flutter.changed_widgets(files)
        if not widgets:
            return _Outcome(), False  # no screen changed: nothing to look at
        changed = ", ".join(f"{name} ({path})" for name, path in sorted(widgets.items()))
        lines = [f"changed widgets: {changed}"]
        runner = self._deps.stack_runner
        if runner is None or not config.image:
            return _Outcome(skipped="no sandbox for the repository's image", lines=lines), True
        scenes = flutter.select_tests(repo, files, widgets, config.test_dir)
        if not scenes.tests:
            names = ", ".join(sorted(widgets))
            return (
                _Outcome(
                    skipped=(
                        f"no widget test draws the changed widgets ({names}): add a testWidgets "
                        "that pumps one of them so the screen can be looked at"
                    ),
                    lines=lines,
                ),
                True,
            )
        lines.append("scenes: " + ", ".join(scenes.tests))
        if scenes.left_out:
            lines.append(
                f"not drawn (over the {flutter.MAX_TEST_FILES} file limit): "
                + ", ".join(scenes.left_out)
            )
        viewports = config.viewports if "viewports" in config.model_fields_set else [[375, 812]]
        rendered = flutter.render(
            runner,
            image=config.image,
            repo=repo,
            tests=scenes.tests,
            test_dir=config.test_dir,
            viewports=viewports,
            timeout_seconds=capped_timeout(runner, config.capture_timeout_seconds),
            workflow_id=str(workflow_id),
        )
        if not rendered.pages:
            return _Outcome(skipped=rendered.error or "no screen was drawn", lines=lines), True
        out = repo / flutter.PREVIEW_DIR / "out"
        (out / "manifest.json").write_text(json.dumps({"pages": rendered.pages}), encoding="utf-8")
        outcome = _Outcome(lines=lines)
        outcome.findings = flutter.judge_screens(rendered.pages, scenes, _finding)
        outcome.lines.append(f"screenshots: {self._keep(out, workflow_id, iteration)}")
        if config.vision and self._deps.agent is not None:
            self._vision_app(outcome, rendered.pages, scenes, out, workflow_id, iteration)
        return outcome, True

    def _vision_app(
        self,
        outcome: _Outcome,
        pages: Sequence[Mapping[str, Any]],
        scenes: flutter.Scenes,
        out: Path,
        workflow_id: uuid.UUID,
        iteration: Any,
    ) -> None:
        """Ask the vision model whether the drawn screens show what the story asks, soundly."""
        shots: list[Shot] = []
        for record in pages:
            name = record.get("screenshot")
            if not name or not (out / name).is_file():
                continue
            viewport = "mobile" if int(record["viewport"][0]) <= MOBILE_MAX_WIDTH else "desktop"
            shots.append(Shot(f"CHANGED {record['route']} {viewport}", (out / name).read_bytes()))
        if not shots:
            return
        story = self._latest(workflow_id, ArtefactType.USER_STORY) or {}
        design = self._latest(workflow_id, ArtefactType.DESIGN) or {}
        facts = json.dumps(
            {
                "note": (
                    "Each CHANGED image is a screen of the mobile app drawn by one of its widget "
                    "tests after the change, with sample data. Judge each against the story and "
                    "for visual soundness; there is no reference screen."
                ),
                "story_title": story.get("title"),
                "acceptance_criteria": story.get("acceptance_criteria") or [],
                "design_components": [
                    f"{c.get('name')}: {c.get('purpose')}" for c in design.get("components") or []
                ][:12],
                "changed_widgets": sorted(scenes.widgets),
            },
            indent=1,
        )[:12_000]
        by_route = dict(scenes.by_description)
        default_path = next(iter(scenes.widgets.values()), "")
        self._ask(
            outcome,
            shots,
            facts,
            by_route,
            default_path,
            workflow_id,
            [s.label for s in shots],
            app=True,
        )
        self._compare_mockups(outcome, shots, story, by_route, default_path, workflow_id, iteration)

    def _vision(
        self,
        outcome: _Outcome,
        manifest: Mapping[str, Any],
        targets: Sequence[_Target],
        out: Path,
        design: Mapping[str, Any] | None,
        workflow_id: uuid.UUID,
        style: Mapping[str, Any],
    ) -> list[Shot]:
        """Compare each changed page with its reference page; the screenshots that were taken."""
        assert self._deps.agent is not None
        shots: list[Shot] = []
        elements: list[str] = []
        for record in manifest.get("pages") or []:
            name = record.get("screenshot")
            if not name or not (out / name).is_file():
                continue
            kind = "CHANGED" if str(record["id"]).startswith("c") else "REFERENCE"
            if kind == "CHANGED" and not _ok(record):
                continue  # an error page is judged above, by whether the change caused it
            if kind == "REFERENCE" and (
                not str(record["id"]).startswith("r") or not _rendered(record)
            ):
                continue  # an error page is no reference
            width = int(record["viewport"][0])
            viewport = "mobile" if width <= MOBILE_MAX_WIDTH else "desktop"
            shots.append(Shot(f"{kind} {record['route']} {viewport}", (out / name).read_bytes()))
            for el in (record.get("elements") or [])[:12]:
                elements.append(
                    f"{kind} {record['route']} {viewport}: <{el.get('selector')}> "
                    f"'{str(el.get('text'))[:30]}' color={el.get('color')} "
                    f"background={el.get('background')} radius={el.get('radius')} "
                    f"font={el.get('font_size')}/{el.get('font_weight')}"
                )
        if not any(s.label.startswith("CHANGED") for s in shots):
            return []
        specs = (design or {}).get("ui_consistency") or {}
        references = any(s.label.startswith("REFERENCE") for s in shots)
        facts = json.dumps(
            {
                "note": (
                    "Compare with the REFERENCE screenshots."
                    if references
                    else "No reference page could be rendered: judge the CHANGED pages against "
                    "the product's measured look below (page shell, element recipes, palette)."
                ),
                "element_specs": specs.get("element_specs") or [],
                "product_page_shell": style.get("page_shell"),
                "product_element_recipes": [
                    f"{r['element']}: {r['classes']}" for r in (style.get("recipes") or [])[:30]
                ],
                "product_palette": [
                    f"{t['name']} = {t['value']}"
                    for t in style.get("defined_tokens") or []
                    if t.get("theme_key") == "colors" and not t.get("broken")
                ][:20],
                "rendered_elements": elements[:60],
            },
            indent=1,
        )[:14_000]
        self._ask(
            outcome,
            shots,
            facts,
            {t.route: t.path for t in targets},
            targets[0].path,
            workflow_id,
            [t.route for t in targets],
        )
        return shots

    def _ask(
        self,
        outcome: _Outcome,
        shots: list[Shot],
        facts: str,
        by_route: Mapping[str, str],
        default_path: str,
        workflow_id: uuid.UUID,
        routes: Sequence[str],
        *,
        app: bool = False,
    ) -> None:
        """One vision-model call over ``shots``; its issues become VIS-10 findings."""
        agent = self._deps.agent
        assert agent is not None
        result = self._recorded_call(
            workflow_id,
            {"purpose": "visual_check", "routes": list(routes)},
            lambda: agent.review(shots, facts, app=app),
        )
        if result.review is None:
            outcome.lines.append(f"vision comparison failed: {result.error}")
            return
        for issue in result.review.issues:
            outcome.findings.append(
                _finding(
                    "VIS-10",
                    issue.blocking,
                    by_route.get(issue.route, default_path),
                    f"{issue.route} ({issue.viewport}): {issue.element}: {issue.observation} "
                    f"Reference: {issue.reference}",
                    issue.suggested_fix,
                )
            )
        outcome.lines.append(f"vision: {result.review.verdict}: {result.review.summary}")

    def _compare_mockups(
        self,
        outcome: _Outcome,
        shots: Sequence[Shot],
        story: Mapping[str, Any] | None,
        by_route: Mapping[str, str],
        default_path: str,
        workflow_id: uuid.UUID,
        iteration: Any,
    ) -> None:
        """Compare the changed screens with the request's mockups: advisory VIS-11 findings.

        A call of its own, so the comparison above is the same with or without mockups. Nothing
        that goes wrong here may cost the check what it has already found.
        """
        screens = [s for s in shots if s.label.startswith("CHANGED")]
        agent = self._deps.agent
        if agent is None or not screens:
            return
        try:
            mockups = [
                a
                for a in AttachmentService(self._db).list_for_workflow(workflow_id)
                if a.kind == AttachmentKind.IMAGE.value
                and a.purpose == AttachmentPurpose.MOCKUP.value
            ]
            if not mockups:
                return
            sent, left_out = mockups[:MAX_MOCKUPS], mockups[MAX_MOCKUPS:]
            names = [a.filename for a in sent]
            if left_out:
                outcome.lines.append(
                    f"mockups not compared (over the {MAX_MOCKUPS} mockup limit): "
                    + ", ".join(a.filename for a in left_out)
                )
            unsent = screens[MAX_IMAGES - len(sent) :]
            if unsent:
                outcome.lines.append(
                    "screens not compared with the mockups (image limit): "
                    + ", ".join(s.label for s in unsent)
                )
            facts = json.dumps(
                {
                    "note": "Compare the CHANGED screens with the MOCKUP images, for this story.",
                    "story_title": (story or {}).get("title"),
                    "acceptance_criteria": (story or {}).get("acceptance_criteria") or [],
                },
                indent=1,
            )[:12_000]
            pictures = [Shot(f"MOCKUP {a.filename}", a.content, a.media_type) for a in sent]
            result = self._recorded_call(
                workflow_id,
                {"purpose": MOCKUP_PURPOSE, "iteration": iteration, "mockups": names},
                lambda: agent.compare_mockups(pictures, screens, facts),
            )
        except Exception as exc:  # noqa: BLE001 - an advisory comparison never fails the check
            logger.exception("mockup comparison crashed")
            outcome.lines.append(f"mockup comparison failed: {type(exc).__name__}")
            return
        if result.review is None:
            outcome.lines.append(f"mockup comparison failed: {result.error}")
            return
        for issue in result.review.issues:
            outcome.findings.append(
                _finding(
                    "VIS-11",
                    False,  # advisory whatever the model answered
                    by_route.get(issue.route, default_path),
                    f"{issue.route} ({issue.viewport}): {issue.element}: {issue.observation} "
                    f"Mockup: {issue.reference}",
                    issue.suggested_fix,
                )
            )
        outcome.lines.append(
            f"compared with the mockups ({', '.join(names)}), advisory: "
            f"{result.review.verdict}: {result.review.summary}"
        )

    def _recorded_call(
        self,
        workflow_id: uuid.UUID,
        metadata: Mapping[str, Any],
        call: Callable[[], VisualReviewOutput],
    ) -> VisualReviewOutput:
        """``call``, recorded as an agent execution with what it cost."""
        executions = AgentExecutionService(self._db)
        execution = executions.start(
            workflow_id,
            AGENT_TYPE,
            model=self._deps.model,
            provider="openrouter",
            run_metadata=dict(metadata),
        )
        try:
            result = call()
        except Exception as exc:
            executions.fail(execution, f"{type(exc).__name__}: {str(exc)[:300]}")
            raise
        tokens_in = sum(r.usage.input_tokens or 0 for r in result.responses) or None
        tokens_out = sum(r.usage.output_tokens or 0 for r in result.responses) or None
        cost = sum(r.estimated_cost_usd or 0 for r in result.responses)
        if result.review is None:
            executions.fail(
                execution,
                result.error or "no valid answer",
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                estimated_cost=Decimal(str(cost)) if cost else None,
            )
        else:
            executions.complete(
                execution,
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                estimated_cost=Decimal(str(cost)) if cost else None,
            )
        return result

    def _latest(self, workflow_id: uuid.UUID, kind: ArtefactType) -> dict[str, Any] | None:
        rows = [
            a for a in ArtefactService(self._db).get_for_workflow(workflow_id) if a.type is kind
        ]
        if not rows:
            return None
        return dict(max(rows, key=lambda a: (a.version, a.created_at)).content)

    def _keep(self, out: Path, workflow_id: uuid.UUID, iteration: Any) -> str:
        """Copy the screenshots and manifest out of the checkout (it is removed after CI)."""
        target = self._deps.report_dir / str(workflow_id) / f"iteration-{iteration}"
        target.mkdir(parents=True, exist_ok=True)
        for item in out.rglob("*"):
            if item.suffix in (".png", ".json", ".log") and item.is_file():
                kept = target / item.relative_to(out)
                kept.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(item, kept)
        return str(target)


def _command_label(config: PreviewConfig) -> str:
    if config.kind == "flutter":
        return "factory visual check (Flutter widget tests)"
    return "factory visual check (preview image)"


def _result(
    outcome: _Outcome, config: PreviewConfig, started: datetime, clock: float
) -> CheckResult:
    ended = datetime.now(UTC)
    duration = time.monotonic() - clock
    if outcome.skipped is not None:
        return CheckResult(
            name=VISUAL_CHECK_NAME,
            kind=CheckKind.OTHER,
            command=_command_label(config),
            required=False,
            timeout_seconds=config.capture_timeout_seconds,
            status=CheckStatus.SKIPPED,
            started_at=started,
            ended_at=ended,
            duration_seconds=duration,
            stdout="\n".join(outcome.lines),
            failure_reason=f"skipped: {outcome.skipped}",
        )
    blocking = [f for f in outcome.findings if f["blocking"]] if config.required else []
    lines = [
        f"{f['rule']} [{'BLOCKING' if f['blocking'] else 'advisory'}] {f['path']}: "
        f"{f['message']} Fix: {f['fix']}"
        for f in outcome.findings
    ]
    return CheckResult(
        name=VISUAL_CHECK_NAME,
        kind=CheckKind.OTHER,
        command=_command_label(config),
        required=config.required,
        timeout_seconds=config.capture_timeout_seconds,
        status=CheckStatus.FAILED if blocking else CheckStatus.PASSED,
        exit_code=1 if blocking else 0,
        started_at=started,
        ended_at=ended,
        duration_seconds=duration,
        stdout="\n".join([*lines, *outcome.lines]),
        failure_category=CiFailureCategory.COMMAND_FAILURE if blocking else None,
        failure_reason=(
            f"{len(blocking)} visual finding(s): the changed page does not look like the product"
            if blocking
            else None
        ),
    )


def visual_checks_for(
    db: Session,
    deps: PreviewDeps,
    config_for: Callable[[Artefact], PreviewConfig | None],
) -> Callable[[uuid.UUID, Artefact], list[HostCheck]]:
    """The CI step's ``host_checks_for`` part for the visual check."""
    visual = VisualCheck(db, deps)

    def checks(workflow_id: uuid.UUID, run: Artefact) -> list[HostCheck]:
        check = visual.host_check(workflow_id, run, config_for(run))
        return [check] if check is not None else []

    return checks


__all__ = [
    "PREVIEW_DIR",
    "VISUAL_CHECK_NAME",
    "PreviewDeps",
    "VisualCheck",
    "capped_timeout",
    "fill_route",
    "install_dependencies",
    "judge",
    "palette",
    "pick_targets",
    "visual_checks_for",
]
