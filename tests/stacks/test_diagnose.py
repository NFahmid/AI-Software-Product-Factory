"""A failed stack check is classified by its cause, not by the noise around it, and the model is
told what the usual fix is.

The reported case: Maven printed a jansi native-library warning on stderr (the console library
cannot load from a noexec /tmp, Maven carries on) and the real error, a dependency download that
failed because Maven ignores HTTP_PROXY, on stdout. The check was classified EXEC_DENIED, the model
saw only the warning, and both automatic revisions went into the wrong fix.
"""

from __future__ import annotations

from gtaf_factory.orchestrator.stacks.onboarding import revision_for
from gtaf_factory.orchestrator.stacks.verify import (
    COMMAND_FAILED,
    EXEC_DENIED,
    NETWORK_REFUSED,
    _detail,
    classify,
    clean_output,
)
from gtaf_factory.stacks.diagnose import advise, failures_text
from gtaf_factory.validation_engine.models import CheckResult, CheckStatus

JANSI = (
    "Failed to load native library:jansi-2.4.1-64c005a03387eab5-libjansi.so. The native library "
    "file at /tmp/jansi-2.4.1-64c005a03387eab5-libjansi.so is not executable, make sure that the "
    "directory is mounted on a partition without the noexec flag, or set the jansi.tmpdir "
    "system property to point to a proper location.  osinfo: Linux/x86_64\n"
    "java.lang.UnsatisfiedLinkError: /tmp/jansi-2.4.1-64c005a03387eab5-libjansi.so: failed to map "
    "segment from shared object\n"
    "\tat java.base/jdk.internal.loader.NativeLibraries.load(Native Method)\n"
)
MAVEN_ERROR = (
    "[INFO] BUILD FAILURE\n"
    "[ERROR] No plugin found for prefix 'dependency' in the current project and in the plugin "
    "groups [org.apache.maven.plugins] available from the repositories [central]\n"
    "Caused by: java.net.UnknownHostException: repo.maven.apache.org: Temporary failure in name "
    "resolution\n"
)


def failed(stdout: str = "", stderr: str = "", **kw: object) -> CheckResult:
    return CheckResult(
        name="root-install",
        command="mvn -B dependency:resolve",
        required=True,
        timeout_seconds=60,
        status=CheckStatus.FAILED,
        exit_code=1,
        stdout=stdout,
        stderr=stderr,
        **kw,  # type: ignore[arg-type]
    )


def test_the_jansi_warning_is_not_mistaken_for_the_cause() -> None:
    result = failed(stdout=MAVEN_ERROR, stderr=JANSI)

    assert classify(result) == NETWORK_REFUSED


def test_a_check_with_only_the_jansi_warning_is_not_an_exec_failure() -> None:
    assert classify(failed(stderr=JANSI)) == COMMAND_FAILED


def test_a_real_noexec_failure_is_still_one() -> None:
    result = failed(stderr="fork/exec /tmp/go-build123/b001/app.test: permission denied")

    assert classify(result) == EXEC_DENIED


def test_the_detail_shows_the_error_on_stdout_not_only_the_warning_on_stderr() -> None:
    detail = _detail(failed(stdout=MAVEN_ERROR, stderr=JANSI))

    assert "No plugin found for prefix" in detail
    assert "UnknownHostException" in detail
    assert "jansi" not in detail


def test_the_noise_lines_are_removed_and_the_rest_kept() -> None:
    text = "Picked up JAVA_TOOL_OPTIONS: -Dx=1\n[ERROR] boom\n" + JANSI

    assert clean_output(text) == "[ERROR] boom"


def test_maven_download_failures_are_network_failures() -> None:
    for text in (
        "Could not transfer artifact org.x:y:pom:1 from/to central",
        "Non-resolvable parent POM for a:b:1",
        "Could not resolve dependencies for project a:b:jar:1",
        "Connect to ai-factory-preview-proxy:0 failed: Connection refused",
    ):
        assert classify(failed(stdout=text)) == NETWORK_REFUSED


def test_a_java_install_failure_explains_the_proxy_and_the_transport() -> None:
    advice = " ".join(
        advise(NETWORK_REFUSED, "mvn -B dependency:resolve", "", ["mvn"], kind="install")
    )

    assert "do not read HTTP_PROXY" in advice
    assert "maven.resolver.transport=wagon" in advice
    assert "do not set JAVA_TOOL_OPTIONS" in advice
    assert "repo.maven.apache.org" in advice


def test_an_offline_check_that_misses_a_plugin_is_told_what_the_install_must_fetch() -> None:
    advice = " ".join(advise(NETWORK_REFUSED, "mvn -B test", "", ["mvn"], kind="check"))

    assert "mvn -B -ntp test -Dmaven.test.failure.ignore=true" in advice
    assert "dependency:go-offline" in advice
    assert "NoSuchTest" in advice  # named as the approach that does not work


def test_a_noexec_failure_points_at_workspace() -> None:
    advice = " ".join(advise(EXEC_DENIED, "go test ./...", "", ["go"]))

    assert "/workspace" in advice and "noexec" in advice


def test_the_failures_text_leaves_out_the_repositorys_own_failing_tests() -> None:
    verification = {
        "checks": [
            {
                "name": "root-install",
                "command": "mvn -B x",
                "outcome": NETWORK_REFUSED,
                "detail": "Could not transfer artifact",
            },
            {
                "name": "root-test",
                "command": "mvn -B test",
                "outcome": COMMAND_FAILED,
                "detail": "Tests run: 3, Failures: 1",
            },
            {"name": "smoke", "command": "mvn --version", "outcome": "ok", "detail": ""},
        ]
    }

    text = failures_text(verification, ["mvn"])

    assert "mvn -B x" in text and "Could not transfer artifact" in text
    assert "Failures: 1" not in text
    assert "mvn --version" not in text


class _Row:
    def __init__(self, files, verification, error=None):  # type: ignore[no-untyped-def]
        self.files = files
        self.verification = verification
        self.error_message = error


def test_the_revision_carries_the_output_the_advice_and_the_earlier_attempts() -> None:
    files = {"toolchains/java-maven.yaml": "name: java-maven\ntools: [mvn, java]\n"}
    now = _Row(
        files,
        {
            "summary": "a repository command cannot run in the image",
            "checks": [
                {
                    "name": "root-install",
                    "command": "mvn -B dependency:resolve",
                    "outcome": NETWORK_REFUSED,
                    "detail": "UnknownHostException",
                }
            ],
        },
    )
    before = _Row(files, {"summary": "jansi flag tried, still failing"})

    revision = revision_for(now, [before])  # type: ignore[arg-type]

    assert "UnknownHostException" in revision.feedback
    assert "maven.resolver.transport=wagon" in revision.feedback
    assert "attempt 1: jansi flag tried, still failing" in revision.feedback
    assert "is not the cause" in revision.feedback
    assert "java-maven" in revision.previous
