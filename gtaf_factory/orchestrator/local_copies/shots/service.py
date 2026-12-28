"""``ShotService``: before/after screenshots of the pages one iteration changed.

``capture_iteration`` runs in the background worker after an iteration was fetched into its local
copy. It never raises and never touches CI: every problem becomes ``status: failed`` (or
``skipped``) with a one-line reason, recorded with the version.

1. A **disposable workspace** under ``FACTORY_WORKSPACE_ROOT`` is cloned through the GitLab
   integration exactly as the CI checkout is, and the iteration's commit is fetched into it with
   the same provenance rule (the head GitLab serves must be the run's recorded commit). The local
   copy's working tree is never touched, so what the person looks at does not flip to the baseline.
2. The **pages** to look at come from the files that differ between the baseline and the commit
   (``targets``). No UI change: recorded as such, nothing runs.
3. Dependencies are installed in the preview image through the preview proxy; pages are rendered
   with no network (``sandbox/preview/capture.py``, stable mode): first **after**, then, for pages
   whose "before" is not cached for this baseline, **before** at the baseline commit (reinstalling
   only when the dependency manifests differ). "Before" is cached per *(baseline, route,
   viewport)* in the local copy and reused by later iterations.
4. The difference images and the share of changed pixels are computed in the preview image
   (``compare.py``): untrusted PNGs are never decoded on the host.
5. Files are copied out under strict rules (regular ``.png`` files only, size caps, no links), the
   manifest is validated again on the host, and the workspace is removed whatever happened.

This is separate from the ``ui-visual`` CI check, which keeps comparing with reference pages and
keeps its blocking rules.
"""

from __future__ import annotations

import json
import shutil
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import LocalCopy, LocalCopyVersion
from gtaf_factory.factory_common.redaction import get_logger, scrub
from gtaf_factory.factory_common.ui_check.changes import ChangedFile
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
from gtaf_factory.integrations.gitlab.workspace import Workspace
from gtaf_factory.integrations.gitlab.workspace import _rmtree as remove_tree
from gtaf_factory.orchestrator.local_copies.layout import CopyLayout, confined_rmtree
from gtaf_factory.orchestrator.local_copies.models import LocalCopyConfig
from gtaf_factory.orchestrator.local_copies.service import LocalCopyService, ref_for
from gtaf_factory.orchestrator.local_copies.shots.models import (
    FILE_RE,
    Description,
    Manifest,
    NotCaptured,
    ShotEntry,
    State,
    Status,
)
from gtaf_factory.orchestrator.local_copies.shots.store import CACHE_DIR, SHOTS_DIR
from gtaf_factory.orchestrator.local_copies.shots.targets import ShotTarget, TargetPlan, plan_targets
from gtaf_factory.orchestrator.repo_profile.references import pinned_style
from gtaf_factory.orchestrator.ui_check.preview import capped_timeout, install_dependencies
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.validation_engine.config import PreviewConfig
from gtaf_factory.validation_engine.runner import SandboxRunner

if TYPE_CHECKING:
    from gtaf_factory.integrations.gitlab.service import GitLabService

logger = get_logger(__name__)

WORK_DIR = ".ai-factory-shots"
MAX_PNG_BYTES = 10 * 1024 * 1024
MAX_ITERATION_BYTES = 200 * 1024 * 1024
MAX_HEIGHT = 6000
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MANIFEST_FILES = (
    "package.json",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
)
MOBILE_MAX_WIDTH = 500
UNUSABLE = "the screenshot is missing, not a PNG, or over the size limit"
NOT_COMPARED = "the difference image could not be made (rebuild the preview image: 0.2.0 or newer)"


class WorkspaceFactory(Protocol):
    def create(
        self, workflow_id: str, run_id: str | None = None, *, keep: bool = False
    ) -> AbstractContextManager[Workspace]: ...


class ShotDescriber(Protocol):
    """Optional: a short "what changed" text per page, from the before/after pair (LC-43)."""

    def describe(
        self, workflow_id: uuid.UUID, pairs: list[DescribePair], facts: dict[str, Any]
    ) -> tuple[list[Description], str | None]: ...


