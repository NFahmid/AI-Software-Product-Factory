"""Walks a web app through a plan of steps (runs inside the preview image; no factory imports).

Input: ``/work/plan.json`` (``{"criteria": [{"index": 1, "steps": [{"op": "goto", ...}]}]}``,
validated on the host by ``plan.py`` and read again defensively here) and the environment variable
``BASE_URL``. Output, in ``/out``: ``results.json`` and one PNG per ``screenshot`` step.

Every criterion runs in a fresh browser context. A step that fails stops that criterion (with a
screenshot of where it stopped); the next criterion still runs. Per criterion the console errors,
page errors, failed requests and HTTP error responses are collected, capped. The page is only ever
sent to ``BASE_URL``: a ``goto`` is a path joined to it, and requests to any other host are blocked.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

STEP_TIMEOUT_MS = 8000
NAV_TIMEOUT_MS = 20000
SETTLE_TIMEOUT_MS = 10000
MAX_EVENTS = 20
MAX_TEXT = 300
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,40}$")


def _short(text: Any) -> str:
    return str(text)[:MAX_TEXT]


def _settle(page: Any) -> None:
    """Give a client-rendered page time to attach its event handlers after ``load``.

    ``load`` fires before a React/Vue app hydrates (a dev server compiles on first visit), so a
    key pressed straight after a ``goto`` can be lost and read as a broken feature. Waiting for
    the network to go quiet is bounded; a page that never goes quiet (polling) just carries on.
    """
    try:
        page.wait_for_load_state("networkidle", timeout=SETTLE_TIMEOUT_MS)
    except Exception:  # noqa: BLE001 - a busy page is not a failed step
        pass


def run_step(page: Any, step: dict[str, Any], base_url: str, out: Path, tag: str) -> None:
    """Run one step on ``page``; raises on failure (the message is the step's error)."""
    op = step.get("op")
    if op == "goto":
        path = str(step.get("path", ""))
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("goto takes a path on the site")
        page.goto(base_url.rstrip("/") + path, wait_until="load", timeout=NAV_TIMEOUT_MS)
        _settle(page)
    elif op == "click":
        page.locator(str(step["selector"])).first.click(timeout=STEP_TIMEOUT_MS)
    elif op == "fill":
        page.locator(str(step["selector"])).first.fill(str(step["value"]), timeout=STEP_TIMEOUT_MS)
    elif op == "press":
        page.keyboard.press(str(step["key"]))
    elif op == "wait_text":
        page.get_by_text(str(step["text"])).first.wait_for(state="visible", timeout=STEP_TIMEOUT_MS)
    elif op == "expect_visible":
        page.locator(str(step["selector"])).first.wait_for(state="visible", timeout=STEP_TIMEOUT_MS)
    elif op == "expect_text":
        text = page.locator(str(step["selector"])).first.inner_text(timeout=STEP_TIMEOUT_MS)
        if str(step["contains"]).lower() not in text.lower():
            raise AssertionError(f"{step['selector']!r} shows {_short(text)!r}")
    elif op == "expect_url":
        if str(step["contains"]) not in page.url:
            raise AssertionError(f"the address is {_short(page.url)!r}")
    elif op == "expect_count":
        count = page.locator(str(step["selector"])).count()
        if count < int(step["at_least"]):
            raise AssertionError(f"{step['selector']!r} matched {count}, wanted {step['at_least']}")
    elif op == "viewport":
        page.set_viewport_size({"width": int(step["width"]), "height": int(step["height"])})
    elif op == "screenshot":
        name = str(step.get("name", ""))
        if not NAME_RE.fullmatch(name):
            raise ValueError("bad screenshot name")
        page.screenshot(path=str(out / f"{tag}-{name}.png"), full_page=True)
    else:
        raise ValueError(f"unknown step {op!r}")


def run_criterion(
    context: Any, criterion: dict[str, Any], base_url: str, out: Path
) -> dict[str, Any]:
    index = int(criterion["index"])
    tag = f"c{index}"
    page = context.new_page()
    console: list[str] = []
    failed: list[str] = []
    host = urlsplit(base_url).netloc

    def on_console(msg: Any) -> None:
        if msg.type == "error" and len(console) < MAX_EVENTS:
            console.append(_short(msg.text))

    def on_error(err: Any) -> None:
        if len(console) < MAX_EVENTS:
            console.append("page error: " + _short(err))

    def on_failed(req: Any) -> None:
        if len(failed) < MAX_EVENTS:
            failed.append(f"{req.method} {_short(req.url)} failed")

    def on_response(resp: Any) -> None:
        if resp.status >= 400 and len(failed) < MAX_EVENTS:
            failed.append(f"{resp.status} {_short(resp.url)}")

    page.on("console", on_console)
    page.on("pageerror", on_error)
    page.on("requestfailed", on_failed)
    page.on("response", on_response)
    # Only the site under test is reachable.
    page.route(
        "**/*",
        lambda route: (
            route.continue_()
            if urlsplit(route.request.url).netloc == host
            or route.request.url.startswith(("data:", "blob:"))
            else route.abort()
        ),
    )

    steps_out: list[dict[str, Any]] = []
    status = "passed"
    shots: list[str] = []
    for step in criterion.get("steps", []):
        try:
            run_step(page, step, base_url, out, tag)
            steps_out.append({"op": step.get("op"), "ok": True})
            if step.get("op") == "screenshot":
                shots.append(f"{tag}-{step['name']}.png")
        except Exception as exc:  # noqa: BLE001 - a failed step is a result
            steps_out.append({"op": step.get("op"), "ok": False, "error": _short(exc)})
            status = "failed"
            try:
                page.screenshot(path=str(out / f"{tag}-stopped.png"), full_page=True)
                shots.append(f"{tag}-stopped.png")
            except Exception:  # noqa: BLE001
                pass
            break
    try:
        page.close()
    except Exception:  # noqa: BLE001
        pass
    return {
        "index": index,
        "status": status,
        "steps": steps_out,
        "console_errors": console,
        "failed_requests": failed,
        "screenshots": shots,
    }


def main() -> int:
    from playwright.sync_api import sync_playwright  # noqa: PLC0415 - present only in the image

    plan = json.loads(Path("/work/plan.json").read_text(encoding="utf-8"))
    base_url = os.environ["BASE_URL"]
    out = Path("/out")
    out.mkdir(exist_ok=True)
    results: list[dict[str, Any]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        for criterion in plan.get("criteria", [])[:12]:
            context = browser.new_context(
                viewport={"width": 1280, "height": 800}, reduced_motion="reduce"
            )
            try:
                results.append(run_criterion(context, criterion, base_url, out))
            finally:
                context.close()
        browser.close()
    (out / "results.json").write_text(json.dumps({"criteria": results}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
