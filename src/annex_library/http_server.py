"""Persistent Streamable HTTP transport for the Annex Library MCP service."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import json
import signal
import socket
import sys
import threading
from collections.abc import Iterator
from typing import TYPE_CHECKING

import anyio
import uvicorn
import uvicorn.server
from mcp.server.transport_security import (
    TransportSecurityMiddleware,
    TransportSecuritySettings,
)
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .config import HttpConfig, MaintenanceConfig, is_loopback_host
from .refresh import IndexManager
from .server import SERVICE_NAME, status_payload

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer


class _BearerAuthMiddleware:
    """Pure ASGI Bearer-token gate that leaves ASGI lifespan events untouched."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") == "/health":
            await self.app(scope, receive, send)
            return

        authorization_values = [
            value
            for key, value in scope.get("headers", [])
            if key.lower() == b"authorization"
        ]
        valid = False
        if len(authorization_values) == 1:
            try:
                authorization = authorization_values[0].decode("ascii")
            except UnicodeDecodeError:
                authorization = None
            if authorization is not None:
                parts = authorization.split()
                if len(parts) == 2 and parts[0].lower() == "bearer":
                    valid = hmac.compare_digest(
                        parts[1].encode("utf-8"), self.token.encode("utf-8")
                    )
        if not valid:
            body = json.dumps(
                {
                    "error": {
                        "code": "unauthorized",
                        "message": "Valid Bearer token required",
                    }
                }
            ).encode("utf-8")
            headers = [
                (b"content-type", b"application/json"),
                (b"www-authenticate", b'Bearer realm="annex-library"'),
                (b"content-length", str(len(body)).encode("ascii")),
            ]
            await send(
                {"type": "http.response.start", "status": 401, "headers": headers}
            )
            await send({"type": "http.response.body", "body": body})
            return

        await self.app(scope, receive, send)


class _HostOriginSecurityMiddleware:
    """Apply MCP Host/Origin DNS-rebinding checks to every HTTP route."""

    def __init__(self, app: ASGIApp, settings: TransportSecuritySettings) -> None:
        self.app = app
        self._security = TransportSecurityMiddleware(settings)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        response = await self._security.validate_request(Request(scope), is_post=False)
        if response is not None:
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _bracketed_host(host: str) -> str:
    candidate = host.strip()
    if candidate.lower() == "localhost":
        return "localhost"
    if candidate.startswith("[") and candidate.endswith("]"):
        inner = candidate[1:-1].strip()
        nozone = inner.split("%", 1)[0]
        try:
            ipaddress.IPv6Address(nozone)
        except ValueError:
            return candidate
        candidate = nozone
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    if ":" in candidate and not candidate.startswith("["):
        return f"[{candidate}]"
    return candidate


def _loopback_transport_security(host: str) -> TransportSecuritySettings:
    """Return explicit DNS-rebinding settings for any loopback host variant."""
    normalized = _bracketed_host(host)
    allowed_hosts = [
        "127.0.0.1:*",
        "127.0.0.1",
        "localhost:*",
        "localhost",
        "[::1]:*",
        "[::1]",
        f"{normalized}:*",
        normalized,
    ]
    allowed_origins = [
        "http://127.0.0.1:*",
        "http://127.0.0.1",
        "http://localhost:*",
        "http://localhost",
        "http://[::1]:*",
        "http://[::1]",
        f"http://{normalized}:*",
        f"http://{normalized}",
    ]
    raw = host.strip()
    if raw and raw != normalized and (":" not in raw or raw.startswith("[")):
        allowed_hosts.extend([f"{raw}:*", raw])
        allowed_origins.extend([f"http://{raw}:*", f"http://{raw}"])
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(dict.fromkeys(allowed_hosts)),
        allowed_origins=list(dict.fromkeys(allowed_origins)),
    )


class _GracefulUvicornServer(uvicorn.Server):
    """Uvicorn server that returns normally after SIGINT or SIGTERM."""

    def __init__(
        self,
        config: uvicorn.Config,
        *,
        startup_warning: str | None = None,
        startup_message: str | None = None,
    ) -> None:
        super().__init__(config)
        self._startup_warning = startup_warning
        self._startup_message = startup_message

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        # Signals can only be listened to from the main thread.
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        original_handlers = {
            sig: signal.signal(sig, self.handle_exit)
            for sig in uvicorn.server.HANDLED_SIGNALS
        }
        try:
            yield
        finally:
            for sig, handler in original_handlers.items():
                signal.signal(sig, handler)
        # Deliberately do not re-raise captured signals: serve() returns
        # normally so server_main()'s finally block stops the manager and the
        # process exits with status 0.

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self._startup_warning:
            print(self._startup_warning, file=sys.stderr)
        if self._startup_message:
            print(self._startup_message, file=sys.stderr)


