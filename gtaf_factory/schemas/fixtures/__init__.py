"""Loader for the JSON example fixtures used by schema/validator tests.

Kept in the ``schemas`` package (not ``tests/``) since these fixtures
document the schemas themselves — the same examples a prompt template
or documentation page could reference — not just test inputs.
"""

import json
from pathlib import Path
from typing import Any

_FIXTURES_DIR = Path(__file__).parent


def load_fixture(name: str) -> dict[str, Any]:
    """Load ``schemas/fixtures/<name>.json`` as a dict of example payloads.

    Each file has keys like ``"valid"``, ``"missing_required_field"``,
    ``"wrong_type"``, ``"invalid_enum"``, ``"invalid_reference"`` (not
    every key applies to every schema — see the individual files).
    """
    path = _FIXTURES_DIR / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))
