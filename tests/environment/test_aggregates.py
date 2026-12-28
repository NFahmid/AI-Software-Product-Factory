"""A parent build that lists a folder as a member already covers it.

The reported case: a Maven repository whose root pom lists eight modules and whose README gives
``mvn test`` for the root. Every module was asked about on its own and the Environment Agent, with
no module-level command to justify, answered "none".
"""

from __future__ import annotations

import json
from pathlib import Path

from gtaf_factory.agents.environment.aggregates import covered_by_parent, members_of
from gtaf_factory.agents.environment.material import folders_without_checks, tools_after_setup
from gtaf_factory.prompts.environment import CURRENT_PROMPT_VERSION, render_system_prompt
from gtaf_factory.schemas.repo_profile import CommandHint, ProfileFacts
from tests.environment.test_environment_agent import write

ROOT_POM = """<project><modules>
  <module>common</module>
  <!-- <module>retired</module> -->
  <module>services/auth</module>
</modules></project>"""


def root_test() -> CommandHint:
    return CommandHint(kind="test", command="mvn test", source="README.md", directory=".")


def facts(*manifests: str, tested: tuple[CommandHint, ...] = ()) -> ProfileFacts:
    return ProfileFacts(
        manifests=list(manifests),
        validation_commands=list(tested),
        ci_config=[],
        instruction_files=[],
    )


def test_maven_modules_are_read_without_the_commented_out_one(tmp_path: Path) -> None:
    write(tmp_path, {"pom.xml": ROOT_POM})

    assert members_of(tmp_path, ".") == ["common", "services/auth"]


def test_modules_of_a_tested_parent_are_not_asked_about(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "pom.xml": ROOT_POM,
            "common/pom.xml": "<project/>",
            "services/auth/pom.xml": "<project/>",
            "retired/pom.xml": "<project/>",
        },
    )
    f = facts(
        "pom.xml",
        "common/pom.xml",
        "services/auth/pom.xml",
        "retired/pom.xml",
        tested=(root_test(),),
    )

    # Without the checkout every manifest folder counts, as before.
    assert folders_without_checks(f) == ["common", "services/auth", "retired"]
    # With it, only the folder the parent does not list is left.
    assert folders_without_checks(f, tmp_path) == ["retired"]


def test_a_parent_without_a_test_command_does_not_cover_its_modules(tmp_path: Path) -> None:
    write(tmp_path, {"pom.xml": ROOT_POM, "common/pom.xml": "<project/>"})

    assert folders_without_checks(facts("common/pom.xml"), tmp_path) == ["common"]


def test_a_different_stack_in_a_sub_folder_is_still_asked_about(tmp_path: Path) -> None:
    write(
        tmp_path,
        {"pom.xml": ROOT_POM, "web/package.json": json.dumps({"name": "web"})},
    )

    assert folders_without_checks(
        facts("pom.xml", "web/package.json", tested=(root_test(),)), tmp_path
    ) == ["web"]


def test_npm_pnpm_gradle_and_cargo_members(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "package.json": json.dumps({"workspaces": ["packages/*"]}),
            "packages/a/package.json": "{}",
            "pnpm/pnpm-workspace.yaml": "packages:\n  - 'apps/*'\n",
            "pnpm/apps/x/package.json": "{}",
            "g/settings.gradle": "rootProject.name = 'g'\ninclude ':core', ':app:ui'\n",
            "c/Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n',
        },
    )

    assert covered_by_parent(tmp_path, "packages/a", {"."}) == "."
    assert covered_by_parent(tmp_path, "pnpm/apps/x", {"pnpm"}) == "pnpm"
    assert members_of(tmp_path, "g") == ["g/core", "g/app/ui"]
    assert covered_by_parent(tmp_path, "g/app/ui", {"g"}) == "g"
    assert members_of(tmp_path, "c") == ["c/crates/*"]


def test_build_tools_the_sandbox_lacks_are_named_for_the_agent() -> None:
    f = facts("pom.xml", "svc/pom.xml", "web/package.json")

    assert tools_after_setup(f, ["npm", "node", "python"]) == ["mvn"]
    assert tools_after_setup(f, ["npm", "mvn"]) == []


def test_the_current_prompt_tells_the_agent_what_maven_needs() -> None:
    prompt = render_system_prompt()

    assert CURRENT_PROMPT_VERSION == "environment/2"
    assert "tools_after_setup" in prompt
    assert "mvn -B test" in prompt
    assert "Testcontainers" in prompt
    assert render_system_prompt("environment/1") != prompt
