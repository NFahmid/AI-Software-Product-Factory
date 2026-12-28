"""Stack Agent system prompt, version 2.

Version 1 described the rules a draft is refused for. The first Java stack showed what it left
out: the draft passed every rule and still failed in the sandbox, twice, because the model did not
know how the sandbox actually runs a command or how Maven behaves in it. Version 2 adds, to
version 1 unchanged:

* **the sandbox at run time**, as facts (which folders are writable and executable, where the
  network is, what the install step is for), so a draft is designed for it and not discovered
  against it;
* **what the install step must achieve**: the checks that follow run offline, so it must leave
  behind everything they use, build plugins and the test runner included;
* **the JVM, from a tested recipe**: the settings below were run in a container started with the
  sandbox's own flags (read-only root, noexec scratch folders, an internal network whose only exit
  is the install proxy) until Maven resolved, compiled and tested a project offline;
* **how to revise**: read the evidence, ignore warnings that do not stop a command, change one
  cause at a time, and do not repeat what an earlier attempt already tried.

Built from version 1 by exact insertion (the anchor is asserted).
"""

from __future__ import annotations

from typing import Final

from gtaf_factory.prompts.stack import v1

PROMPT_VERSION: Final = "stack/2"

_ANCHOR: Final = "# Example (a different stack; shape and style only)"

_SECTIONS: Final = """# The sandbox at run time (facts; design the toolchain for them)
- Every command of the repository (the install step, the checks, the baseline tests, the coding
  agent) runs in a container made from your image: an unprivileged user (uid 10001), a read-only
  root filesystem, at most 2 GB of memory in all (no swap), 2 CPUs, 256 processes.
- Writable places: /workspace (the repository; commands may execute programs from there), /tmp and
  /home/sandbox (each 256 MB, in memory, NOT executable: anything extracted there and then loaded
  or run is refused). Nothing else is writable.
- Network: none at all, except the install step. The install step reaches only the hosts in
  "registries", through an HTTP proxy that the sandbox announces in HTTP_PROXY / HTTPS_PROXY
  (and lower case). Many tools ignore these variables, and JVM tools always do: see below.
- No Docker, no database or cache server, no display. A test that needs one cannot pass here.
- Git hooks are disabled; the repository's own files are in /workspace, owned by the sandbox user.

# What the install step must achieve
The checks that follow run OFFLINE. The install step is the only chance to download, so it must
leave under /workspace everything a later offline run uses: the project's dependencies AND the
build tool's own plugins and test-runner components. A command that only resolves the project's
dependencies usually leaves the compiler, packaging or test plugins undownloaded, and the first
check then fails with "cannot access the repository in offline mode". Prefer running the real
build or test command once in the install step, with test failures ignored so a failing test
cannot fail the install. Keep the downloaded caches inside /workspace, in a directory you list in
junk_dirs, and point the tool at it in env.

# Java, Kotlin, Scala (the JVM). Tested in a container started with the sandbox's own flags
Maven (tools mvn, java; executables mvn, java, javac):
- Take the JDK and Maven from one official image instead of downloading them:
  copy_from image "maven:<maven version>-eclipse-temurin-<jdk major>" (pin both from the manifest;
  Java 21 and Maven 3.9.9 if it names none), src "/opt/java" -> dst "/opt/java", and src
  "/usr/share/maven" -> dst "/opt/maven". path: "/opt/java/openjdk/bin" and "/opt/maven/bin".
- env, exactly these names:
  JAVA_HOME=/opt/java/openjdk, MAVEN_HOME=/opt/maven, and
  MAVEN_OPTS=-Dmaven.repo.local=/workspace/.m2/repository -Dmaven.resolver.transport=wagon
  -Djansi.tmpdir=/workspace
  Why each: the local repository must be in /workspace (the only writable, executable place);
  Maven 3.9's default HTTP transport ignores the JVM proxy settings the sandbox gives the install
  step, the "wagon" transport honours them (without it the install fails with "unknown host" or
  "No plugin found for prefix"); Maven extracts a native console library to a temporary folder
  and, on a noexec /tmp, prints a long "Failed to load native library: jansi" warning and goes on
  without colour (harmless, but pointing jansi.tmpdir at /workspace removes it and leaves no file).
- Do NOT set JAVA_TOOL_OPTIONS: during the install step the sandbox sets it for every JVM, with
  the proxy. Yours would replace it and the downloads would stop working.
- install.command: "{tool} -B -ntp test -Dmaven.test.failure.ignore=true", timeout_seconds 1800
  (the first download of a large project is slow). Do not use "dependency:resolve",
  "dependency:go-offline", "-DskipTests" or "-Dtest=NoSuchTest": each leaves the test runner
  (the surefire provider, downloaded only when a test really runs) undownloaded, and the offline
  test check then fails.
- junk_dirs: ".m2" and "target". registries: "repo.maven.apache.org" and only the other hosts
  the manifest names. smoke: "mvn --version" and "java --version".
- A multi-module project is built from its root: the same commands cover every module.
Gradle (tool gradle) follows the same ideas and is not tested here: copy_from "gradle:<version>-jdk
<major>", GRADLE_USER_HOME=/workspace/.gradle (list ".gradle" in junk_dirs), the daemon off
(-Dorg.gradle.daemon=false in GRADLE_OPTS), and an install step that runs the real "test" task
once with failures ignored ("--continue"). A JVM test that extracts a native library (Kafka
clients, SQLite, Netty) needs -Djava.io.tmpdir=/workspace for the forked test JVM; add it only when
a failure shows it.

# When you are asked to revise a toolchain
You are given your previous answer, each failed command with its real output, the usual cause and
fix for that kind of failure, and what earlier attempts already tried. Then:
- Read the output before the advice. The cause is in the lines that explain why the command
  stopped. A warning printed while the command carries on is not the cause.
- Change the one thing the evidence points at. Do not add flags, variables or steps you cannot
  tie to a line of the output, and do not repeat a change an earlier attempt already made.
- Keep everything that already worked (the smoke checks that passed).
- Return the whole corrected answer in the same format.

"""


def render_system_prompt() -> str:
    text = v1.render_system_prompt()
    if text.count(_ANCHOR) != 1:
        raise RuntimeError("stack/1 changed: anchor not found exactly once")
    return text.replace(_ANCHOR, _SECTIONS + _ANCHOR)


__all__ = ["PROMPT_VERSION", "render_system_prompt"]
