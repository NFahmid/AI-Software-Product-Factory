"""Compare pairs of screenshots and draw where they differ (runs inside the preview image).

Untrusted PNGs (screenshots of a repository's pages) are decoded here, in the sandbox, with no
network, and never on the host: the host only receives the difference image and a few numbers.

Input: a request JSON written by the host (``orchestrator/local_copies/shots``)::

    {"pairs": [{"id": "p0", "before": "/workspace/.../a.png", "after": "/workspace/.../b.png",
                "out": "/workspace/.../p0-diff.png"}],
     "result": "/workspace/.../compare.json", "threshold": 16}

For every pair it pads the shorter image (new content at the bottom counts as a change), marks a
pixel as changed when any colour channel differs by more than ``threshold`` (so anti-aliasing noise
does not count), writes a difference image (the "after" page dimmed, changed pixels in red) and
returns the share of changed pixels and the regions that changed. Deterministic: the same two
images always give the same numbers.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

DEFAULT_THRESHOLD = 16
BLOCK = 16  # changed regions are found on a grid of BLOCK x BLOCK pixel cells
MAX_BOXES = 20
MAX_PIXELS = 60_000_000
TINT = (230, 0, 60)


def _pad(image: Any, width: int, height: int) -> Any:
    from PIL import Image

    rgba = image.convert("RGBA")
    if rgba.size == (width, height):
        return rgba
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    canvas.paste(rgba, (0, 0))
    return canvas


def _regions(mask: Any, width: int, height: int) -> list[list[int]]:
    """Rectangles ``[x, y, w, h]`` around connected changed cells, biggest first, at most
    ``MAX_BOXES``; the rest are merged into one box that covers them."""
    from PIL import Image

    columns, rows = -(-width // BLOCK), -(-height // BLOCK)
    cells = mask.resize((columns, rows), Image.Resampling.BOX).point(lambda v: 255 if v > 0 else 0)
    pixels = cells.load()
    seen = [[False] * columns for _ in range(rows)]
    boxes: list[tuple[int, list[int]]] = []
    for row in range(rows):
        for col in range(columns):
            if not pixels[col, row] or seen[row][col]:
                continue
            stack = [(col, row)]
            seen[row][col] = True
            left, top, right, bottom, count = col, row, col, row, 0
            while stack:
                x, y = stack.pop()
                count += 1
                left, right, top, bottom = min(left, x), max(right, x), min(top, y), max(bottom, y)
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < columns and 0 <= ny < rows and pixels[nx, ny] and not seen[ny][nx]:
                        seen[ny][nx] = True
                        stack.append((nx, ny))
            x0, y0 = left * BLOCK, top * BLOCK
            x1, y1 = min(width, (right + 1) * BLOCK), min(height, (bottom + 1) * BLOCK)
            boxes.append((count, [x0, y0, x1 - x0, y1 - y0]))
    boxes.sort(key=lambda item: (-item[0], item[1][1], item[1][0]))
    ordered = [box for _, box in boxes]
    if len(ordered) > MAX_BOXES:
        rest = ordered[MAX_BOXES - 1 :]
        x0 = min(b[0] for b in rest)
        y0 = min(b[1] for b in rest)
        x1 = max(b[0] + b[2] for b in rest)
        y1 = max(b[1] + b[3] for b in rest)
        ordered = [*ordered[: MAX_BOXES - 1], [x0, y0, x1 - x0, y1 - y0]]
    return ordered


def compare_pair(
    before_path: str | Path,
    after_path: str | Path,
    out_path: str | Path,
    threshold: int = DEFAULT_THRESHOLD,
) -> dict[str, Any]:
    """Compare two images and write the difference image; returns the numbers."""
    from PIL import Image, ImageChops

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    with Image.open(before_path) as first, Image.open(after_path) as second:
        before_size, after_size = first.size, second.size
        width, height = max(before_size[0], after_size[0]), max(before_size[1], after_size[1])
        if width * height > MAX_PIXELS:
            raise ValueError(f"the images are too large to compare ({width}x{height})")
        before, after = _pad(first, width, height), _pad(second, width, height)
    delta = ImageChops.difference(before, after)
    channels = delta.split()
    strongest = channels[0]
    for channel in channels[1:]:
        strongest = ImageChops.lighter(strongest, channel)
    mask = strongest.point(lambda v: 255 if v > threshold else 0)
    changed = mask.histogram()[255]
    total = width * height
    dim = Image.blend(after.convert("RGB"), Image.new("RGB", (width, height), (255, 255, 255)), 0.6)
    tint = Image.new("RGB", (width, height), TINT)
    Image.composite(tint, dim, mask).save(out_path, format="PNG")
    return {
        "changed_ratio": round(changed / total, 6) if total else 0.0,
        "changed_pixels": changed,
        "bbox": list(box) if (box := mask.getbbox()) and changed else None,
        "boxes": _regions(mask, width, height) if changed else [],
        "size_changed": before_size != after_size,
        "before_size": list(before_size),
        "after_size": list(after_size),
    }


def main(request_path: str) -> int:
    request = json.loads(Path(request_path).read_text(encoding="utf-8"))
    threshold = int(request.get("threshold", DEFAULT_THRESHOLD))
    results: dict[str, Any] = {}
    for pair in request.get("pairs", []):
        try:
            results[str(pair["id"])] = compare_pair(
                pair["before"], pair["after"], pair["out"], threshold
            )
        except Exception as exc:  # noqa: BLE001 - reported per pair, never a crash
            results[str(pair["id"])] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    Path(request["result"]).write_text(json.dumps({"pairs": results}, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
        print(__doc__)
        raise SystemExit(0)
    raise SystemExit(main(sys.argv[1]))
