"""The viewer's HTTP server: loopback only, token protected, read only.

Everything here is about not being a hole in the operator's machine:

* it binds ``127.0.0.1`` on a port the OS chooses, and refuses to start rather than fall back;
* every request needs the per-process token (a cookie, set once from the URL the CLI prints),
  compared in constant time;
* the ``Host`` header must be ``127.0.0.1:<port>`` or ``localhost:<port>`` (DNS rebinding), and an
  ``Origin`` header, when present, must be the viewer itself;
* only ``GET`` and ``HEAD`` exist, so no page can change anything;
* every response carries a strict Content-Security-Policy, ``nosniff``, ``no-referrer`` and
  ``no-store``; the page is static files shipped with this package, and all repository content
  arrives as JSON that the page draws with ``textContent``;
* nothing in a request is turned into a file path: static files are a fixed allow-list read at
  start-up, ids are parsed as UUIDs, a diff ``path`` is only compared with the changed-file list;
* errors are a short JSON message, never a traceback, and request logging leaves out the query (the
  token).
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import uuid
from collections.abc import Callable
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.factory_common.review_viewer.backend import BadRequest, NotFound, ViewerBackend

logger = get_logger("factory.review_viewer")

HOST = "127.0.0.1"
COOKIE_NAME = "factory_viewer"
STATIC_DIR = Path(__file__).resolve().parent / "static"
#: ``/static/<name>`` -> (file in ``static/``, content type). Nothing else is ever served.
STATIC_FILES: dict[str, tuple[str, str]] = {
    "viewer.js": ("viewer.js", "text/javascript; charset=utf-8"),
    "viewer.css": ("viewer.css", "text/css; charset=utf-8"),
}
INDEX_FILE = "index.html"
SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
DEFAULT_LIMIT = 500
REQUEST_TIMEOUT_SECONDS = 15
MAX_QUERY_FIELDS = 12

_UUID_SEGMENT = "[0-9a-fA-F-]{32,36}"


def _parse_uuid(text: str) -> uuid.UUID:
    try:
        return uuid.UUID(text)
    except ValueError:
        raise NotFound("not found") from None


def _first(query: dict[str, list[str]], name: str, default: str | None = None) -> str:
    values = query.get(name)
    if values:
        return values[0]
    if default is None:
        raise BadRequest(f"{name} is required")
    return default


def _int(query: dict[str, list[str]], name: str, default: int | None = None) -> int:
    raw = _first(query, name, None if default is None else str(default))
    try:
        return int(raw)
    except ValueError:
        raise BadRequest(f"{name} must be a number") from None


class ViewerServer:
    """Start with ``start()`` (returns the base URL), stop with ``stop()``; share ``url_for``."""

    def __init__(
        self,
        backend: ViewerBackend,
        *,
        token: str | None = None,
        host: str = HOST,
        static_dir: Path = STATIC_DIR,
    ) -> None:
        if host != HOST:
            raise ValueError("the review viewer only listens on 127.0.0.1")
        self._backend = backend
        self._token = token or secrets.token_urlsafe(32)
        self._host = host
        self._static_dir = static_dir
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._assets: dict[str, bytes] = {}

    # ----- lifecycle --------------------------------------------------------------------------

    @property
    def port(self) -> int:
        if self._httpd is None:
            raise RuntimeError("the viewer is not running")
        return int(self._httpd.server_address[1])

    @property
    def running(self) -> bool:
        return self._httpd is not None

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self.port}"

    def start(self) -> str:
        """Bind, load the page and begin serving on a background thread; returns the base URL."""
        if self._httpd is not None:
            return self.base_url
        self._load_assets()
        handler = _make_handler(self)
        httpd = ThreadingHTTPServer((self._host, 0), handler)  # port 0: the OS chooses
        httpd.daemon_threads = True
        self._httpd = httpd
        self._thread = threading.Thread(
            target=httpd.serve_forever, name="review-viewer", daemon=True
        )
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is None:
            return
        httpd.shutdown()
        httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _load_assets(self) -> None:
        names = {INDEX_FILE, *(file for file, _ in STATIC_FILES.values())}
        assets: dict[str, bytes] = {}
        for name in names:
            path = self._static_dir / name
            try:
                assets[name] = path.read_bytes()
            except OSError as exc:
                raise RuntimeError(f"the review viewer's page is missing: {name}") from exc
        self._assets = assets

    # ----- links ------------------------------------------------------------------------------

    def _with_token(self, path: str) -> str:
        return f"{self.base_url}{path}?{urlencode({'token': self._token})}"

    def url_for(self, workflow_id: uuid.UUID | str) -> str:
        """The link to a workflow's page, with the token the browser exchanges for a cookie."""
        return self._with_token(f"/w/{workflow_id}")

    def compare_url(self, version_id: uuid.UUID | str, other_id: uuid.UUID | str) -> str:
        return self._with_token(f"/compare/{version_id}/{other_id}")

    # ----- what the handler may use -----------------------------------------------------------

    @property
    def token(self) -> str:
        return self._token

    def token_matches(self, candidate: str) -> bool:
        return hmac.compare_digest(candidate.encode("utf-8"), self._token.encode("utf-8"))

    def allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def allowed_origins(self) -> set[str]:
        return {f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"}

    @property
    def backend(self) -> ViewerBackend:
        return self._backend

    def asset(self, name: str) -> bytes:
        return self._assets[name]


Route = Callable[..., tuple[Any, dict[str, str]]]


_PAGE_ROUTES = [
    re.compile(r"/"),
    re.compile(rf"/w/({_UUID_SEGMENT})"),
    re.compile(rf"/compare/({_UUID_SEGMENT})/({_UUID_SEGMENT})"),
]
_WORKFLOW_ROUTE = re.compile(rf"/api/workflows/({_UUID_SEGMENT})")
_FILES_ROUTE = re.compile(rf"/api/workflows/({_UUID_SEGMENT})/files")
_DIFF_ROUTE = re.compile(rf"/api/workflows/({_UUID_SEGMENT})/diff")
_CFILES_ROUTE = re.compile(rf"/api/versions/({_UUID_SEGMENT})/compare/({_UUID_SEGMENT})/files")
_CDIFF_ROUTE = re.compile(rf"/api/versions/({_UUID_SEGMENT})/compare/({_UUID_SEGMENT})/diff")
_STATIC_ROUTE = re.compile(r"/static/([A-Za-z0-9._-]{1,64})")
_SHOTS_ROUTE = re.compile(rf"/api/workflows/({_UUID_SEGMENT})/shots")
_CSHOTS_ROUTE = re.compile(rf"/api/versions/({_UUID_SEGMENT})/compare/({_UUID_SEGMENT})/shots")
_SHOT_FILE_ROUTE = re.compile(
    rf"/shots/({_UUID_SEGMENT})/([0-9]{{1,4}})/([0-9a-f]{{16}}-[0-9]{{3,4}}x[0-9]{{3,4}}-(?:before|after|diff)\.png)"
)


class _ViewerHandler(BaseHTTPRequestHandler):
    """The request handler; ``_make_handler`` binds it to one ``ViewerServer``."""

    viewer: ViewerServer
    server_version = "FactoryViewer"
    sys_version = ""
    timeout = REQUEST_TIMEOUT_SECONDS

    # ----- logging: never the query, which holds the token ------------------------------

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        logger.debug("viewer: %s", format % args if args else format)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        path = urlsplit(self.path).path
        logger.debug("viewer: %s %s -> %s", self.command, path[:200], code)

    # ----- responses --------------------------------------------------------------------

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data: Any, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", headers)

    def _error(
        self, status: int, code: str, message: str, headers: dict[str, str] | None = None
    ) -> None:
        self._json(status, {"error": code, "message": message}, headers)

    # ----- the checks every request passes ----------------------------------------------

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host in self.viewer.allowed_hosts()

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        return origin is None or origin.strip().lower() in self.viewer.allowed_origins()

    def _cookie_ok(self) -> bool:
        raw = self.headers.get("Cookie")
        if not raw:
            return False
        try:
            cookie = SimpleCookie()
            cookie.load(raw)
        except Exception:  # noqa: BLE001 - a malformed cookie is simply not authenticated
            return False
        morsel = cookie.get(COOKIE_NAME)
        return morsel is not None and self.viewer.token_matches(morsel.value)

    # ----- verbs ------------------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch()

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch()

    def _refuse_method(self) -> None:
        if not self._host_ok():
            self._error(HTTPStatus.MISDIRECTED_REQUEST, "misdirected", "Unknown host.")
            return
        self._error(
            HTTPStatus.METHOD_NOT_ALLOWED,
            "method_not_allowed",
            "The viewer is read-only.",
            {"Allow": "GET, HEAD"},
        )

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse_method  # noqa: N815

    # ----- routing ----------------------------------------------------------------------

    def _dispatch(self) -> None:
        if not self._host_ok():
            self._error(HTTPStatus.MISDIRECTED_REQUEST, "misdirected", "Unknown host.")
            return
        parts = urlsplit(self.path)
        try:
            path = unquote(parts.path, errors="strict")
        except UnicodeDecodeError:
            self._error(HTTPStatus.BAD_REQUEST, "bad_request", "Bad path.")
            return
        if "\x00" in path or "\\" in path:
            self._error(HTTPStatus.BAD_REQUEST, "bad_request", "Bad path.")
            return
        query = (
            parse_qs(parts.query, keep_blank_values=True, max_num_fields=MAX_QUERY_FIELDS)
            if parts.query
            else {}
        )

        is_page = any(route.fullmatch(path) for route in _PAGE_ROUTES)
        if not self._cookie_ok():
            if is_page and query.get("token") and self.viewer.token_matches(query["token"][0]):
                self._start_session(path, query)
                return
            self._error(
                HTTPStatus.UNAUTHORIZED,
                "unauthorized",
                "Open the link the factory printed in the terminal.",
            )
            return
        try:
            self._route(path, query, is_page)
        except NotFound as exc:
            self._error(HTTPStatus.NOT_FOUND, "not_found", str(exc) or "Not found.")
        except BadRequest as exc:
            self._error(HTTPStatus.BAD_REQUEST, "bad_request", str(exc))
        except Exception:  # noqa: BLE001 - never a traceback on the page
            logger.exception("viewer: request failed")
            self._error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal",
                "The viewer could not answer that request.",
            )

    def _start_session(self, path: str, query: dict[str, list[str]]) -> None:
        """Exchange the token in the URL for a cookie, then drop it from the address bar."""
        rest = {k: v for k, v in query.items() if k != "token"}
        location = quote(path, safe="/-_.~") + ("?" + urlencode(rest, doseq=True) if rest else "")
        self._send(
            HTTPStatus.FOUND,
            b"",
            "text/plain; charset=utf-8",
            {
                "Location": location,
                "Set-Cookie": (
                    f"{COOKIE_NAME}={self.viewer.token}; HttpOnly; SameSite=Strict; Path=/"
                ),
            },
        )

    def _route(self, path: str, query: dict[str, list[str]], is_page: bool) -> None:
        if is_page:
            self._send(HTTPStatus.OK, self.viewer.asset(INDEX_FILE), "text/html; charset=utf-8")
            return
        static = _STATIC_ROUTE.fullmatch(path)
        if static:
            entry = STATIC_FILES.get(static.group(1))
            if entry is None:
                raise NotFound("Not found.")
            self._send(HTTPStatus.OK, self.viewer.asset(entry[0]), entry[1])
            return
        image = _SHOT_FILE_ROUTE.fullmatch(path)
        if image:
            png = self.viewer.backend.shot_file(
                _parse_uuid(image.group(1)), int(image.group(2)), image.group(3)
            )
            self._send(HTTPStatus.OK, png, "image/png")
            return
        if not path.startswith("/api/"):
            raise NotFound("Not found.")
        if not self._origin_ok():
            self._error(HTTPStatus.FORBIDDEN, "forbidden", "Cross-site request refused.")
            return
        backend = self.viewer.backend
        if match := _FILES_ROUTE.fullmatch(path):
            wf = _parse_uuid(match.group(1))
            data = backend.files(wf, _int(query, "iteration"), _first(query, "against", "base"))
            self._json(HTTPStatus.OK, data)
        elif match := _DIFF_ROUTE.fullmatch(path):
            wf = _parse_uuid(match.group(1))
            data = backend.file_diff(
                wf,
                _int(query, "iteration"),
                _first(query, "against", "base"),
                _first(query, "path"),
                _int(query, "offset", 0),
                _int(query, "limit", DEFAULT_LIMIT),
            )
            self._json(HTTPStatus.OK, data)
        elif match := _SHOTS_ROUTE.fullmatch(path):
            data = backend.shots(_parse_uuid(match.group(1)), _int(query, "iteration"))
            self._json(HTTPStatus.OK, data)
        elif match := _CSHOTS_ROUTE.fullmatch(path):
            data = backend.compare_shots(_parse_uuid(match.group(1)), _parse_uuid(match.group(2)))
            self._json(HTTPStatus.OK, data)
        elif match := _CFILES_ROUTE.fullmatch(path):
            data = backend.compare_files(_parse_uuid(match.group(1)), _parse_uuid(match.group(2)))
            self._json(HTTPStatus.OK, data)
        elif match := _CDIFF_ROUTE.fullmatch(path):
            data = backend.compare_diff(
                _parse_uuid(match.group(1)),
                _parse_uuid(match.group(2)),
                _first(query, "path"),
                _int(query, "offset", 0),
                _int(query, "limit", DEFAULT_LIMIT),
            )
            self._json(HTTPStatus.OK, data)
        elif match := _WORKFLOW_ROUTE.fullmatch(path):
            self._workflow(_parse_uuid(match.group(1)))
        else:
            raise NotFound("Not found.")

    def _workflow(self, workflow_id: uuid.UUID) -> None:
        """The summary, with an ETag so a polling page costs almost nothing."""
        backend = self.viewer.backend
        current = backend.etag(workflow_id)
        quoted = f'"{current}"'
        if self.headers.get("If-None-Match") == quoted:
            self._send(HTTPStatus.NOT_MODIFIED, b"", "application/json", {"ETag": quoted})
            return
        data = backend.workflow(workflow_id)
        self._json(HTTPStatus.OK, data, {"ETag": f'"{data.get("etag", current)}"'})


def _make_handler(viewer: ViewerServer) -> type[BaseHTTPRequestHandler]:
    """A handler class bound to ``viewer`` (``ThreadingHTTPServer`` wants a class)."""
    return type("Handler", (_ViewerHandler,), {"viewer": viewer})
