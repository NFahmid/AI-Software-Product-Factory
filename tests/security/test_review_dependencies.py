"""Security review: known vulnerabilities in the installed dependencies.

Opt-in because it queries a public advisory database over the network: run it with
``RUN_DEPENDENCY_AUDIT=1 pytest tests/security/test_review_dependencies.py`` (``pip-audit`` must
be installed). It only sends package names and versions.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_DEPENDENCY_AUDIT") != "1", reason="set RUN_DEPENDENCY_AUDIT=1 to run"
)


def test_no_installed_dependency_has_a_known_vulnerability():
    command = (
        [shutil.which("pip-audit")]
        if shutil.which("pip-audit")
        else [sys.executable, "-m", "pip_audit"]
    )
    done = subprocess.run(  # noqa: S603 - argument list, no shell
        [*command, "--format", "json", "--progress-spinner", "off"],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    report = json.loads(done.stdout)
    findings = [
        f"{d['name']} {d['version']}: {', '.join(v['id'] for v in d['vulns'])}"
        for d in report["dependencies"]
        if d.get("vulns")
    ]
    assert findings == []