def build_http_app(
    server: MCPServer, manager: IndexManager, http_config: HttpConfig
) -> ASGIApp:
    """Build the Streamable HTTP ASGI app with health, status and optional auth."""
    http_config.check()
    security_settings: TransportSecuritySettings | None = None
    if is_loopback_host(http_config.host):
        security_settings = _loopback_transport_security(http_config.host)
    starlette_app = server.streamable_http_app(
        streamable_http_path=http_config.path,
        json_response=http_config.json_response,
        stateless_http=http_config.stateless,
        session_idle_timeout=http_config.session_idle_timeout,
        transport_security=security_settings,
        host=http_config.host,
    )

    async def health(_request) -> JSONResponse:
        ready, last_error = manager.health_snapshot()
        return JSONResponse(
            {
                "status": "ok" if ready else "degraded",
                "service": SERVICE_NAME,
                "version": __version__,
                "transport": "streamable-http",
                "ready": ready,
                "has_error": last_error is not None,
            },
            status_code=200 if ready else 503,
        )

    async def status(_request) -> JSONResponse:
        payload = await anyio.to_thread.run_sync(status_payload, manager)
        return JSONResponse(payload)

    starlette_app.router.routes.append(Route("/health", endpoint=health, methods=["GET"]))
    starlette_app.router.routes.append(Route("/status", endpoint=status, methods=["GET"]))

    app: ASGIApp = starlette_app
    if http_config.token:
        app = _BearerAuthMiddleware(app, http_config.token)
    if security_settings is not None:
        app = _HostOriginSecurityMiddleware(app, security_settings)
    return app


def _listening_url(http_config: HttpConfig) -> str:
    host = http_config.host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{http_config.port}{http_config.path}"


def _maintenance_summary(config: MaintenanceConfig) -> str:
    parts: list[str] = []
    if config.sync_enabled:
        bits: list[str] = []
        if config.sync_interval is not None:
            bits.append(f"interval={config.sync_interval:g}s")
        if config.sync_on_write:
            bits.append(f"on_write_debounce={config.sync_debounce:g}s")
        if config.sync_content_remote:
            bits.append(f"content_remote={config.sync_content_remote}")
        if config.sync_get:
            bits.append("get")
        parts.append("sync(" + ",".join(bits) + ")")
    if config.budget_enabled:
        bits = [
            f"budget={config.budget_gib:g}GiB",
            f"mode={config.budget_mode}",
            f"interval={config.budget_interval:g}s",
        ]
        if config.effective_budget_remote:
            bits.append(f"require_remote={config.effective_budget_remote}")
        if config.budget_dry_run:
            bits.append("dry_run")
        parts.append("budget(" + ",".join(bits) + ")")
    return "+".join(parts)


_MAINTENANCE_CONFIG_UNSET = object()


async def run_http_server_async(
    server: MCPServer,
    manager: IndexManager,
    http_config: HttpConfig,
    maintenance_config: MaintenanceConfig | None | object = _MAINTENANCE_CONFIG_UNSET,
) -> None:
    http_config.check()
    if maintenance_config is _MAINTENANCE_CONFIG_UNSET:
        maintenance_config = MaintenanceConfig.from_env()
    assert maintenance_config is None or isinstance(
        maintenance_config, MaintenanceConfig
    )
    app = build_http_app(server, manager, http_config)
    startup_warning: str | None = None
    if not is_loopback_host(http_config.host) and not http_config.token:
        startup_warning = (
            f"WARNING: binding non-loopback host {http_config.host} without "
            "authentication; clients can reach the catalog without a Bearer token."
        )
    session_mode = "stateless" if http_config.stateless else "stateful"
    auth_mode = "bearer" if http_config.token else "none"
    startup_message = (
        f"annex-library {__version__} listening on {_listening_url(http_config)} "
        f"(library_root={manager.index.library_root}, "
        f"session={session_mode}, auth={auth_mode})"
    )
    maintenance = None
    if maintenance_config is not None and maintenance_config.enabled:
        from .maintenance import MaintenanceManager

        maintenance = MaintenanceManager(manager, maintenance_config)
        startup_message += f", maintenance={_maintenance_summary(maintenance_config)}"
    try:
        if maintenance is not None:
            manager.attach_maintenance(maintenance)
            maintenance.start()
        await _GracefulUvicornServer(
            uvicorn.Config(
                app,
                host=http_config.host,
                port=http_config.port,
                log_level="info",
            ),
            startup_warning=startup_warning,
            startup_message=startup_message,
        ).serve()
    finally:
        if maintenance is not None:
            maintenance.stop()
            manager.detach_maintenance()


def run_http_server(
    server: MCPServer,
    manager: IndexManager,
    http_config: HttpConfig,
    maintenance_config: MaintenanceConfig | None | object = _MAINTENANCE_CONFIG_UNSET,
) -> None:
    asyncio.run(
        run_http_server_async(server, manager, http_config, maintenance_config)
    )
