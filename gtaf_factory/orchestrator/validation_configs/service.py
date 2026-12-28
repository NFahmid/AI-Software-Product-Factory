"""CI check lists for repositories without a hand-written one: drafted, decided by a person, loaded.

``validation_configs/<group>/<project>.yaml`` stays the first and strongest source: a hand-written
file always wins. For any other repository, onboarding drafts a check list from the commands the
repository itself declares (``ProfileFacts.validation_commands``), and the CI step uses it only
after a person approved it (``ValidationConfigStatus.APPROVED``) and only while its content still
hashes to what was approved. The draft lives in the factory's database, never in the target
repository, so the code under test cannot choose or weaken its own checks.

``load`` is the ``config_loader`` the CI step is built with; ``effective_commands`` tells the
Engineering Agent which commands CI will run, so it runs the same ones before pushing.
"""

from __future__ import annotations

import hashlib
import re
import shlex
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.validation_config_draft import (
    ValidationConfigDraft,
    ValidationConfigStatus,
)
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.validation_configs.repair import repair_check_list
from gtaf_factory.policy_engine.credentials import sandbox_always_denied
from gtaf_factory.schemas.ci_result import CheckKind
from gtaf_factory.schemas.repo_profile import CommandHint
from gtaf_factory.stacks import get_registry
from gtaf_factory.stacks.plan import EnvironmentPlan
from gtaf_factory.stacks.registry import StackMatch
from gtaf_factory.validation_engine.config import CheckConfig, ValidationConfig
from gtaf_factory.validation_engine.errors import (
    AmbiguousValidationConfigError,
    ValidationConfigError,
)
from gtaf_factory.validation_engine.loader import (
    config_path,
    load_validation_config,
    parse_validation_config,
)
from gtaf_factory.validation_engine.stacks import stack_for_commands

ACTOR_ID = "validation_config"
_NAME_SAFE = re.compile(r"[^A-Za-z0-9_-]+")
#: Draft check order and which kinds block the gate. Formatting is reported, never blocking.
_KIND_ORDER = {"lint": 0, "format": 1, "typecheck": 2, "test": 3, "build": 4}
_REQUIRED_KINDS = {"lint", "typecheck", "test", "build"}
_CONFIG_KIND = {
    "lint": "lint",
    "format": "lint",
    "typecheck": "other",
    "test": "test",
    "build": "build",
}


@dataclass(frozen=True, slots=True)
class CommandStep:
    """One command of a check list as the engineering run executes it."""

    name: str
    argv: list[str]
    working_directory: str = "."
    timeout_seconds: int | None = None
    env: dict[str, str] = field(default_factory=dict)
    #: A setup step that needs no network (preparation), not an install.
    offline: bool = False
    #: A setup step whose failure does not stop anything (``required: false``).
    tolerant: bool = False


def is_setup_check(check: CheckConfig) -> bool:
    """An install (network through the proxy) or a preparation step (generated code): what runs
    before anything is tested, in the engineering run as in CI."""
    return _is_install(check) or bool(_PREPARE_NAME.search(check.name))


def _is_install(check: CheckConfig) -> bool:
    """An install check: the only kind that fetches dependencies for everything else. A build
    check may also use the proxy, but it is still a build (it runs with the tests, not before)."""
    return check.network == "proxy" and check.resolved_kind is CheckKind.INSTALL


_PREPARE_NAME = re.compile(r"(^|-)prepare(-\d+)?$")


@dataclass(frozen=True, slots=True)
class EffectiveSteps:
    image: str | None
    setup: list[CommandStep]
    tests: list[CommandStep]


def _shown(check: CheckConfig) -> str:
    """A check's command as a person (or the coding agent) would type it from the root."""
    if check.working_directory == ".":
        return check.command
    return f"cd {check.working_directory} && {check.command}"


class ValidationConfigPending(ValidationConfigError):
    """The repository's check list is a draft (or missing) and needs a person's decision."""


@dataclass(frozen=True, slots=True)
class DraftView:
    draft_id: uuid.UUID
    project_path: str
    content: str
    status: ValidationConfigStatus


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slug(directory: str) -> str:
    return _NAME_SAFE.sub("-", directory.replace("/", "-")).strip("-")[:16] or "root"


