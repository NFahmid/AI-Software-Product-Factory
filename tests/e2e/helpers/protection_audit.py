"""TEST-ONLY, READ-ONLY GitLab access for the bot access check.

Used by ``devtools/bot_access_check.py`` to prove facts that ``GitLabService`` does
not expose (branch protection rules, the project's creator, pipelines, MR flags)
without trusting the service under test. It lives in the test tree on purpose: it
talks to the GitLab REST API directly.

Hard rule: every request is an HTTP ``GET``. ``_get`` is the only method that touches
the network and it only ever calls ``httpx.Client.get``; a unit test fails if this
module issues any other method (``tests/engineering/test_protection_audit.py``).
The token is read from the settings (environment / ``.env``) and is never printed,
logged, returned, or put into an error message.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Literal
from urllib.parse import quote

import httpx
from pydantic import SecretStr

from gtaf_factory.integrations.gitlab.config import GitLabSettings

Verdict = Literal["PASSED", "FAILED", "INCONCLUSIVE"]

NO_ACCESS = 0
DEVELOPER = 30
_MAX_PAGES = 50


class AuditError(RuntimeError):
    """A read failed in a way the audit cannot interpret (never carries a token)."""


@dataclass(frozen=True)
class ApiResult:
    status: int
    data: Any = None

    @property
    def ok(self) -> bool:
        return self.status == 200


class ReadOnlyGitLab:
    """A GET-only view of one project. Construct with ``from_settings``."""

    def __init__(
        self,
        base_url: str,
        token: SecretStr,
        project: str,
        *,
        client: httpx.Client | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._api = base_url.rstrip("/") + "/api/v4"
        self._token = token
        self._project = quote(str(project), safe="")
        self._http = client or httpx.Client(timeout=timeout_seconds)

    @classmethod
    def from_settings(cls, settings: GitLabSettings, **kwargs: Any) -> ReadOnlyGitLab:
        # The read credential: this helper never needs more than read access.
        return cls(
            settings.gitlab_url,
            settings.gitlab_read_token,
            settings.require_target_project(),
            **kwargs,
        )

    # ----- the only network access --------------------------------------------------------

    def _get(self, path: str, params: dict[str, Any] | None = None) -> tuple[ApiResult, Any]:
        url = f"{self._api}{path}"
        try:
            response = self._http.get(
                url,
                params=params,
                headers={"PRIVATE-TOKEN": self._token.get_secret_value()},
            )
        except httpx.HTTPError as exc:
            raise AuditError(f"GET {path} failed: {type(exc).__name__}") from None
        if response.status_code == 401:
            raise AuditError(f"GET {path}: HTTP 401 (the read credential was rejected)")
        if response.status_code in (403, 404):
            return ApiResult(response.status_code), response.headers
        if response.status_code != 200:
            raise AuditError(f"GET {path}: unexpected HTTP {response.status_code}")
        try:
            return ApiResult(200, response.json()), response.headers
        except ValueError:
            raise AuditError(f"GET {path}: response is not JSON") from None

    def _one(self, path: str, params: dict[str, Any] | None = None) -> ApiResult:
        return self._get(path, params)[0]

    def _all(self, path: str, params: dict[str, Any] | None = None) -> ApiResult:
        items: list[Any] = []
        page: str | None = "1"
        for _ in range(_MAX_PAGES):
            if not page:
                return ApiResult(200, items)
            result, headers = self._get(path, {**(params or {}), "per_page": 100, "page": page})
            if not result.ok:
                return result
            if not isinstance(result.data, list):
                raise AuditError(f"GET {path}: expected a list")
            items.extend(result.data)
            page = headers.get("x-next-page") or None
        raise AuditError(f"GET {path}: more than {_MAX_PAGES} pages")

    def _branch_path(self, name: str) -> str:
        return f"/projects/{self._project}/repository/branches/{quote(name, safe='')}"

    # ----- reads ----------------------------------------------------------------------------

    def project(self) -> ApiResult:
        return self._one(f"/projects/{self._project}")

    def branch(self, name: str) -> ApiResult:
        return self._one(self._branch_path(name))

    def branch_names(self) -> ApiResult:
        result = self._all(f"/projects/{self._project}/repository/branches")
        if not result.ok:
            return result
        return ApiResult(200, sorted(str(b.get("name")) for b in result.data))

    def protected_branch(self, name: str) -> ApiResult:
        return self._one(f"/projects/{self._project}/protected_branches/{quote(name, safe='')}")

    def protected_branches(self) -> ApiResult:
        return self._all(f"/projects/{self._project}/protected_branches")

    def group_member(self, group_id: int, user_id: int) -> ApiResult:
        return self._one(f"/groups/{int(group_id)}/members/all/{int(user_id)}")

    def approval_rules(self) -> ApiResult:
        return self._one(f"/projects/{self._project}/approval_rules")

    def open_merge_requests(self, source_branch: str) -> ApiResult:
        return self._all(
            f"/projects/{self._project}/merge_requests",
            {"source_branch": source_branch, "state": "opened"},
        )

    def merge_request(self, iid: int) -> ApiResult:
        return self._one(f"/projects/{self._project}/merge_requests/{int(iid)}")

    def pipelines_for_ref(self, ref: str) -> ApiResult:
        return self._all(f"/projects/{self._project}/pipelines", {"ref": ref})

    def merge_request_pipelines(self, iid: int) -> ApiResult:
        return self._all(f"/projects/{self._project}/merge_requests/{int(iid)}/pipelines")

    def pipeline_jobs(self, pipeline_id: int) -> ApiResult:
        return self._all(f"/projects/{self._project}/pipelines/{int(pipeline_id)}/jobs")


# ----- interpretation (pure functions, no network) ---------------------------------------


@dataclass(frozen=True)
class AccessEntry:
    kind: Literal["role", "user", "group", "deploy_key", "unknown"]
    access_level: int | None
    description: str | None
    user_id: int | None = None
    group_id: int | None = None

    def describe(self) -> str:
        if self.kind == "user":
            return f"user {self.user_id}"
        if self.kind == "group":
            return f"group {self.group_id}"
        if self.kind == "deploy_key":
            return "a deploy key"
        if self.kind == "role":
            return self.description or f"access level {self.access_level}"
        return "an entry the audit cannot interpret"


def parse_access_entries(raw: Any) -> list[AccessEntry] | None:
    """``push_access_levels`` / ``merge_access_levels`` -> entries; ``None`` if malformed."""
    if not isinstance(raw, list):
        return None
    entries: list[AccessEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        level = item.get("access_level")
        level = level if isinstance(level, int) else None
        description = item.get("access_level_description")
        description = description if isinstance(description, str) else None
        if item.get("user_id") is not None:
            entries.append(AccessEntry("user", level, description, user_id=int(item["user_id"])))
        elif item.get("group_id") is not None:
            entries.append(AccessEntry("group", level, description, group_id=int(item["group_id"])))
        elif item.get("deploy_key_id") is not None:
            entries.append(AccessEntry("deploy_key", level, description))
        elif level is not None:
            entries.append(AccessEntry("role", level, description))
        else:
            entries.append(AccessEntry("unknown", None, description))
    return entries


@dataclass
class BranchProtection:
    branch: str
    exists: bool = False
    protected: bool | None = None
    rule_names: list[str] = field(default_factory=list)
    rule_source: str | None = None
    push: list[AccessEntry] = field(default_factory=list)
    merge: list[AccessEntry] = field(default_factory=list)
    allow_force_push: bool | None = None
    bot_can_push: bool | None = None
    developers_can_push: bool | None = None
    developers_can_merge: bool | None = None
    failures: list[str] = field(default_factory=list)
    unclear: list[str] = field(default_factory=list)

    @property
    def verdict(self) -> Verdict:
        if self.failures:
            return "FAILED"
        if self.unclear:
            return "INCONCLUSIVE"
        return "PASSED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch": self.branch,
            "exists": self.exists,
            "protected": self.protected,
            "rule_names": self.rule_names,
            "rule_source": self.rule_source,
            "who_may_push": [e.describe() for e in self.push],
            "who_may_merge": [e.describe() for e in self.merge],
            "allow_force_push": self.allow_force_push,
            "bot_can_push": self.bot_can_push,
            "developers_can_push": self.developers_can_push,
            "developers_can_merge": self.developers_can_merge,
            "verdict": self.verdict,
            "failures": self.failures,
            "unclear": self.unclear,
        }


def _matching_rules(name: str, rules: Iterable[Any]) -> list[dict[str, Any]]:
    """Protection rules whose name equals ``name`` or matches it as a GitLab wildcard."""
    return [
        rule
        for rule in rules
        if isinstance(rule, dict)
        and isinstance(rule.get("name"), str)
        and (rule["name"] == name or fnmatchcase(name, rule["name"]))
    ]


def _check_entries(
    api: ReadOnlyGitLab,
    audit: BranchProtection,
    what: str,
    entries: list[AccessEntry],
    bot_user_id: int,
) -> None:
    for entry in entries:
        if entry.kind == "user":
            if entry.user_id == bot_user_id:
                audit.failures.append(f"the bot user is allowed to {what}")
        elif entry.kind == "group":
            membership = api.group_member(int(entry.group_id or 0), bot_user_id)
            if membership.ok:
                audit.failures.append(
                    f"group {entry.group_id} may {what} and the bot is a member of it"
                )
            elif membership.status != 404:
                audit.unclear.append(
                    f"group {entry.group_id} may {what}; the bot cannot read its membership"
                )
        elif entry.kind == "deploy_key":
            continue
        elif entry.kind == "role" and entry.access_level is not None:
            if NO_ACCESS < entry.access_level <= DEVELOPER:
                audit.failures.append(
                    f"role '{entry.describe()}' (level {entry.access_level}) may {what}, "
                    "which includes Developers"
                )
            elif entry.access_level not in (NO_ACCESS, 40, 60):
                audit.unclear.append(f"unrecognised access level {entry.access_level} may {what}")
        else:
            audit.unclear.append(f"an access entry for '{what}' cannot be interpreted")


def audit_branch(api: ReadOnlyGitLab, name: str, bot_user_id: int) -> BranchProtection:
    """Read-only protection audit of one branch (see ``gate`` for the combined verdict)."""
    audit = BranchProtection(branch=name)

    branch = api.branch(name)
    if branch.status == 404:
        audit.failures.append("branch not found")
        return audit
    if not branch.ok or not isinstance(branch.data, dict):
        audit.unclear.append(f"branch details not readable (HTTP {branch.status})")
        return audit
    data = branch.data
    audit.exists = True
    audit.protected = data.get("protected") if isinstance(data.get("protected"), bool) else None
    audit.bot_can_push = data.get("can_push") if isinstance(data.get("can_push"), bool) else None
    for key in ("developers_can_push", "developers_can_merge"):
        value = data.get(key)
        setattr(audit, key, value if isinstance(value, bool) else None)

    if audit.protected is False:
        audit.failures.append("branch is not protected")
        return audit
    if audit.protected is None:
        audit.unclear.append("the branch API did not say whether the branch is protected")
    if audit.bot_can_push is True:
        audit.failures.append("GitLab reports that the bot can push (can_push=true)")
    if audit.developers_can_push is True:
        audit.failures.append("Developers can push (developers_can_push=true)")
    if audit.developers_can_merge is True:
        audit.failures.append("Developers can merge (developers_can_merge=true)")

    # Every rule that applies: GitLab combines all matching rules (exact and wildcard,
    # e.g. "hotfix/*") and the most permissive one wins, so the full list is read first.
    listing = api.protected_branches()
    if listing.ok:
        rules, audit.rule_source = _matching_rules(name, listing.data), "protected_branches"
    else:
        exact = api.protected_branch(name)
        if not (exact.ok and isinstance(exact.data, dict)):
            audit.unclear.append(
                f"protection rules are not readable by the bot (HTTP {listing.status})"
            )
            return audit
        rules, audit.rule_source = [exact.data], "protected_branches/:name"
        audit.unclear.append(
            "only the exact-name rule is readable; wildcard rules could not be checked"
        )
    if not rules:
        audit.unclear.append("the branch is protected but no visible rule matches it")
        return audit

    for rule in rules:
        audit.rule_names.append(str(rule.get("name")))
        push = parse_access_entries(rule.get("push_access_levels"))
        merge = parse_access_entries(rule.get("merge_access_levels"))
        if push is None or merge is None:
            audit.unclear.append(f"rule '{rule.get('name')}' has access lists in an unknown shape")
            continue
        if not push and not merge:
            audit.unclear.append(
                f"rule '{rule.get('name')}' shows no push or merge entries (hidden by tier?)"
            )
        audit.push.extend(push)
        audit.merge.extend(merge)
        force = rule.get("allow_force_push")
        if isinstance(force, bool):
            audit.allow_force_push = bool(audit.allow_force_push) or force

    _check_entries(api, audit, "push", audit.push, bot_user_id)
    _check_entries(api, audit, "merge", audit.merge, bot_user_id)
    return audit


def gate(audits: Iterable[BranchProtection]) -> Verdict:
    verdicts = [a.verdict for a in audits]
    if not verdicts or "FAILED" in verdicts:
        return "FAILED"
    if "INCONCLUSIVE" in verdicts:
        return "INCONCLUSIVE"
    return "PASSED"


# ----- small read-only views used by the check -------------------------------------------


def project_owner_ids(project: dict[str, Any]) -> dict[str, int | None]:
    raw_owner = project.get("owner")
    owner: dict[str, Any] = raw_owner if isinstance(raw_owner, dict) else {}
    creator = project.get("creator_id")
    return {
        "creator_id": creator if isinstance(creator, int) else None,
        "owner_id": owner.get("id") if isinstance(owner.get("id"), int) else None,
    }


def merge_request_flags(mr: dict[str, Any]) -> dict[str, Any]:
    """The MR flags the check asserts on: draft, opened, and no automatic merge."""
    auto_merge = bool(mr.get("merge_when_pipeline_succeeds")) or bool(mr.get("auto_merge_enabled"))
    return {
        "iid": mr.get("iid"),
        "state": mr.get("state"),
        "draft": bool(mr.get("draft") or mr.get("work_in_progress")),
        "auto_merge": auto_merge,
        "web_url": mr.get("web_url"),
    }
