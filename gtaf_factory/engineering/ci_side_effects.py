"""Offline, read-only analysis of what a push or a Draft MR could trigger in a clone.

Reads ``.gitlab-ci.yml`` (plus local includes), MR templates and CODEOWNERS from a cloned
repository and answers, without executing anything: which CI jobs could run for (a) a
push to an ``ai-factory/...`` branch and (b) a merge request event, which of them look
like deploy/publish/release/environment jobs, and who CODEOWNERS would name.

The rule evaluator is deliberately conservative. Every condition is true, false or
unknown; anything it cannot decide (an unknown variable, an unreadable include, an
unparsable expression) counts as "the job may run". It never under-reports.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml

PUSH = "push"
MERGE_REQUEST = "merge_request"
EVENTS = (PUSH, MERGE_REQUEST)

# Tri-state: True, False, or UNKNOWN.
UNKNOWN: Any = type("Unknown", (), {"__repr__": lambda self: "UNKNOWN"})()
SET: Any = type("Set", (), {"__repr__": lambda self: "SET"})()  # set to an unknown value

RunState = Literal["yes", "maybe", "manual", "no"]

RESERVED_KEYS = frozenset(
    {
        "default",
        "include",
        "stages",
        "variables",
        "workflow",
        "image",
        "services",
        "cache",
        "before_script",
        "after_script",
        "types",
        "spec",
    }
)
DEPLOY_WORDS = re.compile(
    r"deploy|publish|release|rollout|promote|production|\bprod\b|staging|pages|upload|ship",
    re.IGNORECASE,
)
DEPLOY_SCRIPT = re.compile(
    r"deploy|publish|release|docker\s+push|helm\b|kubectl|terraform\s+apply|twine\s+upload"
    r"|npm\s+publish|firebase|vercel|netlify|\baws\s|gcloud|\baz\s|rsync|\bscp\b|\bssh\b",
    re.IGNORECASE,
)
CODEOWNERS_LOCATIONS = ("CODEOWNERS", ".gitlab/CODEOWNERS", "docs/CODEOWNERS")
MR_TEMPLATE_DIR = ".gitlab/merge_request_templates"
MAX_INCLUDED_FILES = 25


# ----- YAML loading (GitLab tags such as !reference must not break parsing) --------------


@dataclass(frozen=True)
class Reference:
    path: tuple[str, ...]


class _CiLoader(yaml.SafeLoader):
    pass


def _reference(loader: yaml.SafeLoader, node: yaml.Node) -> Reference:
    if isinstance(node, yaml.SequenceNode):
        return Reference(tuple(str(v) for v in loader.construct_sequence(node)))
    return Reference(())


def _unknown_tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
    return UNKNOWN


_CiLoader.add_constructor("!reference", _reference)
_CiLoader.add_multi_constructor("!", _unknown_tag)


def load_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_CiLoader)  # noqa: S506 - SafeLoader subclass


# ----- variable expressions (rules:if, only:variables) -----------------------------------

_TOKEN_RE = re.compile(
    r"\s*(?:(?P<var>\$\{?[A-Za-z_][A-Za-z0-9_]*\}?)|(?P<str>\"(?:[^\"\\]|\\.)*\"|'[^']*')"
    r"|(?P<regex>/(?:[^/\\]|\\.)*/[a-z]*)|(?P<op>==|!=|=~|!~|&&|\|\||\(|\))|(?P<null>null))"
)


def _tokenize(expr: str) -> list[tuple[str, str]] | None:
    tokens: list[tuple[str, str]] = []
    pos = 0
    expr = expr.strip()
    while pos < len(expr):
        match = _TOKEN_RE.match(expr, pos)
        if not match or match.end() == pos:
            return None
        kind = match.lastgroup or ""
        tokens.append((kind, match.group(kind)))
        pos = match.end()
    return tokens


def _not(value: Any) -> Any:
    return UNKNOWN if value is UNKNOWN else not value


def _and(a: Any, b: Any) -> Any:
    if a is False or b is False:
        return False
    if a is UNKNOWN or b is UNKNOWN:
        return UNKNOWN
    return True


def _or(a: Any, b: Any) -> Any:
    if a is True or b is True:
        return True
    if a is UNKNOWN or b is UNKNOWN:
        return UNKNOWN
    return False


class _Expr:
    def __init__(self, tokens: list[tuple[str, str]], context: dict[str, Any]) -> None:
        self.tokens = tokens
        self.pos = 0
        self.context = context

    def peek(self) -> tuple[str, str] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self) -> tuple[str, str]:
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def parse(self) -> Any:
        value = self.or_()
        if self.peek() is not None:
            raise ValueError("trailing tokens")
        return value

    def or_(self) -> Any:
        value = self.and_()
        while self.peek() == ("op", "||"):
            self.take()
            value = _or(value, self.and_())
        return value

    def and_(self) -> Any:
        value = self.compare()
        while self.peek() == ("op", "&&"):
            self.take()
            value = _and(value, self.compare())
        return value

    def compare(self) -> Any:
        token = self.peek()
        if token == ("op", "("):
            self.take()
            value = self.or_()
            if self.take() != ("op", ")"):
                raise ValueError("missing )")
            return value
        left = self.operand()
        nxt = self.peek()
        if nxt and nxt[0] == "op" and nxt[1] in ("==", "!=", "=~", "!~"):
            op = self.take()[1]
            right = self.operand()
            return self.apply(op, left, right)
        return self.truthy(left)

    def operand(self) -> Any:
        kind, text = self.take()
        if kind == "var":
            return self.context.get(text.strip("${}"), UNKNOWN)
        if kind == "str":
            return text[1:-1]
        if kind == "null":
            return None
        if kind == "regex":
            return ("regex", text)
        raise ValueError(f"unexpected token {text!r}")

    @staticmethod
    def truthy(value: Any) -> Any:
        if value is UNKNOWN:
            return UNKNOWN
        if value is SET:
            return True
        return bool(value)

    @staticmethod
    def apply(op: str, left: Any, right: Any) -> Any:
        if left is UNKNOWN or right is UNKNOWN or left is SET or right is SET:
            return UNKNOWN
        if op in ("==", "!="):
            equal = left == right
            return equal if op == "==" else not equal
        if not (isinstance(right, tuple) and right[0] == "regex"):
            return UNKNOWN
        body, _, flags = right[1][1:].rpartition("/")
        if left is None:
            matched = False
        else:
            try:
                matched = (
                    re.search(body, str(left), re.IGNORECASE if "i" in flags else 0) is not None
                )
            except re.error:
                return UNKNOWN
        return matched if op == "=~" else not matched


def evaluate(expr: Any, context: dict[str, Any]) -> Any:
    """Evaluate a GitLab CI variable expression; ``UNKNOWN`` when undecidable."""
    if not isinstance(expr, str):
        return UNKNOWN
    tokens = _tokenize(expr)
    if not tokens:
        return UNKNOWN
    try:
        return _Expr(tokens, context).parse()
    except (ValueError, IndexError):
        return UNKNOWN


def event_context(
    event: str, *, branch: str, base_branch: str, default_branch: str | None, project_path: str
) -> dict[str, Any]:
    common: dict[str, Any] = {
        "CI_COMMIT_REF_NAME": branch,
        "CI_DEFAULT_BRANCH": default_branch if default_branch else UNKNOWN,
        "CI_COMMIT_TAG": None,
        "CI_PROJECT_PATH": project_path,
        "CI_PIPELINE_TRIGGERED": None,
    }
    if event == PUSH:
        return {
            **common,
            "CI_PIPELINE_SOURCE": "push",
            "CI_COMMIT_BRANCH": branch,
            "CI_OPEN_MERGE_REQUESTS": None,  # the push happens before the MR exists
            "CI_MERGE_REQUEST_ID": None,
            "CI_MERGE_REQUEST_IID": None,
            "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": None,
            "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": None,
        }
    return {
        **common,
        "CI_PIPELINE_SOURCE": "merge_request_event",
        "CI_COMMIT_BRANCH": None,
        "CI_MERGE_REQUEST_ID": SET,
        "CI_MERGE_REQUEST_IID": SET,
        "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": branch,
        "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": base_branch,
        "CI_MERGE_REQUEST_DRAFT": "true",
        "CI_MERGE_REQUEST_LABELS": None,
    }


# ----- config loading with local includes and extends -------------------------------------


@dataclass
class CiConfig:
    data: dict[str, Any] = field(default_factory=dict)
    files_read: list[str] = field(default_factory=list)
    unresolved_includes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _include_entries(raw: Any) -> Iterator[Any]:
    if raw is None:
        return
    if isinstance(raw, list):
        yield from raw
    else:
        yield raw


def _resolve_local(repo: Path, pattern: str) -> list[Path]:
    rel = pattern.lstrip("/")
    if any(ch in rel for ch in "*?["):
        return sorted(p for p in repo.glob(rel) if p.is_file())
    candidate = repo / rel
    return [candidate] if candidate.is_file() else []


def load_ci_config(repo: Path, ci_path: str = ".gitlab-ci.yml") -> CiConfig:
    config = CiConfig()
    root = (repo / ci_path).resolve()
    if not root.is_file():
        return config
    pending: list[Path] = [root]
    loaded: list[dict[str, Any]] = []
    seen: set[Path] = set()
    while pending and len(seen) < MAX_INCLUDED_FILES:
        path = pending.pop(0)
        if path in seen:
            continue
        seen.add(path)
        rel = path.relative_to(repo.resolve()).as_posix()
        try:
            data = load_yaml(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
            config.errors.append(f"{rel}: {type(exc).__name__}")
            continue
        config.files_read.append(rel)
        if not isinstance(data, dict):
            config.errors.append(f"{rel}: top level is not a mapping")
            continue
        loaded.append(data)
        for entry in _include_entries(data.get("include")):
            local = entry if isinstance(entry, str) else None
            if isinstance(entry, dict):
                local = entry.get("local") if isinstance(entry.get("local"), str) else None
                if local is None:
                    kind = next((k for k in entry if k != "rules"), "unknown")
                    config.unresolved_includes.append(f"{kind}: {entry.get(kind)}")
                    continue
            if local is None or local.startswith(("http://", "https://")):
                config.unresolved_includes.append(f"remote: {entry}")
                continue
            found = _resolve_local(repo, local)
            if not found:
                config.unresolved_includes.append(f"local (not in clone): {local}")
            pending.extend(p.resolve() for p in found)
    if pending:
        config.errors.append(f"more than {MAX_INCLUDED_FILES} CI files; analysis incomplete")
    merged: dict[str, Any] = {}
    # Included files first, the root file last (it overrides what it includes).
    for data in [*loaded[1:], *loaded[:1]]:
        merged = _deep_merge(merged, {k: v for k, v in data.items() if k != "include"})
    config.data = merged
    return config


def _resolve_extends(name: str, data: dict[str, Any], stack: tuple[str, ...] = ()) -> Any:
    job = data.get(name)
    if not isinstance(job, dict) or name in stack:
        return job if isinstance(job, dict) else None
    parents = job.get("extends")
    parents = [parents] if isinstance(parents, str) else parents or []
    merged: dict[str, Any] = {}
    for parent in parents:
        resolved = _resolve_extends(str(parent), data, (*stack, name))
        if isinstance(resolved, dict):
            merged = _deep_merge(merged, resolved)
    return _deep_merge(merged, {k: v for k, v in job.items() if k != "extends"})


def _resolve_reference(ref: Reference, data: dict[str, Any]) -> Any:
    node: Any = data
    for part in ref.path:
        if not isinstance(node, dict) or part not in node:
            return UNKNOWN
        node = node[part]
    return node


def _expand_rules(rules: Any, data: dict[str, Any]) -> list[Any]:
    out: list[Any] = []
    for item in rules if isinstance(rules, list) else [UNKNOWN]:
        if isinstance(item, Reference):
            resolved = _resolve_reference(item, data)
            out.extend(resolved if isinstance(resolved, list) else [UNKNOWN])
        else:
            out.append(item)
    return out


# ----- rules / only / except -----------------------------------------------------------------


def _changes(spec: Any, event: str, new_file: str) -> Any:
    if event == PUSH:
        return True  # a push that creates a new branch makes every changes: clause true
    paths = spec.get("paths") if isinstance(spec, dict) else spec
    if not isinstance(paths, list):
        return UNKNOWN
    return any(isinstance(p, str) and fnmatch.fnmatch(new_file, p) for p in paths)


def _exists(spec: Any, repo: Path) -> Any:
    paths = spec.get("paths") if isinstance(spec, dict) else spec
    if not isinstance(paths, list):
        return UNKNOWN
    try:
        return any(isinstance(p, str) and any(repo.glob(p.lstrip("/"))) for p in paths)
    except (ValueError, OSError):
        return UNKNOWN


def _rule_condition(
    rule: dict[str, Any], event: str, ctx: dict[str, Any], repo: Path, new_file: str
) -> Any:
    value: Any = True
    if "if" in rule:
        value = _and(value, evaluate(rule["if"], ctx))
    if "changes" in rule:
        value = _and(value, _changes(rule["changes"], event, new_file))
    if "exists" in rule:
        value = _and(value, _exists(rule["exists"], repo))
    return value


def evaluate_rules(
    rules: list[Any], event: str, ctx: dict[str, Any], repo: Path, new_file: str, default_when: str
) -> tuple[RunState, str]:
    """GitLab rules: the first matching rule decides. Returns (state, when)."""
    possible: list[str] = []
    for rule in rules:
        if not isinstance(rule, dict):
            possible.append("on_success")  # unresolvable rule: assume it could match
            continue
        when = str(rule.get("when", default_when))
        cond = _rule_condition(rule, event, ctx, repo, new_file)
        if cond is False:
            continue
        if cond is True:
            if not possible:
                return (_state(when), when)
            runs = [w for w in [*possible, when] if w != "never"]
            return (("maybe" if runs else "no"), (runs[0] if runs else "never"))
        possible.append(when)
    runs = [w for w in possible if w != "never"]
    return (("maybe" if runs else "no"), (runs[0] if runs else "never"))


def _state(when: str) -> RunState:
    if when == "never":
        return "no"
    if when == "manual":
        return "manual"
    return "yes"


def _ref_matches(ref: Any, event: str, branch: str) -> Any:
    if not isinstance(ref, str):
        return UNKNOWN
    if ref == "merge_requests":
        return event == MERGE_REQUEST
    if ref in ("branches", "pushes"):
        return event == PUSH
    if ref in ("tags", "api", "web", "schedules", "triggers", "pipelines", "chat", "external"):
        return False
    if event == MERGE_REQUEST:
        return False  # plain branch names never select merge request pipelines
    if ref.startswith("/") and ref.rstrip("i").endswith("/"):
        return evaluate(f'"{branch}" =~ {ref}', {})
    return ref == branch


def _only_except(spec: Any, event: str, branch: str, ctx: dict[str, Any], new_file: str) -> Any:
    refs: Any
    extra: Any = True
    if isinstance(spec, list):
        refs = spec
    elif isinstance(spec, dict):
        refs = spec.get("refs")
        if "variables" in spec:
            exprs = spec["variables"] if isinstance(spec["variables"], list) else [UNKNOWN]
            result: Any = False
            for expr in exprs:
                result = _or(result, evaluate(expr, ctx))
            extra = _and(extra, result)
        if "changes" in spec:
            extra = _and(extra, _changes(spec["changes"], event, new_file))
        if "kubernetes" in spec:
            extra = _and(extra, UNKNOWN)
    else:
        return UNKNOWN
    if refs is None:
        return extra
    matched: Any = False
    for ref in refs if isinstance(refs, list) else [refs]:
        matched = _or(matched, _ref_matches(ref, event, branch))
    return _and(matched, extra)


def job_run_state(
    job: dict[str, Any],
    data: dict[str, Any],
    event: str,
    ctx: dict[str, Any],
    repo: Path,
    branch: str,
    new_file: str,
) -> RunState:
    when = str(job.get("when", "on_success"))
    if "rules" in job:
        state, _ = evaluate_rules(
            _expand_rules(job["rules"], data), event, ctx, repo, new_file, when
        )
        return state
    only = job.get("only", ["branches", "tags"])
    matched = _only_except(only, event, branch, ctx, new_file)
    if "except" in job:
        matched = _and(matched, _not(_only_except(job["except"], event, branch, ctx, new_file)))
    if matched is False:
        return "no"
    base = _state(when)
    if base == "no":
        return "no"
    return base if matched is True else "maybe"


def deploy_reasons(name: str, job: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    if "environment" in job:
        env = job["environment"]
        env_name = env.get("name") if isinstance(env, dict) else env
        reasons.append(f"uses environment '{env_name}'")
    if "trigger" in job:
        reasons.append("triggers another pipeline (contents not analysed)")
    if name == "pages" or "pages" in job:
        reasons.append("GitLab Pages job")
    if DEPLOY_WORDS.search(name):
        reasons.append(f"job name '{name}' looks deploy/release related")
    stage = job.get("stage")
    if isinstance(stage, str) and DEPLOY_WORDS.search(stage):
        reasons.append(f"stage '{stage}' looks deploy/release related")
    for key in ("script", "before_script", "after_script"):
        lines = job.get(key)
        for line in lines if isinstance(lines, list) else [lines]:
            hit = DEPLOY_SCRIPT.search(line) if isinstance(line, str) else None
            if hit:
                reasons.append(f"{key} line mentions '{hit.group(0)}'")
                break
    return reasons


# ----- CODEOWNERS and MR templates ------------------------------------------------------------


def _codeowners_match(pattern: str, path: str) -> bool:
    """Approximate gitignore-style matching as GitLab applies it to CODEOWNERS."""
    if pattern in ("*", "**", "/**"):
        return True
    anchored = pattern.startswith("/")
    pat = pattern.lstrip("/")
    if pat.endswith("/"):
        prefix = pat.rstrip("/")
        if anchored:
            return path.startswith(prefix + "/")
        return f"/{prefix}/" in f"/{path}" or path.startswith(prefix + "/")
    if "/" not in pat and not anchored:
        return any(fnmatch.fnmatch(part, pat) for part in PurePosixPath(path).parts)
    pat = pat.replace("**/", "*").replace("/**", "/*")
    return fnmatch.fnmatch(path, pat) or path.startswith(pat.rstrip("*").rstrip("/") + "/")


def codeowners_for(repo: Path, new_file: str) -> dict[str, Any]:
    for location in CODEOWNERS_LOCATIONS:
        path = repo / location
        if not path.is_file():
            continue
        sections: dict[str, list[str]] = {}
        section = "(default)"
        default_owners: list[str] = []
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            header = re.match(r"^\^?\[([^\]]+)\](?:\[\d+\])?\s*(.*)$", line)
            if header:
                section = header.group(1)
                default_owners = header.group(2).split()
                continue
            parts = line.split()
            owners = parts[1:] or default_owners
            if _codeowners_match(parts[0], new_file):
                sections[section] = owners  # the last match in a section wins
        return {
            "file": location,
            "owners_for_new_file": sections,
            "note": "pattern matching is approximate (gitignore-style)",
        }
    return {"file": None, "owners_for_new_file": {}, "note": "no CODEOWNERS file found"}


def merge_request_templates(repo: Path) -> list[str]:
    directory = repo / MR_TEMPLATE_DIR
    if not directory.is_dir():
        return []
    return sorted(p.name for p in directory.iterdir() if p.is_file())


# ----- top-level analysis -----------------------------------------------------------------------


@dataclass
class CiFindings:
    ci_config_path: str
    ci_file_present: bool
    files_read: list[str]
    unresolved_includes: list[str]
    errors: list[str]
    workflow: dict[str, RunState]
    jobs: list[dict[str, Any]]
    merge_request_templates: list[str]
    codeowners: dict[str, Any]
    requires_explicit_decision: bool
    decision_reasons: list[str]
    notes: list[str]

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def analyse(
    repo: Path,
    *,
    branch: str,
    base_branch: str,
    default_branch: str | None,
    project_path: str,
    new_file: str,
    ci_config_path: str | None = None,
    auto_devops_enabled: bool | None = None,
) -> CiFindings:
    reasons: list[str] = []
    notes = [
        "The commit subject carries [skip ci], which normally stops the push pipeline; "
        "this analysis does not rely on it.",
    ]
    ci_path = ci_config_path or ".gitlab-ci.yml"
    if ci_config_path and (
        "@" in ci_config_path or ci_config_path.startswith(("http://", "https://"))
    ):
        reasons.append(f"CI configuration lives outside this repository ({ci_config_path})")
        config = CiConfig()
    else:
        config = load_ci_config(repo, ci_path)
    present = bool(config.files_read)

    if not present and not ci_config_path:
        if auto_devops_enabled is None:
            reasons.append("no .gitlab-ci.yml, and the bot cannot see whether Auto DevOps is on")
        elif auto_devops_enabled:
            reasons.append("no .gitlab-ci.yml but Auto DevOps is enabled (it can deploy)")
    for include in config.unresolved_includes:
        reasons.append(f"CI include cannot be read from the clone: {include}")
    for error in config.errors:
        reasons.append(f"CI file could not be fully analysed: {error}")

    data = config.data
    contexts = {
        event: event_context(
            event,
            branch=branch,
            base_branch=base_branch,
            default_branch=default_branch,
            project_path=project_path,
        )
        for event in EVENTS
    }
    workflow: dict[str, RunState] = {}
    wf = data.get("workflow")
    for event in EVENTS:
        if isinstance(wf, dict) and "rules" in wf:
            state, _ = evaluate_rules(
                _expand_rules(wf["rules"], data), event, contexts[event], repo, new_file, "always"
            )
            workflow[event] = "maybe" if state == "manual" else state
        else:
            workflow[event] = "yes"

    jobs: list[dict[str, Any]] = []
    for name in data:
        if name in RESERVED_KEYS or name.startswith(".") or not isinstance(data[name], dict):
            continue
        job = _resolve_extends(name, data) or {}
        events: dict[str, RunState] = {}
        for event in EVENTS:
            if workflow[event] == "no":
                events[event] = "no"
                continue
            state = job_run_state(job, data, event, contexts[event], repo, branch, new_file)
            if workflow[event] == "maybe" and state == "yes":
                state = "maybe"
            events[event] = state
        found = deploy_reasons(name, job)
        jobs.append(
            {
                "name": name,
                "stage": job.get("stage", "test"),
                "push": events[PUSH],
                "merge_request": events[MERGE_REQUEST],
                "deploy_like": bool(found),
                "deploy_reasons": found,
            }
        )
        if found and any(events[e] != "no" for e in EVENTS):
            runs = ", ".join(f"{e}={events[e]}" for e in EVENTS if events[e] != "no")
            reasons.append(f"deploy-like job '{name}' could run ({runs}): {'; '.join(found)}")

    if present and not any(j["merge_request"] != "no" for j in jobs):
        notes.append("No job is configured to run in merge request pipelines.")
    return CiFindings(
        ci_config_path=ci_path,
        ci_file_present=present,
        files_read=config.files_read,
        unresolved_includes=config.unresolved_includes,
        errors=config.errors,
        workflow=workflow,
        jobs=jobs,
        merge_request_templates=merge_request_templates(repo),
        codeowners=codeowners_for(repo, new_file),
        requires_explicit_decision=bool(reasons),
        decision_reasons=reasons,
        notes=notes,
    )
