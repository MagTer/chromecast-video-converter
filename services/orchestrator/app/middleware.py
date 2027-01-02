import logging
import uuid
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .context import set_request_id

LOGGER = logging.getLogger("orchestrator.security")

_DEFAULT_PORTS = {"http": 80, "https": 443}

# This GET claims a job for a worker, so it needs more than the other reads.
_CLAIM_PATH = "/api/jobs/next"


def _origin_matches_host(origin: str, host: str) -> bool:
    try:
        source, target = urlsplit(origin), urlsplit(f"//{host}")
        default = _DEFAULT_PORTS.get(source.scheme)
        if default is None or not source.hostname:
            return False
        return (source.hostname, source.port or default) == (
            target.hostname,
            target.port or default,
        )
    except ValueError:  # unparsable port or IPv6 literal
        return False


def _from_other_origin(headers: Headers) -> bool:
    """True when a browser says the request comes from another origin.

    Clients that are not browsers send neither header. Sec-Fetch-Site wins over
    the Host comparison because a proxy may rewrite Host; a page cannot set it.
    """
    origin = headers.get("origin")
    if origin == "null":
        return True
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site not in {"same-origin", "none"}
    return origin is not None and not _origin_matches_host(origin, headers.get("host", ""))


def _anonymous_browser_claim(path: str, headers: Headers) -> bool:
    """A browser claiming a job without showing that the dashboard's origin asks.

    Over plain HTTP, <img> and followed links send neither Origin nor
    Sec-Fetch-Site, which would pass for a worker. They do send a browser
    User-Agent, which a page cannot change on such requests. Every browser
    engine's names Gecko; PowerShell's starts "Mozilla/" too but does not.
    """
    # Trailing "/" is redirected to the route, and the route's pattern also
    # matches with a trailing newline.
    if path.rstrip("/\n") != _CLAIM_PATH or "Gecko" not in headers.get("user-agent", ""):
        return False
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site != "same-origin"
    return "origin" not in headers


def _refusing_frames(send: Send) -> Send:
    """Let no page from another origin frame a response.

    A click in a framed dashboard is sent by the dashboard itself, so the origin
    check cannot tell it apart. Only frame-ancestors is set: other CSP
    directives could block the dashboard's own scripts and styles.
    """

    async def send_with_headers(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = MutableHeaders(scope=message)
            headers["Content-Security-Policy"] = "frame-ancestors 'self'"
            headers["X-Frame-Options"] = "SAMEORIGIN"
        await send(message)

    return send_with_headers


class SameOriginMiddleware:
    """Refuse other origins before any handler runs.

    Pure ASGI, so that it covers WebSocket handshakes too. The dashboard page and
    its static files stay readable, so a link to the dashboard keeps working.
    Everything under /api/ is refused whatever the method: GET /api/jobs/next
    claims a job. Host is not checked against a list of names, so that the
    dashboard works under whatever name or address it is opened with.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http":
            send = _refusing_frames(send)
        method = scope.get("method", "WEBSOCKET")
        path = scope["path"]
        page_read = method in {"GET", "HEAD"} and not path.startswith("/api/")
        headers = Headers(scope=scope)
        refused = _from_other_origin(headers) or _anonymous_browser_claim(path, headers)
        if page_read or not refused:
            await self.app(scope, receive, send)
            return
        LOGGER.warning(
            "Refused %s %r from another or unstated origin (Origin=%r, Sec-Fetch-Site=%r, Host=%r)",
            method,
            path[:200],
            headers.get("origin", "")[:200],
            headers.get("sec-fetch-site", "")[:50],
            headers.get("host", "")[:200],
        )
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        response = JSONResponse(
            {"detail": "Request from another or unstated origin"}, status_code=403
        )
        await response(scope, receive, send)


class RequestIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        set_request_id(request_id)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response
