"""Secret hygiene: no real-looking credentials in tracked (or about-to-be-tracked) files."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

PATTERNS = {
    "gitlab_pat": re.compile("glpat-" + r"[A-Za-z0-9_\-]{20,}"),
    "private_key": re.compile("-----BEGIN " + r"[A-Z ]*" + "PRIVATE KEY-----"),
    "aws_access_key": re.compile("AKIA" + r"[0-9A-Z]{16}"),
}
# Tests that deliberately contain fake canary tokens.
ALLOWED_PATHS = {
    "tests/integrations/gitlab/unit/conftest.py",  # FAKE read/write/MR tokens for redaction
    "tests/integrations/gitlab/unit/test_redaction.py",  # glpat canary for redaction tests
    "tests/integrations/gitlab/integration/test_gitlab_live.py",  # deliberately invalid token
}


def _repository_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [line for line in out.splitlines() if line.strip()]


def test_no_credentials_in_repository_files():
    hits = []
    for rel in _repository_files():
        path = ROOT / rel
        if rel in ALLOWED_PATHS or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # binary
        for name, pattern in PATTERNS.items():
            if pattern.search(text):
                hits.append(f"{rel}: {name}")
    assert hits == []


def test_patterns_detect_real_looking_values():
    assert PATTERNS["gitlab_pat"].search("glpat-" + "a1B2" * 5)
    assert PATTERNS["aws_access_key"].search("AKIA" + "ABCDEFGHIJKLMNOP")
    assert PATTERNS["private_key"].search("-----BEGIN RSA " + "PRIVATE KEY-----")


def test_env_file_is_gitignored():
    done = subprocess.run(["git", "check-ignore", "-q", ".env"], cwd=ROOT)
    assert done.returncode == 0


def test_env_example_has_no_real_values():
    text = (ROOT / "gtaf_factory" / "resources" / "env.example").read_text(encoding="utf-8")
    for pattern in PATTERNS.values():
        assert not pattern.search(text)
    assert not re.search(r"\bsk-[A-Za-z0-9]{8,}", text)
    for line in text.splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, _, value = line.partition("=")
        if re.search(r"TOKEN|SECRET|PASSWORD|API_KEY", key):
            assert value.strip() == "", f"{key} must be empty in .env.example"
