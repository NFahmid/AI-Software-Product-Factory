"""Phase 4 of the stack compatibility plan: Kotlin / Android and Gradle backends. Fixture
repositories under ``tmp_path``; nothing is executed and no image is built."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gtaf_factory.agents.stack import detect_stack
from gtaf_factory.stacks import get_registry
from gtaf_factory.stacks.plan import build_plan
from gtaf_factory.stacks.render import render_dockerfile
from gtaf_factory.stacks.spec import BundleSpec


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def plan_of(root: Path):
    return build_plan(detect_stack(root), get_registry())


WRAPPER = "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.7-bin.zip\n"
ANDROID_APP = """\
plugins { id("com.android.application"); id("org.jetbrains.kotlin.android") }
android {
    namespace = "com.acme.app"
    compileSdk = 34
    defaultConfig { applicationId = "com.acme.app"; minSdk = 24 }
    kotlinOptions { jvmTarget = "17" }
}
"""


def android(root: Path, extra: dict[str, str] | None = None) -> Path:
    return write(
        root,
        {
            "settings.gradle.kts": 'rootProject.name = "app"\ninclude(":app")\n',
            "build.gradle.kts": "// root\n",
            "gradle/wrapper/gradle-wrapper.properties": WRAPPER,
            "gradlew": "#!/bin/sh\n",
            "app/build.gradle.kts": ANDROID_APP,
            "app/src/test/java/A.kt": "class A\n",
            **(extra or {}),
        },
    )


def test_an_android_app_gets_gradle_the_sdk_and_the_versions_it_names(tmp_path: Path) -> None:
    plan = plan_of(android(tmp_path))
    assert {"java-gradle", "java-gradle-android"} <= set(plan.toolchains)
    assert plan.versions["gradle"] == "8.7"  # the wrapper's version, exact
    assert plan.versions["android-platform"] == "34"  # compileSdk is exact, never a floor
    app = next(c for c in plan.components if c.path == ".")
    assert app.language == "kotlin" and app.framework == "android"
    steps = [(s.command, s.tolerant) for c in plan.components for s in c.install]
    assert steps[0] == ("gradle assembleDebug --continue", True)
    assert ("gradle test --continue", True) in steps


def test_the_wrapper_script_is_replaced_by_the_images_gradle_with_no_network() -> None:
    registry = get_registry()
    assert registry.offline("./gradlew testDebugUnitTest") == "gradle --offline testDebugUnitTest"
    assert registry.offline("gradlew test") == "gradle --offline test"
    assert registry.offline("gradle --offline test") == "gradle --offline test"
    assert registry.offline("pytest") == "pytest"


def test_the_checks_are_android_checks_and_instrumented_tests_are_left_out(tmp_path: Path) -> None:
    app = next(c for c in detect_stack(android(tmp_path)).components if c.path == ".")
    assert app.test_command == "./gradlew testDebugUnitTest"
    assert app.lint_command == "./gradlew lintDebug"
    assert app.typecheck_command == "./gradlew assembleDebug"
    assert "connectedAndroidTest" not in json.dumps(app.model_dump())


def test_flavours_run_every_variants_unit_tests(tmp_path: Path) -> None:
    flavoured = (
        ANDROID_APP + 'android { flavorDimensions += "t"; productFlavors { create("dev") {} } }\n'
    )
    android(tmp_path, {"app/build.gradle.kts": flavoured})
    app = next(c for c in detect_stack(tmp_path).components if c.path == ".")
    assert app.test_command == "./gradlew test"


def test_a_missing_google_services_file_is_reported(tmp_path: Path) -> None:
    gs = ANDROID_APP.replace("plugins {", 'plugins { id("com.google.gms.google-services");')
    manifest = detect_stack(android(tmp_path / "a", {"app/build.gradle.kts": gs}))
    assert any("google-services.json" in w for w in manifest.warnings)
    with_file = detect_stack(
        android(tmp_path / "b", {"app/build.gradle.kts": gs, "app/google-services.json": "{}"})
    )
    assert not any("google-services.json" in w for w in with_file.warnings)


def test_android_builds_ask_for_more_than_the_standard_limits(tmp_path: Path) -> None:
    plan = plan_of(android(tmp_path))
    steps = [s for c in plan.components for s in (*c.install, *c.checks)]
    assert steps
    assert all(s.memory == "6g" and s.pids == 2048 and s.cpus == 4 for s in steps)


def test_the_policy_ceilings_allow_it_and_nothing_more() -> None:
    from gtaf_factory.sandbox.command_builder import resolve_limits
    from gtaf_factory.sandbox.errors import SandboxError
    from gtaf_factory.sandbox.models import SandboxSpec
    from gtaf_factory.sandbox.policies import SandboxPolicy

    policy = SandboxPolicy(memory_ceiling="6g", pids_ceiling=2048, cpus_ceiling=4)

    def spec(**limits) -> SandboxSpec:
        return SandboxSpec(
            workflow_id="w", run_id="r", workspace_path=Path("."), command=["gradle"], **limits
        )

    applied = resolve_limits(spec(memory="6g", cpus=4, pids=2048), policy)
    assert (applied.memory, applied.cpus, applied.pids) == ("6g", 4, 2048)
    for override in ({"memory": "8g"}, {"pids": 4096}, {"cpus": 8}):
        with pytest.raises(SandboxError):
            resolve_limits(spec(**override), policy)
    assert resolve_limits(spec(), policy).pids == 256  # nothing gets more unless it asks


def test_the_shipped_policy_has_the_android_ceilings() -> None:
    from gtaf_factory.policy_engine.engine import PolicyEngine

    baseline = PolicyEngine.from_directory().sandbox_baseline()
    assert baseline.memory == "2g" and baseline.pids == 256
    assert (baseline.memory_ceiling, baseline.pids_ceiling) == ("6g", 2048)


def test_the_sdk_layer_follows_the_jdk_layer(tmp_path: Path) -> None:
    plan = plan_of(android(tmp_path))
    registry = get_registry()
    bundle = BundleSpec(
        id=plan.bundle_id,
        image=plan.image,
        toolchains=list(plan.toolchains),
        dockerfile="bundles/x/Dockerfile",
        source="rendered",
        versions=dict(plan.versions),
    )
    text = render_dockerfile(
        bundle, [registry.toolchains[n] for n in plan.toolchains], registry.default_image()
    )
    assert text.index("gradle --version") < text.index("sdkmanager --sdk_root")
    assert "COPY --from=gradle:8.7-jdk17 /opt/java/openjdk" in text
    assert "platforms;android-34" in text and "build-tools;34.0.0" in text
    assert "GRADLE_USER_HOME" in text


def test_a_ktor_backend_gets_gradle_without_the_sdk(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "settings.gradle.kts": 'rootProject.name = "api"\n',
            "build.gradle.kts": (
                'plugins { kotlin("jvm"); id("io.ktor.plugin") }\nkotlin { jvmToolchain(21) }\n'
            ),
            "src/test/kotlin/A.kt": "class A\n",
        },
    )
    plan = plan_of(tmp_path)
    assert plan.toolchains == ("java-gradle",)
    assert plan.versions == {"java": "21"}
    assert plan.components[0].install[0].command == "gradle test --continue"


def test_local_properties_is_never_part_of_a_change() -> None:
    from gtaf_factory.engineering.workspace_digest import is_junk

    assert is_junk("local.properties")
    # build/ is junk only at the root of a Gradle project, never elsewhere
    assert is_junk("build/x.apk", root_junk=("build",)) and not is_junk("build/x.apk")
