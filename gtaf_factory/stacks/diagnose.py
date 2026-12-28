"""What a failed check of a new stack most likely means, and what to change.

When a drafted stack fails in the sandbox, the model is asked to revise it. The first Java stack
showed how little a bare "EXEC_DENIED" or "NETWORK_REFUSED" helps: the model chased a warning, then
guessed at flags. These are the causes that recur for stacks the sandbox has to run (read-only
root, noexec scratch folders, no network outside the install step), each with the change that
fixes it. They are advice appended to the failure, never applied automatically, and the model is
told to prefer the evidence in the output over them.

Pure functions over the failure text: no model, no Docker, nothing executed.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from typing import Any

_JVM_TOOLS = frozenset({"java", "javac", "mvn", "gradle", "sbt", "kotlin", "kotlinc"})

_PROXY_UNREAD = (
    "Java build tools do not read HTTP_PROXY / HTTPS_PROXY. During the install step the sandbox "
    "already puts the proxy into JAVA_TOOL_OPTIONS for every JVM (do not set JAVA_TOOL_OPTIONS "
    "yourself, it would replace that). Maven 3.9 additionally ignores JVM proxy properties with "
    "its default transport: add -Dmaven.resolver.transport=wagon to MAVEN_OPTS. Gradle honours the "
    "JVM properties as they are."
)
_OFFLINE_MISSING = (
    "A check that runs with no network needs something the install step did not download. The "
    "install command must fetch everything the later checks use, including build plugins and the "
    "test runner, not only the project's dependencies. For Maven neither dependency:resolve nor "
    "dependency:go-offline is enough, and selecting no test (-Dtest=NoSuchTest) does not fetch "
    "the JUnit provider either: the provider is downloaded only when a test really runs. Run the "
    "test phase for real in the install step and ignore test failures: "
    "`{tool} -B -ntp test -Dmaven.test.failure.ignore=true`."
)
_NOEXEC = (
    "A program or shared library was written to /tmp or /home/sandbox and then executed or "
    "loaded; both are mounted noexec (only /workspace allows execution). Point the tool's scratch "
    "directory at /workspace, a directory that exists, with the tool's own setting (Go: "
    "GOTMPDIR=/workspace; JVM: -Djava.io.tmpdir=/workspace, jansi: -Djansi.tmpdir=/workspace in "
    "MAVEN_OPTS). Tools remove their temporary files; do not point at a directory that does not "
    "exist yet."
)
_READONLY = (
    "Something was written outside /workspace, /tmp and /home/sandbox, which are the only "
    "writable places. Point the tool's cache, config or home directory at /tmp (read-mostly "
    "caches) or /workspace (what the install step fills; name that directory in junk_dirs)."
)
_MISSING = (
    "The command is not on PATH inside the image. Check that every directory with the tools is in "
    "layer.path, that copy_from src is the real absolute path in that official image, and that "
    "smoke commands start with one of the tools."
)
_TIMEOUT = (
    "The command did not finish in time. Raise install.timeout_seconds (at most 1800) for a large "
    "download; a check, which has no network, should not be downloading."
)


def advise(
    outcome: str,
    command: str,
    output: str,
    tools: Collection[str] = (),
    *,
    kind: str = "",
) -> list[str]:
    """Advice for one failed check. ``outcome`` is the verification code (``NETWORK_REFUSED``,
    ``EXEC_DENIED`` ...), ``kind`` the check's kind (``install`` or a check)."""
    words = command.split()
    jvm = bool(_JVM_TOOLS & set(tools)) or (bool(words) and words[0] in _JVM_TOOLS)
    text = output.lower()
    advice: list[str] = []
    if outcome == "NETWORK_REFUSED":
        if kind == "install":
            if jvm:
                advice.append(_PROXY_UNREAD)
            advice.append(
                "The install step reaches only the hosts in registries. Check that every host "
                "the tool downloads from is listed (Maven Central is repo.maven.apache.org; some "
                "plugins also use repo1.maven.org, plugins.gradle.org or services.gradle.org)."
            )
        else:
            advice.append(_OFFLINE_MISSING.format(tool=_first_tool(command, tools)))
    elif outcome == "EXEC_DENIED":
        advice.append(_NOEXEC)
    elif outcome == "READONLY_FS":
        advice.append(_READONLY)
    elif outcome == "TOOLCHAIN_MISSING":
        advice.append(_MISSING)
    elif outcome == "TIMEOUT":
        advice.append(_TIMEOUT)
    if jvm and "outofmemoryerror" in text:
        advice.append(
            "The JVM ran out of memory: the sandbox gives 2 GB in all. Cap it with -Xmx1g in "
            "MAVEN_OPTS / GRADLE_OPTS."
        )
    if re.search(r"unsupported (class file|major) version|invalid target release", text):
        advice.append(
            "The JDK in the image is older than the one the project targets. Use the version "
            "the manifest pins."
        )
    return advice


def _first_tool(command: str, tools: Collection[str]) -> str:
    word = command.split()[0] if command.split() else ""
    return word if word in tools or not tools else sorted(tools)[0]


def failures_text(verification: Mapping[str, Any] | None, tools: Collection[str] = ()) -> str:
    """The failed checks of a stored verification, each with its output and its advice."""
    if not verification:
        return ""
    parts: list[str] = []
    for check in verification.get("checks") or []:
        if not isinstance(check, Mapping) or check.get("outcome") in (None, "ok"):
            continue
        if check.get("outcome") == "COMMAND_FAILED":
            continue  # the repository's own failing test is not the stack's fault
        name = str(check.get("name") or "")
        command = str(check.get("command") or "")
        outcome = str(check.get("outcome"))
        detail = str(check.get("detail") or "")
        kind = "install" if name.endswith("-install") or name == "install" else "check"
        block = [f"- `{command}` ({name}) -> {outcome}"]
        if detail:
            block.append("  output:\n" + "\n".join(f"    {line}" for line in detail.splitlines()))
        for line in advise(outcome, command, detail, tools, kind=kind):
            block.append(f"  likely cause and fix: {line}")
        parts.append("\n".join(block))
    return "\n".join(parts)


__all__ = ["advise", "failures_text"]
