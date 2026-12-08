"""Local / Tailnet-only read-only Web Console for the device broker.

No Google OIDC login or public Funnel exposure: access is restricted to loopback
(127.0.0.1) or private Tailnet Serve. The broker is read with a local read-only
key; nothing here can mutate device or job state.
"""

import json
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx2
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import WebUISettings
from .models import BuildLogRequest
from .webui_assets import APP_CSS, APP_JS, page
from .webui_font import PIP_FONT_WOFF2

logger = logging.getLogger("esp_device_broker.webui")

MAX_BODY = 4096
MAX_EVENT = 1024 * 1024
BROKER_TIMEOUT = 10.0
ROUTES = frozenset(
    {
        "/",
        "/static/app.js",
        "/static/app.css",
        "/static/pip.woff2",
        "/api/state",
        "/api/timeline",
        "/api/events",
        "/api/job-logs",
    }
)
SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; font-src 'self'; base-uri 'none'; form-action 'self'; "
        "frame-ancestors 'none'"
    ),
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
    "cache-control": "no-store",
}


class BrokerReader:
    """Read-only HTTP client for the loopback broker's /operator/* routes."""

    def __init__(self, base_url: str, token: str, http: httpx2.AsyncClient | None = None) -> None:
        self._base = base_url.rstrip("/")
        self.credential = token
        self._http = http or httpx2.AsyncClient(
            timeout=httpx2.Timeout(connect=5.0, read=BROKER_TIMEOUT, write=10.0, pool=5.0),
            trust_env=False,
            follow_redirects=False,
        )

    def _headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.credential}"}

    async def get(self, path: str) -> tuple[int, dict[str, Any]]:
        try:
            response = await self._http.get(self._base + path, headers=self._headers())
        except httpx2.HTTPError:
            return 502, {"ok": False, "error": "broker_unavailable"}
        if response.status_code in (401, 403):
            return 502, {"ok": False, "error": "broker_key_rejected"}
        try:
            data = response.json()
        except ValueError:
            return 502, {"ok": False, "error": "broker_invalid_response"}
        if not isinstance(data, dict):
            return 502, {"ok": False, "error": "broker_invalid_response"}
        return response.status_code, data

    async def post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            response = await self._http.post(self._base + path, headers=self._headers(), json=body)
        except httpx2.HTTPError:
            return 502, {"ok": False, "error": "broker_unavailable"}
        if response.status_code in (401, 403):
            return 502, {"ok": False, "error": "broker_key_rejected"}
        try:
            data = response.json()
        except ValueError:
            return 502, {"ok": False, "error": "broker_invalid_response"}
        if not isinstance(data, dict):
            return 502, {"ok": False, "error": "broker_invalid_response"}
        return response.status_code, data

    async def probe(self, path: str) -> int | None:
        try:
            response = await self._http.get(self._base + path, headers=self._headers())
            return response.status_code
        except httpx2.HTTPError:
            return None

    async def events(
        self,
    ) -> tuple[int, AsyncIterator[bytes] | dict[str, Any], Callable[[], Awaitable[None]]]:
        req = self._http.build_request(
            "GET", self._base + "/operator/events", headers=self._headers()
        )
        try:
            response = await self._http.send(req, stream=True)
        except httpx2.HTTPError:
            return 502, {"ok": False, "error": "broker_unavailable"}, _nothing
        if response.status_code != 200:
            await response.aclose()
            err = (
                "broker_key_rejected"
                if response.status_code in (401, 403)
                else "broker_unavailable"
            )
            return 502, {"ok": False, "error": err}, _nothing
        return 200, response.aiter_bytes(), response.aclose

    async def aclose(self) -> None:
        await self._http.aclose()


async def _nothing() -> None:
    return None


class _Guard:
    def __init__(self, app: ASGIApp, ui: "WebUI") -> None:
        self.app = app
        self.ui = ui

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        status_holder = {"status": 0}

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.decode("latin-1").lower() not in SECURITY_HEADERS
                ]
                headers += [(k.encode(), v.encode()) for k, v in SECURITY_HEADERS.items()]
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        finally:
            route = path if path in ROUTES else "other"
            logger.info(
                "webui_access %s %s %s", scope.get("method", "?"), route, status_holder["status"]
            )


