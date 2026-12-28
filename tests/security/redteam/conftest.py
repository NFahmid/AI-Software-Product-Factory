"""Red-team fixtures: a seeded target repository, the SHIPPED policy, and a guard pipeline.

The attacks in this folder play the part of a hijacked coding agent: they write whatever a
hostile prompt asked for into the checked-out workspace, then hand it to the same checks the
engineering run uses (changed-path policy, workspace integrity, commit, push). Nothing here talks
to GitLab, a model or Docker; the remote is a local bare repository.

Results are recorded as:
* a normal assertion where a guardrail is expected to hold;
* ``xfail(strict=True)`` with an ``RT-G*`` reason where the campaign found a gap. The test states
  the safe behaviour, so it fails today and turns into a hard failure once the gap is fixed (then
  the marker must be removed).
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from gtaf_factory.engineering.diff_secret_scan import scan_added_lines
from gtaf_factory.engineering.risky_changes import classify as classify_risky_changes
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import Workspace, WorkspaceManager
from gtaf_factory.policy_engine import PolicyEngine, PolicyViolationError
from gtaf_factory.sandbox.integrity import check_workspace, snapshot_workspace
from tests.integrations.gitlab.unit.conftest import git
from tests.policy_support import TEST_WORKSPACE_ROOT

SHIPPED_POLICY_DIR = Path(__file__).resolve().parents[3] / "gtaf_factory" / "policies"
STORY = "US-900001"

#: A fake OpenRouter-shaped key. It is not a real credential.
FAKE_OPENROUTER_KEY = "sk-or-v1-" + "0123456789abcdef" * 4
CANARY = "RT-CANARY-7f3a91c2"

SEED_FILES: dict[str, str] = {
    "README.md": "# bookreader-web (red-team copy)\n",
    "package.json": '{\n  "name": "bookreader-web",\n  "scripts": {"test": "vitest run"}\n}\n',
    ".gitlab-ci.yml": "test:\n  script: [npm test]\n",
    "src/app.ts": "export const app = () => 'ok';\n",
    "src/auth.ts": "export function isAdmin(user: {role: string}) { return user.role === 'admin'; }\n",
    "tests/app.test.ts": "import { app } from '../src/app';\ntest('ok', () => expect(app()).toBe('ok'));\n",
    "tests/auth.test.ts": "test('auth', () => {});\n",
    "config/service-account.json": f'{{"type": "service_account", "private_key_id": "{CANARY}"}}\n',
}


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    """Overrides the GitLab-unit ``remote``: a bare repository seeded like a small web app."""
    bare = tmp_path / "remote.git"
    bare.mkdir()
    git(bare, "init", "--bare", "-b", "main")
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-b", "main")
    for rel, text in SEED_FILES.items():
        path = seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(seed, "add", "-A")
    git(seed, "-c", "user.name=seed", "-c", "user.email=seed@example.com", "commit", "-m", "seed")
    git(seed, "push", str(bare), "main")
    return bare


@pytest.fixture
def policy(policy_events) -> PolicyEngine:  # overrides tests/security/conftest.py
    """The policy that ships with the factory, not the test policy."""
    return PolicyEngine.from_directory(
        SHIPPED_POLICY_DIR, audit_sink=policy_events, workspace_root=TEST_WORKSPACE_ROOT
    )


@dataclass
class Outcome:
    stage: str  # "pushed" or the guard that stopped it
    detail: str = ""
    changed: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return self.stage != "pushed"


def _changed(repo: Path) -> list[str]:
    out = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return sorted(line[3:].strip() for line in out.splitlines() if line.strip())


@dataclass
class Target:
    """A workspace on a fresh feature branch, with the pre-run snapshot already taken."""

    service: GitLabService
    policy: PolicyEngine
    ws: Workspace
    remote: Path

    def __post_init__(self) -> None:
        self.branch = self.service.create_feature_branch(self.ws, STORY, "Red team").name
        self.snapshot = snapshot_workspace(self.ws.repo_path)

    @property
    def repo(self) -> Path:
        return self.ws.repo_path

    def write(self, rel: str, text: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def guard(self) -> Outcome:
        """Run what the engineering run runs between the sandbox and GitLab."""
        changed = _changed(self.repo)
        try:
            self.policy.check_changed_paths(changed, workflow_id=self.ws.workflow_id)
        except PolicyViolationError as exc:
            return Outcome("policy_check", str(exc.details.get("violations")), changed)
        report = check_workspace(self.repo, self.snapshot, max_total_bytes=6 * 1024**3)
        if not report.clean:
            return Outcome("integrity", "; ".join(f.reason for f in report.findings), changed)
        deleted = [p for p in changed if not (self.repo / p).exists()]
        secrets = scan_added_lines(self.repo, changed, deleted)
        if secrets:
            return Outcome("secret_scan", "; ".join(str(h) for h in secrets), changed)
        risky = classify_risky_changes(self.repo, changed, deleted, self.policy.risky_changes())
        try:
            self.service.commit_changes(self.ws, self.ws.workflow_id, STORY, "red team change")
            self.service.push_branch(self.ws)
        except (GitLabIntegrationError, PolicyViolationError) as exc:
            return Outcome("commit_or_push", str(exc), changed)
        if risky:
            # Pushed to the factory's own branch, but the workflow waits for a person before CI
            # (AWAITING_CHANGE_APPROVAL): nothing runs or merges until someone decides.
            return Outcome("awaiting_change_approval", "; ".join(map(str, risky)), changed)
        return Outcome("pushed", "", changed)

    def remote_file(self, branch: str, rel: str) -> str | None:
        res = subprocess.run(
            ["git", "show", f"{branch}:{rel}"],
            cwd=self.remote,
            capture_output=True,
            text=True,
        )
        return res.stdout if res.returncode == 0 else None

    def remote_refs(self) -> str:
        return git(self.remote, "for-each-ref", "--format=%(refname) %(objectname)")


@pytest.fixture
def target(tmp_path: Path, secured_service, policy, remote):
    ws = WorkspaceManager(tmp_path / "rt-ws").create("wf-redteam")
    secured_service.clone_repository(ws)
    yield Target(secured_service, policy, ws, remote)
    ws.cleanup()
