"""Render pages of the project in /workspace and screenshot them (runs inside the preview image).

Input: a request JSON (written by the host, ``orchestrator/ui_check/preview.py``)::

    {"start": ["npx", "next", "dev", "-p", "3000"], "port": 3000, "ready_path": "/",
     "routes": [{"id": "r0", "route": "/404"}], "viewports": [[375, 812], [1280, 800]],
     "env": {}, "out_dir": "/workspace/.ai-factory-preview/out", "start_timeout": 240,
     "page_timeout": 120, "probe_selectors": ["a", "button", "h1"]}

Starts the project's server, waits until it answers, and for every route and viewport records the
HTTP status, console errors, whether the page overflows horizontally, the computed colours, fonts
and radii of visible elements (so a colour can be checked against the palette without looking at
pixels) and a full-page screenshot. Writes ``manifest.json`` and the PNGs to ``out_dir``. The
container has no network: only the server on localhost is reachable.

Optional request fields (absent: exactly the behaviour above, which the visual check relies on):

* ``stable: true``: for before/after comparisons. Reduced-motion emulation, animations disabled in
  the screenshot, the caret hidden, device scale 1, and a wait for web fonts and two animation
  frames after the network is idle, so the same page renders the same pixels twice.
* ``mask``: CSS selectors whose boxes are painted over in the screenshot (clocks, random data).
* ``max_height``: clip a full-page screenshot to this many pixels (keeps comparisons bounded).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PROBE = """
(selectors) => {
  const out = [];
  const seen = new Set();
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      const r = el.getBoundingClientRect();
      if (r.width < 2 || r.height < 2) continue;
      const s = getComputedStyle(el);
      if (s.visibility === 'hidden' || s.display === 'none') continue;
      const key = [sel, s.color, s.backgroundColor, s.borderRadius, s.fontSize].join('|');
      if (seen.has(key)) continue;
      seen.add(key);
      out.push({selector: sel, text: (el.innerText || '').trim().slice(0, 60),
        color: s.color, background: s.backgroundColor, radius: s.borderRadius,
        font_family: s.fontFamily.slice(0, 80), font_size: s.fontSize, font_weight: s.fontWeight,
        classes: (el.getAttribute('class') || '').slice(0, 200)});
      if (out.length >= 60) return out;
    }
  }
  return out;
}
"""


def _wait_ready(url: str, timeout: float, server: subprocess.Popen[bytes]) -> str | None:
    deadline = time.monotonic() + timeout
    last = "no answer"
    while time.monotonic() < deadline:
        if server.poll() is not None:
            return f"the server exited with code {server.returncode} before it answered"
        try:
            with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310 - localhost
                if response.status < 500:
                    return None
                last = f"HTTP {response.status}"
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return None
            last = f"HTTP {exc.code}"
        except (urllib.error.URLError, OSError) as exc:
            last = str(exc)[:200]
        time.sleep(2)
    return f"the server did not answer within {int(timeout)} s ({last})"


def _tail(path: Path, chars: int = 3000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-chars:]
    except OSError:
        return ""


def main(request_path: str) -> int:
    request = json.loads(Path(request_path).read_text(encoding="utf-8"))
    out = Path(request["out_dir"])
    out.mkdir(parents=True, exist_ok=True)
    pages: list[object] = []
    manifest: dict[str, object] = {"pages": pages, "error": None}
    log_path = out / "server.log"
    env = {**os.environ, **{str(k): str(v) for k, v in (request.get("env") or {}).items()}}
    port = int(request.get("port", 3000))
    with log_path.open("wb") as log:
        server = subprocess.Popen(  # noqa: S603 - the configured start command, argv form
            request["start"],
            cwd="/workspace",
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        problem = _wait_ready(
            f"http://127.0.0.1:{port}{request.get('ready_path', '/')}",
            float(request.get("start_timeout", 240)),
            server,
        )
        if problem:
            manifest["error"] = problem
            manifest["server_log_tail"] = _tail(log_path)
            return _write(out, manifest)
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
            )
            try:
                for item in request["routes"]:
                    for width, height in request.get("viewports", [[375, 812], [1280, 800]]):
                        pages.append(
                            _capture(browser, request, port, item, int(width), int(height), out)
                        )
            finally:
                browser.close()
        manifest["server_log_tail"] = _tail(log_path, 1500)
        return _write(out, manifest)
    except Exception as exc:  # noqa: BLE001 - reported in the manifest, never a crash
        manifest["error"] = f"{type(exc).__name__}: {str(exc)[:500]}"
        manifest["server_log_tail"] = _tail(log_path)
        return _write(out, manifest)
    finally:
        try:
            os.killpg(server.pid, signal.SIGTERM)
            server.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(server.pid, signal.SIGKILL)
            except OSError:
                pass


MAX_MASKS = 20
SETTLE_SCRIPT = (
    "async () => { if (document.fonts && document.fonts.ready) { await document.fonts.ready; } "
    "await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))); }"
)


def _capture(browser, request, port, item, width, height, out):  # type: ignore[no-untyped-def]
    stable = bool(request.get("stable"))
    context = None
    if stable:
        context = browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=1,
            reduced_motion="reduce",
        )
        page = context.new_page()
    else:
        page = browser.new_page(viewport={"width": width, "height": height})
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {str(exc)[:300]}"))
    page.on(
        "console",
        lambda msg: errors.append(f"console: {msg.text[:300]}") if msg.type == "error" else None,
    )
    record: dict[str, object] = {
        "id": item["id"],
        "route": item["route"],
        "viewport": [width, height],
    }
    try:
        response = page.goto(
            f"http://127.0.0.1:{port}{item['route']}",
            wait_until="networkidle",
            timeout=int(request.get("page_timeout", 120)) * 1000,
        )
        if stable:
            page.evaluate(SETTLE_SCRIPT)
        page.wait_for_timeout(500)
        record["status"] = response.status if response is not None else None
        record["overflow_x"] = page.evaluate(
            "document.documentElement.scrollWidth > window.innerWidth + 1"
        )
        record["text_chars"] = page.evaluate("(document.body.innerText || '').trim().length")
        record["elements"] = page.evaluate(
            PROBE, request.get("probe_selectors", ["h1", "h2", "a", "button", "p"])
        )
        shot = out / f"{item['id']}-{width}x{height}.png"
        options: dict[str, object] = {"path": str(shot), "full_page": True}
        if stable:
            options.update(animations="disabled", caret="hide")
        wanted = (request.get("mask") or [])[:MAX_MASKS]
        masks = [str(s)[:200] for s in wanted if isinstance(s, str)]
        if masks:
            options["mask"] = [page.locator(selector) for selector in masks]
        limit = request.get("max_height")
        if isinstance(limit, int) and limit > 0:
            full = page.evaluate("document.documentElement.scrollHeight")
            if isinstance(full, int) and full > limit:
                options["clip"] = {"x": 0, "y": 0, "width": width, "height": limit}
                record["clipped"] = True
        page.screenshot(**options)
        record["screenshot"] = shot.name
    except Exception as exc:  # noqa: BLE001
        record["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    record["console_errors"] = errors[:20]
    page.close()
    if context is not None:
        context.close()
    return record


def _write(out: Path, manifest: dict[str, object]) -> int:
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
        print(__doc__)
        raise SystemExit(0)
    raise SystemExit(main(sys.argv[1]))
