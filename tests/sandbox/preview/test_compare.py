"""compare.py on synthetic PNGs (host Python with Pillow; the same script runs in the image).

Identical -> 0; one block changed -> its ratio and box; different heights; anti-aliasing noise under
the threshold; deterministic output; a broken file is reported per pair (P3-WU-1, LC-42).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[3] / "gtaf_factory" / "sandbox" / "preview" / "compare.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("preview_compare", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


compare = load()


def png(
    path: Path, size: tuple[int, int], colour=(240, 240, 240), box=None, box_colour=(10, 20, 200)
):
    image = Image.new("RGB", size, colour)
    if box is not None:
        x, y, w, h = box
        image.paste(Image.new("RGB", (w, h), box_colour), (x, y))
    image.save(path)
    return path


def run(before: Path, after: Path, tmp: Path, threshold: int = 16) -> dict:
    return compare.compare_pair(before, after, tmp / "diff.png", threshold)


def test_identical_images_have_no_difference(tmp_path: Path) -> None:
    a = png(tmp_path / "a.png", (200, 100))
    result = run(a, png(tmp_path / "b.png", (200, 100)), tmp_path)
    assert result["changed_ratio"] == 0.0 and result["changed_pixels"] == 0
    assert result["bbox"] is None and result["boxes"] == [] and result["size_changed"] is False
    assert (tmp_path / "diff.png").is_file()


def test_one_changed_block_gives_its_ratio_and_box(tmp_path: Path) -> None:
    before = png(tmp_path / "a.png", (200, 100))
    after = png(tmp_path / "b.png", (200, 100), box=(40, 20, 50, 30))
    result = run(before, after, tmp_path)
    assert result["changed_pixels"] == 50 * 30
    assert result["changed_ratio"] == round(50 * 30 / (200 * 100), 6)
    assert result["bbox"] == [40, 20, 90, 50]  # PIL bbox: left, top, right, bottom
    (box,) = result["boxes"]
    x, y, w, h = box
    assert x <= 40 and y <= 20 and x + w >= 90 and y + h >= 50  # covers the change
    assert w <= 50 + 2 * compare.BLOCK and h <= 30 + 2 * compare.BLOCK


def test_two_separate_changes_are_two_regions(tmp_path: Path) -> None:
    before = png(tmp_path / "a.png", (400, 200))
    after = png(tmp_path / "b.png", (400, 200), box=(10, 10, 40, 40))
    with Image.open(after) as image:
        image = image.copy()
    image.paste(Image.new("RGB", (40, 40), (200, 0, 0)), (330, 140))
    image.save(after)
    result = run(before, after, tmp_path)
    assert len(result["boxes"]) == 2


def test_different_heights_count_the_new_area_as_changed(tmp_path: Path) -> None:
    before = png(tmp_path / "a.png", (100, 100))
    after = png(tmp_path / "b.png", (100, 150))
    result = run(before, after, tmp_path)
    assert result["size_changed"] is True
    assert result["before_size"] == [100, 100] and result["after_size"] == [100, 150]
    assert result["changed_pixels"] == 100 * 50  # the 50 new rows
    assert result["changed_ratio"] == round(100 * 50 / (100 * 150), 6)
    with Image.open(tmp_path / "diff.png") as diff:
        assert diff.size == (100, 150)


def test_noise_below_the_threshold_is_ignored_and_above_it_is_not(tmp_path: Path) -> None:
    before = png(tmp_path / "a.png", (60, 60), colour=(100, 100, 100))
    quiet = png(tmp_path / "b.png", (60, 60), colour=(110, 108, 112))  # anti-aliasing sized
    assert run(before, quiet, tmp_path)["changed_pixels"] == 0
    loud = png(tmp_path / "c.png", (60, 60), colour=(140, 100, 100))
    assert run(before, loud, tmp_path)["changed_pixels"] == 60 * 60
    assert run(before, quiet, tmp_path, threshold=5)["changed_pixels"] == 60 * 60


def test_the_result_is_deterministic(tmp_path: Path) -> None:
    before = png(tmp_path / "a.png", (120, 80))
    after = png(tmp_path / "b.png", (120, 80), box=(5, 5, 30, 30))
    first = run(before, after, tmp_path)
    one = (tmp_path / "diff.png").read_bytes()
    second = run(before, after, tmp_path)
    assert first == second and one == (tmp_path / "diff.png").read_bytes()


def test_the_difference_image_marks_changes_in_red_and_dims_the_rest(tmp_path: Path) -> None:
    before = png(tmp_path / "a.png", (100, 100), colour=(0, 0, 0))
    after = png(tmp_path / "b.png", (100, 100), colour=(0, 0, 0), box=(0, 0, 10, 10))
    run(before, after, tmp_path)
    with Image.open(tmp_path / "diff.png") as diff:
        assert diff.getpixel((5, 5)) == compare.TINT  # changed
        dimmed = diff.getpixel((90, 90))  # unchanged: the black page, washed towards white
        assert dimmed != (0, 0, 0) and dimmed[0] == dimmed[1] == dimmed[2]


def test_the_cli_runs_a_request_file_and_reports_a_broken_pair_without_failing(
    tmp_path: Path,
) -> None:
    good_before = png(tmp_path / "a.png", (50, 50))
    good_after = png(tmp_path / "b.png", (50, 50), box=(0, 0, 10, 10))
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not a png")
    request = {
        "pairs": [
            {
                "id": "good",
                "before": str(good_before),
                "after": str(good_after),
                "out": str(tmp_path / "g.png"),
            },
            {
                "id": "bad",
                "before": str(broken),
                "after": str(good_after),
                "out": str(tmp_path / "x.png"),
            },
        ],
        "result": str(tmp_path / "result.json"),
        "threshold": 16,
    }
    (tmp_path / "request.json").write_text(json.dumps(request))
    done = subprocess.run(
        [sys.executable, str(SCRIPT), str(tmp_path / "request.json")],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    result = json.loads((tmp_path / "result.json").read_text())["pairs"]
    assert result["good"]["changed_pixels"] == 100 and "error" not in result["good"]
    assert "error" in result["bad"] and (tmp_path / "g.png").is_file()


def test_oversized_images_are_refused_not_decoded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(compare, "MAX_PIXELS", 1000)
    big = png(tmp_path / "a.png", (100, 100))
    with pytest.raises(Exception):  # noqa: B017 - bomb guard or size guard, both are refusals
        compare.compare_pair(big, big, tmp_path / "d.png")


def test_help_prints_the_docstring_without_a_request() -> None:
    done = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True)
    assert done.returncode == 0 and "Compare pairs of screenshots" in done.stdout
