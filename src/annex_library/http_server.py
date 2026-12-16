"""Persistent Streamable HTTP transport for the Annex Library MCP service."""

from __future__ import annotations

import asyncio
import hmac
import json
import sys
from typing import TYPE_CHECKING

import anyio
import uvicorn
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .config import HttpConfig, is_loopback_host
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

        authorization: str | None = None
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                authorization = value.decode("latin-1")
                break

        valid = False
        if authorization is not None:
            parts = authorization.strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                supplied = parts[1].strip()
                valid = hmac.compare_digest(
                    supplied.encode("utf-8"), self.token.encode("utf-8")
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


def build_http_app(
    server: MCPServer, manager: IndexManager, http_config: HttpConfig
) -> ASGIApp:
    """Build the Streamable HTTP ASGI app with health, status and optional auth."""
    starlette_app = server.streamable_http_app(
        streamable_http_path=http_config.path,
        json_response=http_config.json_response,
        stateless_http=http_config.stateless,
        session_idle_timeout=http_config.session_idle_timeout,
        host=http_config.host,
    )

    async def health(_request) -> JSONResponse:
        ready, last_error = manager.health_snapshot()
        return JSONResponse(
            {
                "status": "ok",
                "service": SERVICE_NAME,
                "version": __version__,
                "transport": "streamable-http",
                "ready": ready,
                "last_error": last_error,
            }
        )

    async def status(_request) -> JSONResponse:
        payload = await anyio.to_thread.run_sync(status_payload, manager)
        return JSONResponse(payload)

    starlette_app.router.routes.append(Route("/health", endpoint=health, methods=["GET"]))
    starlette_app.router.routes.append(Route("/status", endpoint=status, methods=["GET"]))

    if http_config.token:
        return _BearerAuthMiddleware(starlette_app, http_config.token)
    return starlette_app


def _listening_url(http_config: HttpConfig) -> str:
    host = http_config.host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{http_config.port}{http_config.path}"


async def run_http_server_async(
    server: MCPServer, manager: IndexManager, http_config: HttpConfig
) -> None:
    app = build_http_app(server, manager, http_config)
    if not is_loopback_host(http_config.host) and not http_config.token:
        print(
            f"WARNING: binding non-loopback host {http_config.host} without "
            "authentication; clients can reach the catalog without a Bearer token.",
            file=sys.stderr,
        )
    session_mode = "stateless" if http_config.stateless else "stateful"
    auth_mode = "bearer" if http_config.token else "none"
    print(
        f"annex-library {__version__} listening on {_listening_url(http_config)} "
        f"(library_root={manager.index.library_root}, "
        f"session={session_mode}, auth={auth_mode})",
        file=sys.stderr,
    )
    await uvicorn.Server(
        uvicorn.Config(
            app,
            host=http_config.host,
            port=http_config.port,
            log_level="info",
        )
    ).serve()


def run_http_server(
    server: MCPServer, manager: IndexManager, http_config: HttpConfig
) -> None:
    asyncio.run(run_http_server_async(server, manager, http_config))
