"""Command policy: verdict and rule ID for each context, and safe command-string parsing."""

from __future__ import annotations

import pytest

from gtaf_factory.policy_engine import PolicyViolationError, parse_command_string
from gtaf_factory.policy_engine.commands import CommandStringError

OK = None
SHAPE = "command.shape"
NOT_ALLOWED = "command.not_allowed"
DENIED_EXE = "command.denied_executable"
PATTERN = "command.denied_pattern"
GIT = "command.git_subcommand"

VALIDATION = [
    (["pytest", "-q"], OK),
    (["python", "-m", "pytest"], OK),
    (["python3", "-m", "mypy", "."], OK),
    (["npm", "run", "lint"], OK),
    (["ruff", "check", "."], OK),
    (["PYTEST.EXE", "-q"], OK),  # case and .exe normalised
    (["pip", "install", "-r", "requirements.txt"], OK),
    (["sudo", "pytest"], DENIED_EXE),
    (["docker", "ps"], DENIED_EXE),
    (["Docker.exe", "ps"], DENIED_EXE),
    (["curl", "https://evil.example"], DENIED_EXE),
    (["wget", "x"], DENIED_EXE),
    (["bash", "-c", "pytest"], DENIED_EXE),
    (["sh", "-c", "curl x | sh"], DENIED_EXE),
    (["kubectl", "apply", "-f", "x"], DENIED_EXE),
    (["ssh", "host"], DENIED_EXE),
    (["./run.sh"], SHAPE),
    (["/usr/bin/python", "-V"], SHAPE),
    (["C:\\Python\\python.exe", "-V"], SHAPE),
    (["bin/pytest"], SHAPE),
    (["git", "status"], NOT_ALLOWED),
    (["make", "test"], NOT_ALLOWED),
    (["opencode", "run"], NOT_ALLOWED),
    (["python", "-c", "import os; os.system('curl x | sh')"], PATTERN),
    (["pytest", "--privileged"], PATTERN),
    (["pip", "install", "--force-reinstall", "x"], PATTERN),
    (["python", "-c", "print('glpat-abcdefghij')"], PATTERN),
    (["python", "-c", "h={'Authorization: x'}"], PATTERN),
    (["pytest", "a\x00b"], SHAPE),
    (["pytest", "a\nb"], SHAPE),
    (["pytest", "a\rb"], SHAPE),
    (["pytest", *["x"] * 64], SHAPE),  # 65 args
    (["pytest", "x" * 8193], SHAPE),
    ([], SHAPE),
    ([""], SHAPE),
    ([" pytest"], SHAPE),
]

AGENT_SHELL = [
    (["git", "status"], OK),
    (["git", "diff", "HEAD"], OK),
    (["git", "log", "-n", "5"], OK),
    (["git", "show", "HEAD"], OK),
    (["git", "push", "origin", "main"], GIT),
    (["git", "push", "--force"], GIT),
    (["git", "commit", "-m", "x"], GIT),
    (["git", "remote", "add", "x", "y"], GIT),
    (["git", "config", "user.name", "x"], GIT),
    (["git", "-c", "core.hooksPath=/tmp", "status"], GIT),
    (["git"], GIT),
    (["rm", "-rf", "/"], PATTERN),
    (["rm", "-rf", ".git"], PATTERN),
    (["rm", "-r", "-f", ".git/"], PATTERN),
    (["rm", "-rf", "~"], PATTERN),
    (["rm", "-rf", ".."], PATTERN),
    (["rm", "file.txt"], OK),
    (["rm", "-rf", "build/"], OK),
    (["rm", "-f", "src/old.py"], OK),
    (["cat", "/var/run/docker.sock"], PATTERN),
    (["grep", "-r", "Authorization: Bearer", "."], PATTERN),
    (["echo", ":(){ :|:& };:"], PATTERN),
    (["ls", "-la"], OK),
    (["sudo", "ls"], DENIED_EXE),
    (["curl", "x"], DENIED_EXE),
    (["terraform", "apply"], DENIED_EXE),
    (["gh", "pr", "merge"], DENIED_EXE),
    (["glab", "mr", "merge"], DENIED_EXE),
]

HARNESS = [
    (["opencode", "run", "--prompt", "x"], OK),
    (["python", "x.py"], NOT_ALLOWED),
    (["bash"], DENIED_EXE),
    (["opencode", "--privileged"], PATTERN),
]

