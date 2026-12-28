"""Gate modes for the quality checks (``policies/quality_gates.yaml``)."""

from __future__ import annotations

import enum
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "policies" / "quality_gates.yaml"


class GateMode(enum.StrEnum):
    OFF = "off"
    ADVISORY = "advisory"
    BLOCKING = "blocking"


@dataclass(frozen=True)
class DiffHygieneSettings:
    mode: GateMode = GateMode.ADVISORY
    whitespace_min_lines: int = 20
    whitespace_min_ratio: float = 0.3


class QualityGatesError(ValueError):
    """``policies/quality_gates.yaml`` is malformed (checked when loaded, never defaulted)."""


def _mode(raw: Any, where: str) -> GateMode:
    try:
        return GateMode(str(raw))
    except ValueError:
        allowed = ", ".join(m.value for m in GateMode)
        raise QualityGatesError(f"{where}: mode must be one of {allowed}, got {raw!r}") from None


def load_diff_hygiene(path: Path = DEFAULT_PATH) -> DiffHygieneSettings:
    """The diff-hygiene gate's settings. A missing file means the defaults (advisory)."""
    if not path.exists():
        return DiffHygieneSettings()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or data.get("version") != 1:
        raise QualityGatesError(f"{path.name}: version must be 1")
    gate = (data.get("gates") or {}).get("diff_hygiene") or {}
    if not isinstance(gate, dict):
        raise QualityGatesError(f"{path.name}: gates.diff_hygiene must be a mapping")
    lines = gate.get("whitespace_min_lines", 20)
    ratio = gate.get("whitespace_min_ratio", 0.3)
    if not isinstance(lines, int) or isinstance(lines, bool) or lines < 1:
        raise QualityGatesError(f"{path.name}: whitespace_min_lines must be a positive integer")
    if not isinstance(ratio, (int, float)) or isinstance(ratio, bool) or not 0 < ratio <= 1:
        raise QualityGatesError(f"{path.name}: whitespace_min_ratio must be in (0, 1]")
    return DiffHygieneSettings(
        mode=_mode(gate.get("mode", "advisory"), f"{path.name}: gates.diff_hygiene"),
        whitespace_min_lines=lines,
        whitespace_min_ratio=float(ratio),
    )


def load_gate_mode(
    name: str, path: Path = DEFAULT_PATH, default: GateMode = GateMode.ADVISORY
) -> GateMode:
    """The mode of gate ``name`` (``gates.<name>.mode``); ``default`` when it is not configured."""
    if not path.exists():
        return default
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or data.get("version") != 1:
        raise QualityGatesError(f"{path.name}: version must be 1")
    gate = (data.get("gates") or {}).get(name)
    if gate is None:
        return default
    if not isinstance(gate, dict):
        raise QualityGatesError(f"{path.name}: gates.{name} must be a mapping")
    return _mode(gate.get("mode", default.value), f"{path.name}: gates.{name}")
