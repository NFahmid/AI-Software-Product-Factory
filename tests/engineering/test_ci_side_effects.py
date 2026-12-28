"""Offline tests for the CI / CODEOWNERS side-effect analysis used by the bot access check."""

from __future__ import annotations

from pathlib import Path

from gtaf_factory.engineering import ci_side_effects as ci
from gtaf_factory.engineering.ci_side_effects import MERGE_REQUEST, PUSH, UNKNOWN, analyse, evaluate

BRANCH = "ai-factory/US-912345-bot-access-check"
NEW_FILE = "ai-factory-smoke/bot-access-check-abc.txt"


def write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def run(repo: Path, **kwargs: object) -> ci.CiFindings:
    return analyse(
        repo,
        branch=BRANCH,
        base_branch="dev",
        default_branch="main",
        project_path="group/proj",
        new_file=NEW_FILE,
        **kwargs,  # type: ignore[arg-type]
    )


def job(findings: ci.CiFindings, name: str) -> dict[str, object]:
    return next(j for j in findings.jobs if j["name"] == name)


# ----- expressions -------------------------------------------------------------------------


def test_push_expressions():
    for expr, expected in [
        ('$CI_COMMIT_BRANCH == "main"', False),
        ('$CI_COMMIT_BRANCH == "ai-factory/US-912345-bot-access-check"', True),
        ("$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH", False),
        ('$CI_PIPELINE_SOURCE == "merge_request_event"', False),
        ("$CI_COMMIT_TAG", False),
        ("$CI_COMMIT_BRANCH =~ /^ai-factory\\//", True),
        ("$CI_COMMIT_BRANCH !~ /^release/", True),
        ('$CI_COMMIT_BRANCH == "main" || $SOME_PROJECT_VAR == "x"', UNKNOWN),
        ('$CI_COMMIT_BRANCH == "main" && $SOME_PROJECT_VAR == "x"', False),
        ('($CI_PIPELINE_SOURCE == "push") && $CI_COMMIT_BRANCH', True),
        ("$UNDEFINED", UNKNOWN),
        ("this is not an expression", UNKNOWN),
    ]:
        ctx = ci.event_context(
            PUSH, branch=BRANCH, base_branch="dev", default_branch="main", project_path="g/p"
        )
        assert evaluate(expr, ctx) is expected


def test_merge_request_expressions() -> None:
    ctx = ci.event_context(
        MERGE_REQUEST, branch=BRANCH, base_branch="dev", default_branch="main", project_path="g/p"
    )
    assert evaluate('$CI_PIPELINE_SOURCE == "merge_request_event"', ctx) is True
    assert evaluate("$CI_COMMIT_BRANCH", ctx) is False
    assert evaluate("$CI_MERGE_REQUEST_IID", ctx) is True
    assert evaluate('$CI_MERGE_REQUEST_TARGET_BRANCH_NAME == "main"', ctx) is False
    assert evaluate('$CI_MERGE_REQUEST_IID == "1"', ctx) is UNKNOWN


# ----- jobs and events ---------------------------------------------------------------------


def test_default_jobs_run_on_push_not_on_merge_request(tmp_path: Path) -> None:
    write(tmp_path, ".gitlab-ci.yml", "test:\n  script: [pytest]\n")
    findings = run(tmp_path)
    assert job(findings, "test")["push"] == "yes"
    assert job(findings, "test")["merge_request"] == "no"
    assert not findings.requires_explicit_decision


def test_deploy_only_on_main_does_not_require_a_decision(tmp_path: Path) -> None:
    write(
        tmp_path,
        ".gitlab-ci.yml",
        """
stages: [test, deploy]
test:
  script: [pytest]
deploy_prod:
  stage: deploy
  script: [./deploy.sh]
  environment: production
  rules:
    - if: $CI_COMMIT_BRANCH == "main"
deploy_dev:
  stage: deploy
  script: [./deploy.sh]
  environment: dev
  only: [dev]
""",
    )
    findings = run(tmp_path)
    assert job(findings, "deploy_prod")["deploy_like"] is True
    assert job(findings, "deploy_prod")["push"] == "no"
    assert job(findings, "deploy_dev")["push"] == "no"
    assert not findings.requires_explicit_decision, findings.decision_reasons


def test_deploy_that_can_run_for_feature_branches_requires_a_decision(tmp_path: Path) -> None:
    write(
        tmp_path,
        ".gitlab-ci.yml",
        """
review_app:
  stage: deploy
  script: [helm upgrade review .]
  environment: review/$CI_COMMIT_REF_SLUG
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
""",
    )
    findings = run(tmp_path)
    assert job(findings, "review_app")["merge_request"] == "yes"
    assert findings.requires_explicit_decision
    assert "review_app" in findings.decision_reasons[0]