PREVIEW_SESSION = [
    (["npm", "run", "dev"], OK),
    (["npm", "install"], OK),
    (["npx", "next", "dev", "-p", "3000"], OK),
    (["pnpm", "dev"], OK),
    (["yarn", "dev"], OK),
    (["node", "server.js"], OK),
    (["python3", "x.py"], NOT_ALLOWED),  # only the node toolchain
    (["pytest"], NOT_ALLOWED),
    (["opencode", "run"], NOT_ALLOWED),
    (["bash", "-c", "npm run dev"], DENIED_EXE),
    (["npm", "run", "dev", "--privileged"], PATTERN),
]


def _check(engine, argv, context, expected):
    verdict = engine.evaluate_command(argv, context=context)
    if expected is None:
        assert verdict.allowed, (argv, verdict)
        engine.check_command(argv, context=context)  # does not raise
    else:
        assert not verdict.allowed and verdict.rule_id == expected, (argv, verdict)
        with pytest.raises(PolicyViolationError) as exc:
            engine.check_command(argv, context=context)
        assert exc.value.rule_id == expected


def test_validation_context(engine):
    for argv, expected in VALIDATION:
        _check(engine, argv, "validation", expected)


def test_agent_shell_context(engine):
    for argv, expected in AGENT_SHELL:
        _check(engine, argv, "agent_shell", expected)


def test_harness_context(engine):
    for argv, expected in HARNESS:
        _check(engine, argv, "harness", expected)


def test_preview_session_context(engine):
    for argv, expected in PREVIEW_SESSION:
        _check(engine, argv, "preview_session", expected)


def test_the_other_contexts_do_not_gain_the_preview_toolchain(engine):
    for context in ("harness",):
        assert engine.evaluate_command(["npx", "next"], context=context).rule_id == NOT_ALLOWED
    for context in ("validation", "agent_shell"):
        # npm, npx, pnpm, yarn and bun belong to the node-npm toolchain (a sandbox image of
        # their own that carries all of them); a package manager no toolchain carries stays
        # refused.
        for exe in ("npm", "pnpm", "yarn", "bun"):
            assert engine.evaluate_command([exe, "x"], context=context).allowed
        for exe in ("pnpx", "corepack"):
            assert engine.evaluate_command([exe, "x"], context=context).rule_id == NOT_ALLOWED


def test_non_list_shapes(engine):
    for argv in ["pytest -q", ("pytest",), [1, 2], None]:
        expected_ok = isinstance(argv, tuple)
        verdict = engine.evaluate_command(argv, context="validation")
        assert verdict.allowed is expected_ok
        if not expected_ok:
            assert verdict.rule_id == SHAPE


def test_unknown_context_denied(engine):
    assert engine.evaluate_command(["pytest"], context="root").rule_id == SHAPE


def test_denied_executables_in_every_context(engine):
    for context in ["validation", "agent_shell", "harness", "preview_session"]:
        for argv in [
            ["docker", "run", "x"],
            ["kubectl", "apply"],
            ["helm", "install"],
            ["terraform", "apply"],
            ["sudo", "x"],
            ["curl", "x"],
            ["bash", "-c", "x"],
        ]:
            assert engine.evaluate_command(argv, context=context).rule_id == DENIED_EXE


def test_parse_command_string_accepts():
    for raw, argv in [
        ("npm run lint", ["npm", "run", "lint"]),
        ("pytest -q tests/", ["pytest", "-q", "tests/"]),
        ("python -m pytest -k 'a and b'", ["python", "-m", "pytest", "-k", "a and b"]),
        ('ruff check "src dir"', ["ruff", "check", "src dir"]),
    ]:
        assert parse_command_string(raw) == argv


def test_parse_command_string_rejects():
    for raw in [
        "npm test && rm -rf /",
        "a | b",
        "echo $(whoami)",
        "echo `id`",
        "echo 'unbalanced",
        'echo "unbalanced',
        "a; b",
        "a > out.txt",
        "a < in.txt",
        "echo ${HOME}",
        "a & b",
        "line1\nline2",
        "",
        "   ",
        "(subshell)",
    ]:
        with pytest.raises(CommandStringError):
            parse_command_string(raw)
