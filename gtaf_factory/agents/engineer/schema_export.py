"""Export the JSON Schemas of ``CodingTask`` and ``CodingResult``.

The Pydantic models are the single source of truth; ``schemas/coding_task.schema.json`` and
``schemas/coding_result.schema.json`` are generated from them. A test fails when the
checked-in files drift from the models. Regenerate with::

    python -m gtaf_factory.agents.engineer.schema_export
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from gtaf_factory.agents.engineer.models import CodingResult, CodingTask

SCHEMA_DIR = Path(__file__).resolve().parents[2] / "schemas"
SCHEMA_FILES: dict[str, type[BaseModel]] = {
    "coding_task.schema.json": CodingTask,
    "coding_result.schema.json": CodingResult,
}


def build_schemas() -> dict[str, dict[str, Any]]:
    """File name -> JSON Schema, generated from the models."""
    return {name: model.model_json_schema() for name, model in SCHEMA_FILES.items()}


def write_schemas(directory: Path = SCHEMA_DIR) -> list[Path]:
    written: list[Path] = []
    for name, schema in build_schemas().items():
        path = directory / name
        path.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        written.append(path)
    return written


def main() -> None:
    for path in write_schemas():
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