@dataclass(frozen=True)
class DescribePair:
    route: str
    viewport: str
    before: bytes
    after: bytes
    changed_ratio: float | None


@dataclass(frozen=True)
class ShotOutcome:
    status: Status
    reason: str | None = None
    routes: int = 0
    captured: int = 0
    folder: Path | None = None
    manifest: Manifest | None = None


@dataclass
class _Context:
    """What one capture needs, read from the database before any slow work starts."""

    workflow_id: uuid.UUID
    iteration: int
    commit_sha: str
    baseline_sha: str | None
    branch: str
    story_id: str
    layout: CopyLayout
    connection_id: uuid.UUID | None
    style: dict[str, Any] | None
    #: ``preview.describe``: ask a vision model for a text per page (set once the config is read).
    describe: bool = False


@dataclass
class _Pending:
    """One route at one viewport while the iteration is being processed."""

    target: ShotTarget
    viewport: tuple[int, int]
    after: dict[str, Any] | None = None
    before: dict[str, Any] | None = None
    before_path: Path | None = None
    after_path: Path | None = None
    diff_path: Path | None = None
    result: dict[str, Any] = field(default_factory=dict)


def _reason(exc: BaseException) -> str:
    if isinstance(exc, GitLabIntegrationError):
        return scrub(exc.message)[:300]
    return f"{type(exc).__name__}: {scrub(str(exc))[:200]}"


def _rendered(record: dict[str, Any] | None, path: Path | None) -> bool:
    if record is None or record.get("error") or path is None or not _png_ok(path):
        return False
    status = record.get("status")
    if not isinstance(status, int):
        return False
    not_found_page = str(record.get("route", "")).rstrip("/").endswith(("404", "not-found"))
    return status < 400 or (status == 404 and not_found_page)


def _status_ok(record: dict[str, Any] | None) -> bool:
    """A cached "before" has no status of its own and counts as fine."""
    if record is None:
        return False
    status = record.get("status", 200)
    return isinstance(status, int) and status < 400