def _files_in(directory: str, paths: Collection[str]) -> set[str]:
    """The names of the files in ``paths`` that are directly in ``directory``."""
    prefix = "" if directory == "." else directory + "/"
    return {p[len(prefix) :] for p in paths if p.startswith(prefix) and "/" not in p[len(prefix) :]}


def _image_for(matches: list[StackMatch], images: Mapping[str, str] | None) -> str | None:
    """The one image that has every toolchain the checks need. Several toolchains (an npm frontend
    and a Go backend): the registered bundle carrying all of them, else the first one's."""
    if not matches:
        return None
    names = {m.toolchain.name for m in matches}
    bundle = matches[0].bundle
    if len(names) > 1:
        registry = get_registry()
        carriers = sorted(
            (b for b in registry.bundles.values() if names <= set(b.toolchains)),
            key=lambda b: (len(b.toolchains), b.id),
        )
        if carriers:
            bundle = carriers[0]
    return (images or {}).get(bundle.id, bundle.image)


def _write_limits(
    check: dict[str, object], memory: str | None, cpus: float | None, pids: int | None
) -> None:
    """The resource profile of a heavy toolchain, as the check's own limits."""
    if memory:
        check["memory"] = memory
    if cpus:
        check["cpus"] = cpus
    if pids:
        check["pids"] = pids


def draft_yaml(
    project_path: str,
    commands: list[CommandHint],
    *,
    lockfile: bool = False,
    lockfiles: Collection[str] = (),
    files: Collection[str] = (),
    images: Mapping[str, str] | None = None,
    plan: EnvironmentPlan | None = None,
) -> str | None:
    """A check list in the ``validation_configs`` format, or None when nothing usable was found.

    With ``plan`` (``gtaf_factory.stacks.plan``, built from the whole repository by the stack detector) the
    install and preparation steps, the environment of each check and the image come from it; the
    rest of this text describes the older way, kept for a profile that has no stack manifest.

    Every command runs in the folder it was declared for (``working_directory``), so a repository
    with its code in ``backend/`` and ``frontend/`` gets checks that run there. For a folder whose
    commands belong to a stack with an install step (npm, Dart/Flutter, ...; the stack registry
    says which) the list starts with that folder's install check (``network: proxy``: the one step
    that may fetch packages), and the config names the image that has the toolchains; the other
    commands then read the fetched packages instead of reaching for the network. A lock file
    committed in the folder (``lockfiles``; ``lockfile`` is the same for the root) is enforced.
    ``images`` maps a bundle id to the image to name instead of the registry's.
    """
    hints = [h for h in commands if h.kind in _KIND_ORDER]
    if not hints:
        return None
    if plan is not None:
        return _draft_from_plan(project_path, hints, plan, images)
    directories: list[str] = []
    for hint in hints:
        if hint.directory not in directories:
            directories.append(hint.directory)
    named = directories != ["."]
    locks = set(lockfiles)

    installs: list[dict[str, object]] = []
    matches: list[StackMatch] = []
    stacks: dict[str, StackMatch | None] = {}
    known = sorted(locks | set(files))
    taken: set[str] = set()
    for directory in directories:
        in_dir = [h.command for h in hints if h.directory == directory]
        stack = stack_for_commands(in_dir)
        stacks[directory] = stack
        if stack is not None:
            matches.append(stack)
        folder_files = _files_in(directory, known) if known else None
        for match in get_registry().install_matches(in_dir):
            # A built-in toolchain (Python) installs only when the folder's files say from what.
            if match.toolchain.builtin and folder_files is None:
                continue
            lock = match.toolchain.install.lockfile if match.toolchain.install else None
            committed = bool(
                lock
                and (
                    (directory == "." and lockfile)
                    or (lock if directory == "." else f"{directory}/{lock}") in locks
                )
            )
            install = match.install_check(lockfile=committed, files=folder_files)
            if install is None:
                continue
            base = f"{_slug(directory)}-install" if named else "install"
            name, n = base, 2
            while name in taken:
                name, n = f"{base}-{n}", n + 1
            taken.add(name)
            install["name"] = name
            if directory != ".":
                install["working_directory"] = directory
            installs.append(install)

    checks: list[dict[str, object]] = list(installs)
    names = {str(c["name"]) for c in checks}
    ordered = sorted(
        hints, key=lambda h: (_KIND_ORDER.get(h.kind, 9), directories.index(h.directory))
    )
    for hint in ordered:
        kind = _NAME_SAFE.sub("-", hint.kind).strip("-")[:12] or "check"
        base = f"{_slug(hint.directory)}-{kind}" if named else kind
        name, n = base, 2
        while name in names:
            name, n = f"{base}-{n}", n + 1
        names.add(name)
        stack = stacks.get(hint.directory)
        check: dict[str, object] = {
            "name": name,
            "command": stack.adapt(hint.command) if stack is not None else hint.command,
            "required": hint.kind in _REQUIRED_KINDS and not hint.advisory,
            "kind": _CONFIG_KIND[hint.kind],
        }
        if hint.directory != ".":
            check["working_directory"] = hint.directory
        checks.append(check)

    header = (
        f"# Generated for {project_path} from the commands the repository declares.\n"
        "# Review before approving: these commands run in the sandbox (network off) on every\n"
        "# engineering iteration, and the required ones block the CI gate.\n"
    )
    if installs:
        header += (
            "# The install checks are the only steps with network access (the install proxy,\n"
            "# which reaches only the package registries its operator allowed); they fetch the\n"
            "# packages once and every other check reads them offline.\n"
        )
    document: dict[str, object] = {"version": 1, "stop_on_failure": False}
    image = _image_for(matches, images)
    if image is not None:
        document["image"] = image
    document["checks"] = checks
    body = yaml.safe_dump(document, sort_keys=False)
    text = header + body
    parse_validation_config(text, source=f"draft for {project_path}")  # never store a bad one
    return text