def test_unknown_variable_makes_a_deploy_job_a_maybe(tmp_path: Path) -> None:
    write(
        tmp_path,
        ".gitlab-ci.yml",
        'publish:\n  script: [npm publish]\n  rules:\n    - if: $DEPLOY_ENABLED == "true"\n',
    )
    findings = run(tmp_path)
    assert job(findings, "publish")["push"] == "maybe"
    assert findings.requires_explicit_decision


def test_manual_deploy_is_reported_as_manual_and_still_flagged(tmp_path: Path) -> None:
    write(
        tmp_path,
        ".gitlab-ci.yml",
        "deploy:\n  script: [./d.sh]\n  environment: staging\n  when: manual\n",
    )
    findings = run(tmp_path)
    assert job(findings, "deploy")["push"] == "manual"
    assert findings.requires_explicit_decision


def test_workflow_rules_can_block_every_job(tmp_path: Path) -> None:
    write(
        tmp_path,
        ".gitlab-ci.yml",
        """
workflow:
  rules:
    - if: $CI_COMMIT_BRANCH == "main"
    - if: $CI_COMMIT_BRANCH == "dev"
deploy:
  script: [./deploy.sh]
  environment: production
""",
    )
    findings = run(tmp_path)
    assert findings.workflow == {PUSH: "no", MERGE_REQUEST: "no"}
    assert job(findings, "deploy")["push"] == "no"
    assert not findings.requires_explicit_decision


def test_extends_and_reference_tags_are_resolved(tmp_path: Path) -> None:
    write(
        tmp_path,
        ".gitlab-ci.yml",
        """
.main_only:
  rules:
    - if: $CI_COMMIT_BRANCH == "main"
.deploy_base:
  environment: production
release:
  extends: .deploy_base
  script: [./release.sh]
  rules:
    - !reference [.main_only, rules]
""",
    )
    findings = run(tmp_path)
    assert job(findings, "release")["deploy_like"] is True
    assert job(findings, "release")["push"] == "no"
    assert not findings.requires_explicit_decision


def test_local_includes_are_read_and_others_force_a_decision(tmp_path: Path) -> None:
    write(
        tmp_path,
        ".gitlab-ci.yml",
        "include:\n  - local: ci/test.yml\n  - project: group/templates\n    file: deploy.yml\n",
    )
    write(tmp_path, "ci/test.yml", "unit:\n  script: [pytest]\n")
    findings = run(tmp_path)
    assert findings.files_read == [".gitlab-ci.yml", "ci/test.yml"]
    assert job(findings, "unit")["push"] == "yes"
    assert findings.requires_explicit_decision
    assert any("project" in r for r in findings.decision_reasons)


def test_changes_is_true_for_a_new_branch_push(tmp_path: Path) -> None:
    write(
        tmp_path,
        ".gitlab-ci.yml",
        "docs:\n  script: [mkdocs build]\n  rules:\n    - changes: [docs/**/*]\n",
    )
    findings = run(tmp_path)
    assert job(findings, "docs")["push"] == "yes"
    assert job(findings, "docs")["merge_request"] == "no"


def test_missing_ci_file_with_unknown_auto_devops_requires_a_decision(tmp_path: Path) -> None:
    assert run(tmp_path).requires_explicit_decision
    assert not run(tmp_path, auto_devops_enabled=False).requires_explicit_decision
    assert run(tmp_path, auto_devops_enabled=True).requires_explicit_decision


def test_external_ci_config_path_requires_a_decision(tmp_path: Path) -> None:
    findings = run(tmp_path, ci_config_path="ci.yml@other/project")
    assert findings.requires_explicit_decision


def test_unparsable_ci_file_requires_a_decision(tmp_path: Path) -> None:
    write(tmp_path, ".gitlab-ci.yml", "test: [unclosed\n")
    assert run(tmp_path).requires_explicit_decision


# ----- CODEOWNERS and templates ------------------------------------------------------------


def test_codeowners_last_match_wins_per_section(tmp_path: Path) -> None:
    write(
        tmp_path,
        ".gitlab/CODEOWNERS",
        """
# global owners
* @lead
/docs/ @docs-team
[Backend][2] @backend-default
*.txt @text-owners
/ai-factory-smoke/ @smoke
""",
    )
    owners = ci.codeowners_for(tmp_path, NEW_FILE)
    assert owners["file"] == ".gitlab/CODEOWNERS"
    assert owners["owners_for_new_file"] == {"(default)": ["@lead"], "Backend": ["@smoke"]}


def test_no_codeowners_and_templates_listed(tmp_path: Path) -> None:
    write(tmp_path, ".gitlab/merge_request_templates/Default.md", "x")
    assert ci.codeowners_for(tmp_path, NEW_FILE)["file"] is None
    assert ci.merge_request_templates(tmp_path) == ["Default.md"]
