"""Export the JSON Schema files of the ``REVIEW_REPORT`` artefact content.

The Pydantic models in ``gtaf_factory.schemas.review`` are the single source of truth; the files are generated
from them and a test fails when a checked-in file drifts. Regenerate with::

    python -m gtaf_factory.schemas.review_export

``review.schema.json`` is the current version (``review/2``); ``review.v1.schema.json`` is the
frozen schema of reviews written before it, which stay valid and are never rewritten.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from gtaf_factory.schemas.review import ReviewArtefact, ReviewArtefactV1

SCHEMA_DIR = Path(__file__).resolve().parent
SCHEMA_FILES: dict[str, type[BaseModel]] = {
    "review.schema.json": ReviewArtefact,
    "review.v1.schema.json": ReviewArtefactV1,
}


def build_schemas() -> dict[str, dict[str, Any]]:
    return {name: model.model_json_schema() for name, model in SCHEMA_FILES.items()}


def write_schemas(directory: Path = SCHEMA_DIR) -> list[Path]:
    paths = []
    for name, schema in build_schemas().items():
        path = directory / name
        path.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        paths.append(path)
    return paths


def main() -> None:
    for path in write_schemas():
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