_HEADER = (
    "# Generated for {project} from the commands the repository declares and the projects the\n"
    "# stack detector found in it. Review before approving: these commands run in the sandbox\n"
    "# (network off) on every engineering iteration, and the required ones block the CI gate.\n"
)
_INSTALL_NOTE = (
    "# The install checks are the only steps with network access (the install proxy, which\n"
    "# reaches only the package registries its operator allowed); they fetch the packages once\n"
    "# and every other check reads them offline.\n"
)


def _sandbox_env(env: Mapping[str, str]) -> dict[str, str]:
    """``env`` without the names the sandbox always refuses (``DATABASE_*``, ``DB_*``, ``PG*``...):
    one of them gets the whole check rejected before it runs. A profile read before that rule
    may still carry them."""
    return {name: value for name, value in env.items() if not sandbox_always_denied(name)}


def _draft_from_plan(
    project_path: str,
    hints: list[CommandHint],
    plan: EnvironmentPlan,
    images: Mapping[str, str] | None,
) -> str:
    registry = get_registry()
    directories: list[str] = []
    for item in [*(s.directory for s in plan.install_steps()), *(h.directory for h in hints)]:
        if item not in directories:
            directories.append(item)
    named = directories != ["."]
    taken: set[str] = set()

    def unique(base: str) -> str:
        name, n = base[:32], 2
        while name in taken:
            suffix = f"-{n}"
            name, n = base[: 32 - len(suffix)] + suffix, n + 1
        taken.add(name)
        return name

    checks: list[dict[str, object]] = []
    for step in plan.install_steps():
        slug = _slug(step.directory)
        check: dict[str, object] = {
            "name": unique(f"{slug}-{step.kind}" if named else step.kind),
            "command": step.command if step.kind == "install" else registry.offline(step.command),
            "required": not step.tolerant,
            "kind": "install" if step.kind == "install" else "other",
        }
        if step.kind == "install":
            check["network"] = "proxy"
            if not step.tolerant:
                check["stop_on_failure"] = True
        else:
            check["required"] = True
            check["stop_on_failure"] = True
        if step.timeout_seconds:
            check["timeout_seconds"] = step.timeout_seconds
        _write_limits(check, step.memory, step.cpus, step.pids)
        if step.directory != ".":
            check["working_directory"] = step.directory
        env = _sandbox_env(plan.env_for(step.directory))
        if env and step.kind != "install":
            check["env"] = env
        checks.append(check)

    ordered = sorted(
        hints, key=lambda h: (_KIND_ORDER.get(h.kind, 9), directories.index(h.directory))
    )
    for hint in ordered:
        kind = _NAME_SAFE.sub("-", hint.kind).strip("-")[:12] or "check"
        check = {
            "name": unique(f"{_slug(hint.directory)}-{kind}" if named else kind),
            "command": registry.offline(hint.command),
            "required": hint.kind in _REQUIRED_KINDS and not hint.advisory,
            "kind": _CONFIG_KIND[hint.kind],
        }
        if hint.directory != ".":
            check["working_directory"] = hint.directory
        component = plan.component_at(hint.directory)
        spec = registry.toolchains.get(component.toolchain) if component else None
        if spec is not None and spec.resources and spec.resources.check_timeout_seconds:
            check["timeout_seconds"] = spec.resources.check_timeout_seconds
        if spec is not None and spec.resources:
            profile = spec.resources
            _write_limits(check, profile.memory, profile.cpus, profile.pids)
        env = _sandbox_env(plan.env_for(hint.directory))
        if env:
            check["env"] = env
        checks.append(check)

    header = _HEADER.format(project=project_path)
    if plan.install_steps():
        header += _INSTALL_NOTE
    document: dict[str, object] = {"version": 1, "stop_on_failure": False}
    if plan.toolchains or plan.versions:
        document["image"] = (images or {}).get(plan.bundle_id, plan.image)
    document["checks"] = checks
    text = header + yaml.safe_dump(document, sort_keys=False)
    parse_validation_config(text, source=f"draft for {project_path}")  # never store a bad one
    return text