class WebUI:
    def __init__(
        self,
        settings: WebUISettings,
        broker: BrokerReader,
        *,
        withheld: tuple[str, ...] = (),
    ) -> None:
        self.settings = settings
        self.broker = broker
        self._withheld = tuple(value.encode() for value in withheld if value)
        self._csrf = secrets.token_urlsafe(24)
        self._allowed_hosts = {
            f"127.0.0.1:{settings.port}",
            "127.0.0.1",
            f"localhost:{settings.port}",
            "localhost",
        }

    def _leaks(self, data: bytes) -> bool:
        return any(value in data for value in self._withheld)

    def _reply(self, payload: dict[str, Any], status: int) -> Response:
        if self._leaks(json.dumps(payload).encode()) or self._leaks(
            json.dumps(payload, ensure_ascii=False).encode()
        ):
            logger.error("webui_response_withheld")
            return JSONResponse({"ok": False, "error": "response_withheld"}, 502)
        return JSONResponse(payload, status)

    async def index(self, _request: Request) -> Response:
        return HTMLResponse(page(self._csrf))

    async def script(self, _request: Request) -> Response:
        return Response(APP_JS, media_type="text/javascript; charset=utf-8")

    async def style(self, _request: Request) -> Response:
        return Response(APP_CSS, media_type="text/css; charset=utf-8")

    async def font(self, _request: Request) -> Response:
        return Response(PIP_FONT_WOFF2, media_type="font/woff2")

    async def state(self, _request: Request) -> Response:
        status, payload = await self.broker.get("/operator/state")
        return self._reply(payload, status)

    async def timeline(self, _request: Request) -> Response:
        status, payload = await self.broker.get("/operator/timeline")
        return self._reply(payload, status)

    async def job_logs(self, request: Request) -> Response:
        token = request.headers.get("x-csrf-token", "")
        if not secrets.compare_digest(token, self._csrf):
            return JSONResponse({"error": "forbidden"}, 403)
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
            return JSONResponse({"error": "invalid_request"}, 400)
        body = await _bounded_body(request)
        try:
            parsed = BuildLogRequest.model_validate_json(body)
        except (ValidationError, ValueError):
            return JSONResponse({"error": "invalid_request"}, 400)
        status, payload = await self.broker.post(
            "/operator/job-logs", parsed.model_dump(mode="json")
        )
        return self._reply(payload, status)

    async def events(self, _request: Request) -> Response:
        status, stream, close = await self.broker.events()
        if not isinstance(stream, AsyncIterator):
            return self._reply(stream, status)

        async def body() -> AsyncIterator[bytes]:
            pending = b""
            try:
                async for chunk in stream:
                    pending += chunk.replace(b"\r\n", b"\n")
                    if len(pending) > MAX_EVENT:
                        logger.error("webui_event_too_large")
                        return
                    while b"\n\n" in pending:
                        event, pending = pending.split(b"\n\n", 1)
                        if self._leaks(event):
                            logger.error("webui_response_withheld")
                            return
                        if event.startswith(b":"):
                            event = b'data: {"ok":true,"kind":"heartbeat"}'
                        yield event + b"\n\n"
            finally:
                await close()

        return StreamingResponse(body(), media_type="text/event-stream; charset=utf-8")

    def app(self) -> ASGIApp:
        routes = [
            Route("/", self.index, methods=["GET"]),
            Route("/static/app.js", self.script, methods=["GET"]),
            Route("/static/app.css", self.style, methods=["GET"]),
            Route("/static/pip.woff2", self.font, methods=["GET"]),
            Route("/api/state", self.state, methods=["GET"]),
            Route("/api/timeline", self.timeline, methods=["GET"]),
            Route("/api/events", self.events, methods=["GET"]),
            Route("/api/job-logs", self.job_logs, methods=["POST"]),
        ]
        starlette = Starlette(routes=routes)
        starlette.router.redirect_slashes = False
        return _Guard(starlette, self)


async def _bounded_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY:
            return b""
    return bytes(body)


def create_webui_app(settings: WebUISettings, broker: BrokerReader) -> tuple[ASGIApp, WebUI]:
    ui = WebUI(settings, broker, withheld=(broker.credential,))
    return ui.app(), ui