def _png_ok(path: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_PNG_BYTES:
            return False
        with path.open("rb") as handle:
            return handle.read(8) == PNG_MAGIC
    except OSError:
        return False


class ShotService:
    def __init__(
        self,
        session: Callable[[], AbstractContextManager[Session]],
        config: LocalCopyConfig,
        *,
        copies: LocalCopyService,
        host: str,
        gitlab_for: Callable[[uuid.UUID | None], GitLabService],
        workspaces: WorkspaceFactory,
        runner: SandboxRunner,
        image: str,
        preview_config_for: Callable[[uuid.UUID], PreviewConfig | None],
        describer: ShotDescriber | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._session = session
        self._config = config
        self._copies = copies
        self._host = host
        self._gitlab_for = gitlab_for
        self._workspaces = workspaces
        self._runner = runner
        self._image = image
        self._preview_config_for = preview_config_for
        self._describer = describer
        self._clock = clock

    # ----- the entry point (never raises) -----------------------------------------------------

    def capture_iteration(self, workflow_id: uuid.UUID, iteration: int) -> ShotOutcome:
        try:
            outcome = self._capture(workflow_id, iteration)
        except Exception as exc:  # noqa: BLE001 - fail open: recorded, never raised
            logger.warning("shots: capture failed: %s", _reason(exc))
            outcome = ShotOutcome("failed", _reason(exc))
        self._record(workflow_id, iteration, outcome)
        return outcome

    def _record(self, workflow_id: uuid.UUID, iteration: int, outcome: ShotOutcome) -> None:
        try:
            self._copies.record_shots(
                workflow_id,
                iteration,
                {
                    "status": outcome.status,
                    "reason": outcome.reason,
                    "routes": outcome.routes,
                    "captured": outcome.captured,
                },
            )
        except Exception as exc:  # noqa: BLE001 - the version may be gone (deleted meanwhile)
            logger.warning("shots: could not record the outcome: %s", _reason(exc))

    # ----- reading the database ---------------------------------------------------------------

    def _context(self, workflow_id: uuid.UUID, iteration: int) -> _Context | ShotOutcome:
        with self._session() as db:
            version = db.scalars(
                select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == workflow_id)
            ).first()
            if version is None:
                return ShotOutcome("skipped", "the workflow has no local version")
            copy = db.get(LocalCopy, version.copy_id)
            if copy is None or copy.host != self._host:
                return ShotOutcome("skipped", "the local copy is not on this machine")
            entry = next(
                (i for i in version.iterations or [] if int(i.get("iteration", 0)) == iteration),
                None,
            )
            if entry is None:
                return ShotOutcome("skipped", f"iteration {iteration} is not in the local copy")
            return _Context(
                workflow_id=workflow_id,
                iteration=iteration,
                commit_sha=str(entry["commit_sha"]),
                baseline_sha=version.baseline_sha,
                branch=version.branch,
                story_id=version.story_id,
                layout=CopyLayout(self._config.root, copy.folder),
                connection_id=copy.repo_connection_id,
                style=pinned_style(db, workflow_id),
            )

    # ----- the capture ------------------------------------------------------------------------

    def _capture(self, workflow_id: uuid.UUID, iteration: int) -> ShotOutcome:
        ctx = self._context(workflow_id, iteration)
        if isinstance(ctx, ShotOutcome):
            return ctx
        config = self._preview_config_for(workflow_id)
        if config is None:
            return ShotOutcome("skipped", "the repository has no `preview:` section to render with")
        ctx.describe = config.describe
        if ctx.style is None:
            return ShotOutcome("skipped", "no repository profile: pages cannot be identified")
        if ctx.baseline_sha is None:
            return ShotOutcome("skipped", "the baseline commit is not in the local copy")

        git = self._gitlab_for(ctx.connection_id)
        wf = str(workflow_id)
        out_dir = self._out_dir(ctx)
        # The local copy already holds both commits: decide from it whether there is anything to
        # render, so an iteration that changed no page costs no clone and no container.
        planned = self._plan_from_copy(ctx, config, git)
        if planned is not None:
            early = self._without_targets(ctx, planned[0], out_dir)
            if early is not None:
                return early
        with self._workspaces.create(wf, f"shots-{uuid.uuid4().hex[:10]}") as ws:
            git.clone_repository(ws)
            git.fetch_run_commit(ws, ctx.branch, ref_for(wf, f"iter-{iteration}"), ctx.commit_sha)
            git.checkout_detached(ws, ctx.commit_sha)
            if planned is None:
                if not git.commit_exists(ws, ctx.baseline_sha):
                    return ShotOutcome("skipped", "the baseline commit is not in the repository")
                planned = self._plan(git, ws, ctx, config)
                early = self._without_targets(ctx, planned[0], out_dir)
                if early is not None:
                    return early
            plan, diff_files = planned
            return self._render(ctx, config, git, ws, plan, diff_files, out_dir)

    def _plan(
        self, git: GitLabService, ws: Workspace, ctx: _Context, config: PreviewConfig
    ) -> tuple[TargetPlan, list[Any]]:
        """The pages to render, from the files that differ between the baseline and the commit."""
        assert ctx.baseline_sha is not None and ctx.style is not None
        diff_files = git.changed_files_between(ws, ctx.baseline_sha, ctx.commit_sha)
        changed = [ChangedFile(path=f.path, status=f.status.value) for f in diff_files]
        plan = plan_targets(
            changed, ctx.style, config.route_params, config.routes, config.max_routes
        )
        return plan, diff_files

    def _plan_from_copy(
        self, ctx: _Context, config: PreviewConfig, git: GitLabService
    ) -> tuple[TargetPlan, list[Any]] | None:
        """``_plan`` on the local copy's repository; None when the copy cannot answer."""
        assert ctx.baseline_sha is not None
        try:
            if not (ctx.layout.repo / ".git").is_dir():
                return None
            ws = ctx.layout.workspace(str(ctx.workflow_id))
            if not (
                git.commit_exists(ws, ctx.baseline_sha) and git.commit_exists(ws, ctx.commit_sha)
            ):
                return None
            return self._plan(git, ws, ctx, config)
        except Exception as exc:  # noqa: BLE001 - the clone path decides instead
            logger.debug("shots: could not plan from the local copy: %s", _reason(exc))
            return None

    def _without_targets(
        self, ctx: _Context, plan: TargetPlan, out_dir: Path
    ) -> ShotOutcome | None:
        """The outcome when there is nothing to render (None: there is)."""
        if plan.targets:
            return None
        if not plan.has_ui:
            manifest = self._manifest(ctx, "no_ui", "the iteration changed no page", [], plan)
            self._write(out_dir, manifest)
            return ShotOutcome("no_ui", manifest.reason, 0, 0, out_dir, manifest)
        reason = "no page could be captured (see what was not captured)"
        manifest = self._manifest(ctx, "skipped", reason, [], plan)
        self._write(out_dir, manifest)
        return ShotOutcome("skipped", reason, 0, 0, out_dir, manifest)

    def _out_dir(self, ctx: _Context) -> Path:
        return ctx.layout.version_dir(str(ctx.workflow_id)) / SHOTS_DIR / f"iter-{ctx.iteration}"

    # ----- rendering --------------------------------------------------------------------------

    def _render(
        self,
        ctx: _Context,
        config: PreviewConfig,
        git: GitLabService,
        ws: Workspace,
        plan: TargetPlan,
        diff_files: list[Any],
        out_dir: Path,
    ) -> ShotOutcome:
        wf = str(ctx.workflow_id)
        repo = ws.repo_path
        viewports = [(int(w), int(h)) for w, h in config.viewports]
        pending = [_Pending(t, vp) for t in plan.targets for vp in viewports]

        failure = install_dependencies(
            self._runner, self._image, repo, config, wf, run_prefix="shots-install"
        )
        if failure is not None:
            return self._finish(ctx, plan, [], "failed", failure, out_dir)

        after_dir = repo / WORK_DIR / "after"
        problem = self._capture_routes(repo, wf, config, plan.targets, "after")
        if problem is not None:
            return self._finish(
                ctx, plan, [], "failed", f"the pages did not render: {problem}", out_dir
            )
        self._read_records(after_dir, pending, "after")

        cache = ctx.layout.path / CACHE_DIR / str(ctx.baseline_sha)
        need_before = self._fill_from_cache(pending, cache)
        before_problem: str | None = None
        if need_before:
            before_problem = self._capture_before(
                ctx, config, git, ws, diff_files, need_before, pending, cache
            )

        self._compare(repo, wf, pending)
        entries = [self._entry(p, before_problem) for p in pending]
        # A page that stopped rendering still has its "before": that is a result, not a failure.
        usable = any(
            _rendered(p.after, p.after_path) or _rendered(p.before, p.before_path) for p in pending
        )
        status: Status = "done" if usable else "failed"
        reason = before_problem
        return self._finish(ctx, plan, entries, status, reason, out_dir, pending)

    def _capture_routes(
        self,
        repo: Path,
        wf: str,
        config: PreviewConfig,
        targets: list[ShotTarget],
        name: str,
    ) -> str | None:
        """Render ``targets`` into ``<repo>/.ai-factory-shots/<name>``. None: it ran, else why not."""
        work = repo / WORK_DIR
        out = work / name
        out.mkdir(parents=True, exist_ok=True)
        request = {
            "start": config.start_argv,
            "port": config.port,
            "ready_path": config.ready_path,
            "routes": [{"id": t.key, "route": t.route} for t in targets],
            "viewports": config.viewports,
            "env": config.env,
            "out_dir": f"/workspace/{WORK_DIR}/{name}",
            "start_timeout": min(
                300, capped_timeout(self._runner, config.capture_timeout_seconds) // 2
            ),
            "page_timeout": 120,
            "stable": True,
            "mask": config.mask,
            "max_height": MAX_HEIGHT,
        }
        (work / f"{name}-request.json").write_text(json.dumps(request), encoding="utf-8")
        result = self._runner.run(
            SandboxSpec(
                workflow_id=wf,
                run_id=f"shots-{name}-{uuid.uuid4().hex[:8]}",
                workspace_path=repo,
                command=[
                    "python3",
                    "/opt/ai-factory/capture.py",
                    f"/workspace/{WORK_DIR}/{name}-request.json",
                ],
                image=self._image,
                env={"NEXT_TELEMETRY_DISABLED": "1"},
                timeout_seconds=capped_timeout(self._runner, config.capture_timeout_seconds),
                memory="4g",
                network_mode=NetworkMode.PROXY
                if config.render_network == "proxy"
                else NetworkMode.NONE,
            ),
            context="validation",
        )
        manifest_path = out / "manifest.json"
        if not manifest_path.is_file():
            tail = (result.stderr or result.stdout)[-300:]
            return f"rendering produced no result: {scrub(tail)}"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("error"):
            return scrub(str(manifest["error"]))[:300]
        return None

    @staticmethod
    def _read_records(out: Path, pending: list[_Pending], which: str) -> None:
        """Attach each page record of ``out/manifest.json`` to its ``(route, viewport)``."""
        try:
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        by_key = {
            (str(r.get("id")), int(r["viewport"][0]), int(r["viewport"][1])): r
            for r in manifest.get("pages") or []
            if isinstance(r, dict) and isinstance(r.get("viewport"), list)
        }
        for p in pending:
            record = by_key.get((p.target.key, p.viewport[0], p.viewport[1]))
            if record is None:
                continue
            path = out / f"{p.target.key}-{p.viewport[0]}x{p.viewport[1]}.png"
            if which == "after":
                p.after, p.after_path = record, path if path.is_file() else None
            else:
                p.before, p.before_path = record, path if path.is_file() else None

    @staticmethod
    def _fill_from_cache(pending: list[_Pending], cache: Path) -> list[_Pending]:
        """Use cached "before" shots; the pages still missing one are returned. New pages have no
        "before" and are never captured at the baseline."""
        missing: list[_Pending] = []
        for p in pending:
            if p.target.kind == "new":
                continue
            cached = cache / f"{p.target.key}-{p.viewport[0]}x{p.viewport[1]}.png"
            if _png_ok(cached):
                p.before_path = cached
                p.before = {"status": 200, "cached": True}
            else:
                missing.append(p)
        return missing

    def _capture_before(
        self,
        ctx: _Context,
        config: PreviewConfig,
        git: GitLabService,
        ws: Workspace,
        diff_files: list[Any],
        need: list[_Pending],
        pending: list[_Pending],
        cache: Path,
    ) -> str | None:
        """Check out the baseline in the disposable workspace and render the missing "before"
        shots; successful ones go into the cache. Returns a problem, or None."""
        wf = str(ctx.workflow_id)
        repo = ws.repo_path
        assert ctx.baseline_sha is not None
        git.checkout_detached(ws, ctx.baseline_sha)
        if any(Path(f.path).name in MANIFEST_FILES for f in diff_files):
            node_modules = repo / "node_modules"
            if node_modules.exists():
                remove_tree(node_modules)  # inside the disposable workspace
            failure = install_dependencies(
                self._runner, self._image, repo, config, wf, run_prefix="shots-install-base"
            )
            if failure is not None:
                return f"the baseline could not be prepared: {failure}"
        keys = {p.target.key: p.target for p in need}
        problem = self._capture_routes(repo, wf, config, list(keys.values()), "before")
        if problem is not None:
            return f"the baseline did not render: {problem}"
        needed = {id(p) for p in need}
        subset = [p for p in pending if id(p) in needed]
        self._read_records(repo / WORK_DIR / "before", subset, "before")
        cache.mkdir(parents=True, exist_ok=True)
        for p in subset:
            if _rendered(p.before, p.before_path) and p.before_path is not None:
                target = cache / f"{p.target.key}-{p.viewport[0]}x{p.viewport[1]}.png"
                shutil.copyfile(p.before_path, target)
        return None

    def _compare(self, repo: Path, wf: str, pending: list[_Pending]) -> None:
        """Make the difference images in the preview image (no network). A failure only means
        there is no difference image; it never fails the capture."""
        pairs = [
            p
            for p in pending
            if _rendered(p.after, p.after_path)
            and p.before_path is not None
            and _status_ok(p.before)
            and _png_ok(p.before_path)
            and p.after_path is not None
            and _png_ok(p.after_path)
        ]
        if not pairs:
            return
        stage = repo / WORK_DIR / "compare"
        stage.mkdir(parents=True, exist_ok=True)
        request_pairs = []
        for p in pairs:
            stem = f"{p.target.key}-{p.viewport[0]}x{p.viewport[1]}"
            assert p.before_path is not None and p.after_path is not None
            shutil.copyfile(p.before_path, stage / f"{stem}-before.png")
            shutil.copyfile(p.after_path, stage / f"{stem}-after.png")
            request_pairs.append(
                {
                    "id": stem,
                    "before": f"/workspace/{WORK_DIR}/compare/{stem}-before.png",
                    "after": f"/workspace/{WORK_DIR}/compare/{stem}-after.png",
                    "out": f"/workspace/{WORK_DIR}/compare/{stem}-diff.png",
                }
            )
        (repo / WORK_DIR / "compare-request.json").write_text(
            json.dumps(
                {
                    "pairs": request_pairs,
                    "result": f"/workspace/{WORK_DIR}/compare-result.json",
                    "threshold": 16,
                }
            ),
            encoding="utf-8",
        )
        try:
            self._runner.run(
                SandboxSpec(
                    workflow_id=wf,
                    run_id=f"shots-compare-{uuid.uuid4().hex[:8]}",
                    workspace_path=repo,
                    command=[
                        "python3",
                        "/opt/ai-factory/compare.py",
                        f"/workspace/{WORK_DIR}/compare-request.json",
                    ],
                    image=self._image,
                    timeout_seconds=capped_timeout(self._runner, 300),
                    memory="2g",
                    network_mode=NetworkMode.NONE,
                ),
                context="validation",
            )
            results = json.loads((repo / WORK_DIR / "compare-result.json").read_text("utf-8"))
        except Exception as exc:  # noqa: BLE001 - no difference images; before/after still shown
            logger.warning("shots: compare failed: %s", _reason(exc))
            return
        for p in pairs:
            stem = f"{p.target.key}-{p.viewport[0]}x{p.viewport[1]}"
            result = (results.get("pairs") or {}).get(stem)
            if isinstance(result, dict) and not result.get("error"):
                p.result = result
                diff = stage / f"{stem}-diff.png"
                p.diff_path = diff if _png_ok(diff) else None

    # ----- turning what happened into entries -------------------------------------------------

    def _entry(self, p: _Pending, before_problem: str | None) -> ShotEntry:
        after_ok = _rendered(p.after, p.after_path)
        before_ok = _rendered(p.before, p.before_path)
        status_before = (p.before or {}).get("status")
        status_after = (p.after or {}).get("status")
        errors = [str(e) for e in ((p.after or {}).get("console_errors") or [])][:5]
        error: str | None = None
        state: State
        if p.target.kind == "new":
            state = "new_page" if after_ok else "after_failed"
        elif after_ok and before_ok:
            state = "compared"
        elif after_ok and status_before == 404:
            state = "new_page"
        elif after_ok:
            state = "before_failed"
            error = before_problem or str((p.before or {}).get("error") or "")[:300] or None
        elif before_ok:
            state = "after_failed"
            error = str((p.after or {}).get("error") or "")[:300] or UNUSABLE
        else:
            state = "failed"
            error = str((p.after or {}).get("error") or before_problem or "")[:300] or UNUSABLE
        if state == "compared" and p.diff_path is None:
            error = NOT_COMPARED
        result = p.result
        width, height = p.viewport
        return ShotEntry(
            route=p.target.route,
            route_hash=p.target.key,
            kind=p.target.kind,
            viewport=[width, height],
            state=state,
            changed_ratio=result.get("changed_ratio"),
            boxes=[list(map(int, b)) for b in result.get("boxes") or []][:20],
            size_changed=result.get("size_changed"),
            status_before=status_before if isinstance(status_before, int) else None,
            status_after=status_after if isinstance(status_after, int) else None,
            errors_after=errors,
            error=error,
        )

    # ----- writing the result -----------------------------------------------------------------

    def _manifest(
        self,
        ctx: _Context,
        status: Status,
        reason: str | None,
        entries: list[ShotEntry],
        plan: TargetPlan,
    ) -> Manifest:
        return Manifest(
            iteration=ctx.iteration,
            baseline_sha=ctx.baseline_sha,
            commit_sha=ctx.commit_sha,
            created_at=self._clock().isoformat(),
            status=status,
            reason=reason[:400] if reason else None,
            entries=entries,
            not_captured=[
                NotCaptured(route=s.route, path=s.path[:300], reason=s.reason[:400])
                for s in plan.not_captured
            ],
            removed_pages=[
                NotCaptured(route=s.route, path=s.path[:300], reason=s.reason[:400])
                for s in plan.removed
            ],
        )

    @staticmethod
    def _write(out_dir: Path, manifest: Manifest) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        tmp = out_dir / "manifest.json.tmp"
        tmp.write_text(manifest.model_dump_json(indent=1), encoding="utf-8")
        tmp.replace(out_dir / "manifest.json")

    def _finish(
        self,
        ctx: _Context,
        plan: TargetPlan,
        entries: list[ShotEntry],
        status: Status,
        reason: str | None,
        out_dir: Path,
        pending: list[_Pending] | None = None,
    ) -> ShotOutcome:
        """Copy the screenshots into the version's folder, write the manifest, report."""
        if out_dir.exists():
            confined_rmtree(out_dir, ctx.layout.path)  # a re-run replaces the iteration's shots
        out_dir.mkdir(parents=True, exist_ok=True)
        used = 0
        final: list[ShotEntry] = []
        by_key = {(p.target.key, p.viewport): p for p in pending or []}
        for entry in entries:
            p = by_key.get((entry.route_hash, (entry.viewport[0], entry.viewport[1])))
            names: dict[str, str | None] = {"before": None, "after": None, "diff": None}
            stem = f"{entry.route_hash}-{entry.viewport[0]}x{entry.viewport[1]}"
            if p is not None:
                for field_name, source in (
                    ("before", p.before_path),
                    ("after", p.after_path),
                    ("diff", p.diff_path),
                ):
                    if source is None or not _png_ok(source):
                        continue
                    size = source.stat().st_size
                    name = f"{stem}-{field_name}.png"
                    if used + size > MAX_ITERATION_BYTES or not FILE_RE.fullmatch(name):
                        continue
                    shutil.copyfile(source, out_dir / name)
                    used += size
                    names[field_name] = name
            final.append(entry.model_copy(update=names))
        manifest = self._manifest(ctx, status, reason, final, plan)
        manifest = self._describe(ctx, manifest, out_dir)
        self._write(out_dir, manifest)
        captured = sum(1 for e in final if e.after)
        return ShotOutcome(status, reason, len(final), captured, out_dir, manifest)

    # ----- the optional description (LC-43) ---------------------------------------------------

    def _describe(self, ctx: _Context, manifest: Manifest, out_dir: Path) -> Manifest:
        if (
            self._describer is None
            or not ctx.describe
            or not any(e.state == "compared" for e in manifest.entries)
        ):
            return manifest
        pairs: list[DescribePair] = []
        for entry in manifest.entries:
            if entry.state != "compared" or not entry.before or not entry.after:
                continue
            width = entry.viewport[0]
            pairs.append(
                DescribePair(
                    entry.route,
                    "mobile" if width <= MOBILE_MAX_WIDTH else "desktop",
                    (out_dir / entry.before).read_bytes(),
                    (out_dir / entry.after).read_bytes(),
                    entry.changed_ratio,
                )
            )
        try:
            descriptions, note = self._describer.describe(
                ctx.workflow_id, pairs, {"story": ctx.story_id, "iteration": ctx.iteration}
            )
        except Exception as exc:  # noqa: BLE001 - a missing description never fails the capture
            return manifest.model_copy(
                update={"description_note": f"unavailable: {_reason(exc)}"[:400]}
            )
        return manifest.model_copy(update={"descriptions": descriptions, "description_note": note})


__all__ = [
    "CACHE_DIR",
    "SHOTS_DIR",
    "DescribePair",
    "ShotDescriber",
    "ShotOutcome",
    "ShotService",
]