def _installs(text: str) -> list[tuple[str, int]]:
    """The install checks of a drafted config (command, timeout). A stack's install step can
    change after a draft was made (a revised toolchain), and a draft that still names the old one
    makes every later offline check fail, so a change here makes the draft stale."""
    try:
        document = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return []
    return [
        (str(c.get("command")), int(c.get("timeout_seconds") or 0))
        for c in document.get("checks") or []
        if isinstance(c, dict) and c.get("kind") == "install"
    ]


class ValidationConfigService:
    def __init__(self, db: Session, *, config_dir: Path | str | None = None) -> None:
        self._db = db
        self._config_dir = config_dir
        self._audit = AuditService(db)

    # -- reading ----------------------------------------------------------------------------

    def has_file(self, project_path: str) -> bool:
        try:
            return config_path(project_path, self._config_dir).is_file()
        except AmbiguousValidationConfigError:
            raise  # two files for one repository: say so, do not pick one
        except ValidationConfigError:
            return False

    def latest(self, project_path: str) -> ValidationConfigDraft | None:
        return self._db.scalars(
            select(ValidationConfigDraft)
            .where(ValidationConfigDraft.project_path == project_path)
            .order_by(ValidationConfigDraft.created_at.desc())
        ).first()

    def pending(self, project_path: str) -> DraftView | None:
        """The draft waiting for a decision, if the repository needs one."""
        if self.has_file(project_path):
            return None
        row = self.latest(project_path)
        if row is None or row.status is not ValidationConfigStatus.DRAFT:
            return None
        return DraftView(row.draft_id, row.project_path, row.content, row.status)

    def load(self, project_path: str) -> ValidationConfig:
        """The CI step's loader: the hand-written file, else the approved draft, else refuse."""
        if self.has_file(project_path):
            return load_validation_config(project_path, config_dir=self._config_dir)
        row = self.latest(project_path)
        if row is None:
            raise ValidationConfigPending(
                f"no validation config for repository {project_path!r}: onboarding found no "
                "check commands; add validation_configs/" + project_path + ".yaml (or .yml)"
            )
        if row.status is not ValidationConfigStatus.APPROVED:
            raise ValidationConfigPending(
                f"the generated CI check list for {project_path!r} is {row.status.value.lower()}; "
                "a person must approve it before engineering runs"
            )
        if _hash(row.content) != row.content_hash:
            raise ValidationConfigError(
                f"the approved CI check list for {project_path!r} was changed after approval"
            )
        return parse_validation_config(row.content, source=f"approved draft {row.draft_id}")

    def effective_commands(self, project_path: str) -> tuple[list[str], list[str]] | None:
        """``(test_command_argv, all_commands)`` CI will run, or None when it cannot load yet."""
        try:
            config = self.load(project_path)
        except ValidationConfigError:
            return None
        # The install checks (network: proxy) are the factory's job, done before anything runs:
        # the agent is told about the checks it can run itself.
        commands = [_shown(check) for check in config.checks if not is_setup_check(check)]
        test = self._test_check(config)
        argv = shlex.split(test.command) if test is not None else []
        return argv, commands

    def effective_setup(self, project_path: str) -> tuple[str | None, list[list[str]]]:
        """``(image, install_argvs)``: the sandbox image the repository's config names (None: the
        default) and the install checks (``network: proxy``) the engineering run performs, as
        argument lists, before its baseline. ``(None, [])`` when there is no config yet."""
        try:
            config = self.load(project_path)
        except ValidationConfigError:
            return None, []
        return config.image, [c.argv for c in config.checks if _is_install(c)]

    def effective_steps(self, project_path: str) -> EffectiveSteps | None:
        """What the engineering run does with the repository's config: the image, the install
        checks before the baseline, and every required test check (each in its own folder).
        None when there is no usable config yet."""
        try:
            config = self.load(project_path)
        except ValidationConfigError:
            return None
        setup = [
            CommandStep(
                c.name,
                c.argv,
                c.working_directory,
                c.timeout_seconds,
                dict(c.env),
                offline=c.network == "none",
                tolerant=not c.required,
            )
            for c in config.checks
            if is_setup_check(c)
        ]
        tests = [
            CommandStep(c.name, c.argv, c.working_directory, c.timeout_seconds, dict(c.env))
            for c in config.checks
            if c.required and c.network == "none" and (c.kind or c.name) in ("test", "tests")
        ]
        return EffectiveSteps(image=config.image, setup=setup, tests=tests)

    @staticmethod
    def _test_check(config: ValidationConfig):  # type: ignore[no-untyped-def]
        return next(
            (c for c in config.checks if (c.kind or c.name) in ("test", "tests")),
            None,
        )

    def test_check_name(self, project_path: str) -> str | None:
        """The name of the check whose command the baseline runs, or None (no config yet, or it
        has no test check)."""
        try:
            config = self.load(project_path)
        except ValidationConfigError:
            return None
        check = self._test_check(config)
        return check.name if check is not None else None

    # -- writing ----------------------------------------------------------------------------

    def ensure_draft(
        self,
        project_path: str,
        commands: list[CommandHint],
        *,
        workflow_id: uuid.UUID,
        profile_id: uuid.UUID | None,
        lockfile: bool = False,
        lockfiles: Collection[str] = (),
        files: Collection[str] = (),
        images: Mapping[str, str] | None = None,
        plan: EnvironmentPlan | None = None,
    ) -> DraftView | None:
        """Draft a check list when the repository has no hand-written file.

        A repository drafted before keeps its draft or decision while the repository looks the
        same. A new repository profile (a new commit, or a newer way of reading the repository)
        whose check list comes out different gets a new draft, which replaces the old one: a
        check list drafted from an older reading (missing folders, an image that did not exist
        yet) is not kept forever."""
        if self.has_file(project_path):
            return self.pending(project_path)
        latest = self.latest(project_path)
        text = draft_yaml(
            project_path,
            commands,
            lockfile=lockfile,
            lockfiles=lockfiles,
            files=files,
            images=images,
            plan=plan,
        )
        # A check list that already failed its run in the sandbox, or that nobody decided on yet,
        # is not kept over a different draft: the factory's drafting may have improved since (a
        # variable the sandbox refuses, say), and keeping the old text would stop every new
        # workflow at the same place. Replacing an undecided draft loses no decision.
        replaceable = (latest.verification or {}).get("ok") is False if latest else False
        if latest is not None and latest.status is ValidationConfigStatus.DRAFT:
            replaceable = True
        if latest is not None and (
            text is None
            or latest.content == text
            or (
                not replaceable
                and (
                    profile_id is None
                    or (
                        latest.source_profile_id == profile_id
                        and _installs(latest.content) == _installs(text)
                    )
                )
            )
        ):
            return self.pending(project_path)
        if text is None:
            return None
        row = ValidationConfigDraft(
            project_path=project_path,
            content=text,
            content_hash=_hash(text),
            status=ValidationConfigStatus.DRAFT,
            source_profile_id=profile_id,
            # The clock, not the transaction's start time: a draft that replaces another in the
            # same transaction must still be the latest.
            created_at=datetime.now(UTC),
        )
        self._db.add(row)
        self._db.flush()
        self._record(
            workflow_id,
            AuditEventType.VALIDATION_CONFIG_DRAFTED,
            project_path=project_path,
            draft_id=str(row.draft_id),
            checks=len(yaml.safe_load(text)["checks"]),
            replaces=str(latest.draft_id) if latest is not None else None,
        )
        return DraftView(row.draft_id, row.project_path, row.content, row.status)

    def needs_verification(self, project_path: str) -> ValidationConfigDraft | None:
        """The approved generated check list of ``project_path`` that has not been run in the
        sandbox yet (a hand-written file is the person's own and is not)."""
        if self.has_file(project_path):
            return None
        row = self.latest(project_path)
        if row is None or row.status is not ValidationConfigStatus.APPROVED:
            return None
        return row if not (row.verification or {}).get("ok") else None

    def record_verification(
        self, draft_id: uuid.UUID, outcome: dict[str, object], *, workflow_id: uuid.UUID
    ) -> None:
        row = self._db.get(ValidationConfigDraft, draft_id)
        if row is None:
            raise ValidationConfigError(f"no validation config draft {draft_id}")
        row.verification = dict(outcome)
        self._db.flush()
        self._record(
            workflow_id,
            AuditEventType.VALIDATION_CONFIG_VERIFIED,
            project_path=row.project_path,
            draft_id=str(row.draft_id),
            ok=bool(outcome.get("ok")),
            fault=outcome.get("fault"),
        )

    def revise(
        self,
        draft_id: uuid.UUID,
        content: str,
        *,
        workflow_id: uuid.UUID,
        changes: Collection[str],
    ) -> ValidationConfigDraft:
        """Replace the text of an approved check list with a mechanically repaired one (see
        ``validation_configs.repair``) and clear its verification so it is run again. The repair
        only raises time limits and repeats commands already on the list, so the approval stands;
        the change and what it fixed are in the audit log."""
        row = self._db.get(ValidationConfigDraft, draft_id)
        if row is None:
            raise ValidationConfigError(f"no validation config draft {draft_id}")
        if row.status is not ValidationConfigStatus.APPROVED:
            raise ValidationConfigError(f"draft {draft_id} is not approved; nothing to repair")
        # The approval stands only for the repair this module would make itself from the recorded
        # run; any other text (a new command, a changed one) needs a person to approve it again.
        expected = repair_check_list(row.content, row.verification)
        if expected is None or expected.text != content:
            raise ValidationConfigError("not a mechanical repair; it needs a new approval")
        parse_validation_config(content, source=f"repaired draft {draft_id}")
        row.content = content
        row.content_hash = _hash(content)
        row.verification = None
        self._db.flush()
        self._record(
            workflow_id,
            AuditEventType.VALIDATION_CONFIG_DRAFTED,
            project_path=row.project_path,
            draft_id=str(row.draft_id),
            repaired=True,
            changes=list(changes)[:8],
        )
        return row

    def decide(
        self,
        draft_id: uuid.UUID,
        *,
        approve: bool,
        by: str,
        workflow_id: uuid.UUID,
        content: str | None = None,
    ) -> ValidationConfigDraft:
        """Approve (optionally an edited ``content``) or reject a draft. Content is re-validated."""
        row = self._db.get(ValidationConfigDraft, draft_id)
        if row is None:
            raise ValidationConfigError(f"no validation config draft {draft_id}")
        if row.status is not ValidationConfigStatus.DRAFT:
            raise ValidationConfigError(f"draft {draft_id} was already {row.status.value.lower()}")
        if content is not None:
            parse_validation_config(content, source=f"edited draft {draft_id}")
            row.content = content
            row.content_hash = _hash(content)
        row.status = ValidationConfigStatus.APPROVED if approve else ValidationConfigStatus.REJECTED
        row.decided_by = by
        row.decided_at = datetime.now(UTC)
        self._db.flush()
        self._record(
            workflow_id,
            AuditEventType.VALIDATION_CONFIG_DECIDED,
            project_path=row.project_path,
            draft_id=str(row.draft_id),
            decision=row.status.value,
            edited=content is not None,
            decided_by=by,
        )
        return row

    def _record(self, workflow_id: uuid.UUID, event: AuditEventType, **metadata: object) -> None:
        self._audit.record(
            workflow_id=workflow_id,
            event_type=event,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata=dict(metadata),
        )


__all__ = [
    "CommandStep",
    "DraftView",
    "EffectiveSteps",
    "ValidationConfigPending",
    "ValidationConfigService",
    "draft_yaml",
]
