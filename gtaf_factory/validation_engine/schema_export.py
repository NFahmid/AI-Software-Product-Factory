"""Export the JSON Schema of the ``CI_RESULT`` artefact content.

The Pydantic model ``gtaf_factory.schemas.ci_result.CiResultArtefact`` is the single source of truth;
``schemas/ci_result.schema.json`` is generated from it. A test fails when the checked-in file
drifts from the model. Regenerate with::

    python -m gtaf_factory.validation_engine.schema_export
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from gtaf_factory.schemas.ci_result import CiResultArtefact

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"
SCHEMA_FILE = "ci_result.schema.json"


def build_schema() -> dict[str, Any]:
    return CiResultArtefact.model_json_schema()


def write_schema(directory: Path = SCHEMA_DIR) -> Path:
    path = directory / SCHEMA_FILE
    path.write_text(json.dumps(build_schema(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def main() -> None:
    print(f"wrote {write_schema()}")


if __name__ == "__main__":
    main()
