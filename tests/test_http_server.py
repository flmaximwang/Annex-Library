"""Streamable HTTP transport tests for Annex Library v0.5.0.

Covers configuration and CLI validation, the lazy-import invariant, live
Uvicorn end-to-end sessions (health/status, MCP initialize/tool calls, Bearer
authentication, stateless JSON responses), concurrency, and the real
``python -m annex_library.server`` subprocess shutdown path.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

import httpx2
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from annex_library import __version__
from annex_library import config as config_module
from annex_library import http_server as http_server_module
from annex_library import refresh as refresh_module
from annex_library import server as server_module
from annex_library.config import (
    DEFAULT_HTTP_HOST,
    DEFAULT_HTTP_PATH,
    DEFAULT_HTTP_PORT,
    DEFAULT_SESSION_IDLE_TIMEOUT,
    DEFAULT_TRANSPORT,
    ENV_HOST,
    ENV_HTTP_PATH,
    ENV_PORT,
    ENV_STATELESS,
    ENV_TOKEN,
    ENV_TRANSPORT,
    Config,
    HttpConfig,
    default_library_root,
    is_loopback_host,
    load_token_file,
    normalize_http_path,
    normalize_transport,
)
from annex_library.http_server import (
    build_http_app,
    run_http_server,
    run_http_server_async,
)
from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.server import build_server, main as server_main, status_payload
from annex_library.tool_table import TOOLS
from tests.fixtures import build_fixture
from tests.test_search import WILEY_DOI, WILEY_ENTRY_ID

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"

EXPECTED_VERSION = "0.5.0"
EXPECTED_TOOLS = {
    "annex-lib-search",
    "annex-lib-tags",
    "annex-lib-tag",
    "annex-lib-attachments",
    "annex-lib-check",
    "annex-lib-save",
    "annex-lib-edit",
    "annex-lib-delete",
    "annex-lib-extract-metadata",
    "annex-lib-sync",
}
assert {spec.name for spec in TOOLS} == EXPECTED_TOOLS

_ENV_NAMES = (
    ENV_TRANSPORT,
    ENV_HOST,
    ENV_PORT,
    ENV_HTTP_PATH,
    ENV_TOKEN,
    ENV_STATELESS,
    "ANNEX_LIBRARY_ROOT",
    "ANNEX_LIBRARY_INDEX",
    "ANNEX_LIBRARY_WATCH",
    "ANNEX_LIBRARY_SYNC_INTERVAL",
    "ANNEX_LIBRARY_SYNC_ON_WRITE",
    "ANNEX_LIBRARY_SYNC_DEBOUNCE",
    "ANNEX_LIBRARY_SYNC_CONTENT_REMOTE",
    "ANNEX_LIBRARY_SYNC_GET",
    "ANNEX_LIBRARY_BUDGET_GIB",
    "ANNEX_LIBRARY_BUDGET_INTERVAL",
    "ANNEX_LIBRARY_BUDGET_MODE",
    "ANNEX_LIBRARY_BUDGET_GRACE_DAYS",
    "ANNEX_LIBRARY_BUDGET_REQUIRE_REMOTE",
    "ANNEX_LIBRARY_BUDGET_DRY_RUN",
)


@pytest.fixture(autouse=True)
def _clean_annex_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate tests from any HTTP/transport environment on the host."""
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


@dataclass
class LiveServer:
    base_url: str
    port: int
    config: HttpConfig

    def url(self, path: str) -> str:
        return f"{self.base_url}{path}"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.asynccontextmanager
async def _live_http_server(
    manager: IndexManager,
    *,
    host: str = "127.0.0.1",
    path: str = "/mcp",
    token: str | None = None,
    stateless: bool = False,
    json_response: bool = False,
    session_idle_timeout: float | None = DEFAULT_SESSION_IDLE_TIMEOUT,
) -> AsyncIterator[LiveServer]:
    """Run a real uvicorn.Server in-process on an ephemeral loopback port."""
    bind_host = host
    if host.startswith("[") and host.endswith("]"):
        bind_host = host[1:-1]
    family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    connect_host = host
    try:
        sock.bind((bind_host, 0))
    except OSError:
        # macOS only configures 127.0.0.1 on lo0, not the rest of 127/8.
        if not (family == socket.AF_INET and bind_host.startswith("127.") and bind_host != "127.0.0.1"):
            sock.close()
            raise
        sock.close()
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        bind_host = "127.0.0.1"
        connect_host = "127.0.0.1"
        sock.bind((bind_host, 0))
    sock.listen(128)
    port = int(sock.getsockname()[1])
    config = HttpConfig(
        host=host,
        port=port,
        path=path,
        token=token,
        stateless=stateless,
        json_response=json_response,
        session_idle_timeout=session_idle_timeout,
    )
    config.check()
    app = build_http_app(build_server(manager), manager, config)
    uv_server = uvicorn.Server(
        uvicorn.Config(app, host=bind_host, port=port, log_level="warning")
    )
    server_task = asyncio.create_task(uv_server.serve(sockets=[sock]))
    try:
        deadline = time.monotonic() + 15.0
        while not uv_server.started:
            if server_task.done():
                await server_task
                raise RuntimeError("uvicorn server stopped before starting")
            if time.monotonic() >= deadline:
                raise TimeoutError("uvicorn server did not start within 15s")
            await asyncio.sleep(0.01)
        url_host = connect_host
        if ":" in url_host and not url_host.startswith("["):
            url_host = f"[{url_host}]"
        live = LiveServer(base_url=f"http://{url_host}:{port}", port=port, config=config)
        yield live
    finally:
        uv_server.should_exit = True
        try:
            await asyncio.wait_for(server_task, timeout=15.0)
        except asyncio.TimeoutError:
            server_task.cancel()
            with contextlib.suppress(BaseException):
                await server_task
            raise
        finally:
            sock.close()


@contextlib.asynccontextmanager
async def _mcp_session(
    live: LiveServer,
    *,
    headers: dict[str, str] | None = None,
    path: str | None = None,
) -> AsyncIterator[tuple[ClientSession, Any]]:
    """Open a real streamable_http_client + ClientSession pair and initialize it."""
    url = live.url(path or live.config.path)
    async with httpx2.AsyncClient(trust_env=False, headers=headers or {}, timeout=20.0) as http_client:
        async with streamable_http_client(url, http_client=http_client) as (
            read_stream,
            write_stream,
        ):
            async with ClientSession(read_stream, write_stream) as session:
                init = await session.initialize()
                yield session, init


def _tool_payload(result: Any) -> dict[str, Any]:
    assert result.is_error is False, result
    assert result.content, "tool result carried no content"
    payload = json.loads(result.content[0].text)
    assert isinstance(payload, dict), payload
    return payload


async def _call_tool(session: ClientSession, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return _tool_payload(await session.call_tool(name, arguments))


def _assert_unauthorized(response: Any) -> None:
    assert response.status_code == 401
    assert response.headers.get("content-type", "").startswith("application/json")
    assert response.headers.get("www-authenticate") == 'Bearer realm="annex-library"'
    payload = response.json()
    assert payload["error"]["code"] == "unauthorized"
    assert payload["error"]["message"]


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), *args], text=True, encoding="utf-8"
    ).strip()


class _FakeUvicornServer:
    def __init__(
        self,
        config: Any,
        *,
        startup_warning: str | None = None,
        startup_message: str | None = None,
    ) -> None:
        self.config = config
        self.startup_warning = startup_warning
        self.startup_message = startup_message

    async def serve(self) -> None:
        if self.startup_warning:
            print(self.startup_warning, file=sys.stderr)
        if self.startup_message:
            print(self.startup_message, file=sys.stderr)


def _selfhosted_metadata(title: str, url: str) -> dict[str, Any]:
    return {
        "collection": "SelfHosted",
        "title": title,
        "source": "internal",
        "url": url,
        "published": "2026-01-01",
        "captured": "2026-11-25",
        "tags": ["http", "concurrency"],
        "body": f"# {title}\n",
    }


# --------------------------------------------------------------------------- #
# 1. Config, CLI parsing and validation
# --------------------------------------------------------------------------- #


def test_transport_normalization_and_defaults() -> None:
    assert DEFAULT_TRANSPORT == "stdio"
    assert normalize_transport(None) == "stdio"
    assert normalize_transport("") == "stdio"
    assert normalize_transport("  stdio ") == "stdio"
    assert normalize_transport("http") == "streamable-http"
    assert normalize_transport(" HTTP ") == "streamable-http"
    assert normalize_transport("streamable-http") == "streamable-http"
    for invalid in ("sse", "websocket", "http2"):
        with pytest.raises(ValueError, match="Invalid transport"):
            normalize_transport(invalid)


def test_parse_args_defaults_and_http_flags() -> None:
    defaults = server_module._parse_args([])
    assert defaults.transport is None
    assert defaults.host is None
    assert defaults.port is None
    assert defaults.path is None
    assert defaults.token is None
    assert defaults.token_file is None
    assert defaults.allow_remote_no_auth is False
    assert defaults.stateless is None
    assert defaults.json_response is False
    assert defaults.session_idle_timeout == DEFAULT_SESSION_IDLE_TIMEOUT
    assert defaults.library is None
    assert defaults.index is None
    assert defaults.no_watch is False
    assert defaults.rebuild is False
    assert defaults.status is False

    parsed = server_module._parse_args(
        [
            "--transport",
            "http",
            "--host",
            "0.0.0.0",
            "--port",
            "9000",
            "--path",
            "/custom/",
            "--token",
            "cli-token",
            "--allow-remote-no-auth",
            "--stateless",
            "--json-response",
            "--session-idle-timeout",
            "0",
            "--library",
            "/tmp/Library",
            "--index",
            "/tmp/index.sqlite3",
            "--no-watch",
        ]
    )
    assert parsed.transport == "http"
    assert normalize_transport(parsed.transport) == "streamable-http"
    assert parsed.host == "0.0.0.0"
    assert parsed.port == 9000
    assert parsed.path == "/custom/"
    assert parsed.token == "cli-token"
    assert parsed.allow_remote_no_auth is True
    assert parsed.stateless is True
    assert parsed.json_response is True
    assert parsed.session_idle_timeout == 0.0
    assert parsed.library == "/tmp/Library"
    assert parsed.index == "/tmp/index.sqlite3"
    assert parsed.no_watch is True

    negative = server_module._parse_args(["--session-idle-timeout=-5"])
    assert negative.session_idle_timeout == -5.0


def test_http_config_defaults_and_env_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = HttpConfig.from_env()
    assert defaults.host == DEFAULT_HTTP_HOST == "127.0.0.1"
    assert defaults.port == DEFAULT_HTTP_PORT == 8765
    assert defaults.path == DEFAULT_HTTP_PATH == "/mcp"
    assert defaults.token is None
    assert defaults.allow_remote_no_auth is False
    assert defaults.stateless is False
    assert defaults.json_response is False
    assert defaults.session_idle_timeout == DEFAULT_SESSION_IDLE_TIMEOUT == 1800.0
    assert defaults.check() is None

    monkeypatch.setenv(ENV_HOST, "localhost")
    monkeypatch.setenv(ENV_PORT, " 9001 ")
    monkeypatch.setenv(ENV_HTTP_PATH, "/custom/mcp/")
    monkeypatch.setenv(ENV_TOKEN, "  env-secret  \n")
    monkeypatch.setenv(ENV_STATELESS, "Yes")
    from_env = HttpConfig.from_env()
    assert from_env.host == "localhost"
    assert from_env.port == 9001
    assert from_env.path == "/custom/mcp"
    assert from_env.token == "env-secret"
    assert from_env.stateless is True
    assert from_env.json_response is False
    assert from_env.check() is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", True),
        ("true", True),
        ("YES", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("off", False),
        ("", False),
    ],
)
def test_stateless_env_boolean_values(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool
) -> None:
    monkeypatch.setenv(ENV_STATELESS, raw)
    assert HttpConfig.from_env().stateless is expected


def test_stateless_env_invalid_value_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_STATELESS, "maybe")
    with pytest.raises(ValueError, match=f"{ENV_STATELESS} must be a boolean"):
        HttpConfig.from_env()


def test_cli_flags_override_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_HOST, "192.168.1.10")
    monkeypatch.setenv(ENV_PORT, "9999")
    monkeypatch.setenv(ENV_HTTP_PATH, "/env/path/")
    monkeypatch.setenv(ENV_TOKEN, "env-token")
    monkeypatch.setenv(ENV_STATELESS, "1")

    config = HttpConfig.from_env(
        host="127.0.0.1",
        port=8888,
        path="/cli/mcp/",
        token="cli-token",
        stateless=False,
        json_response=True,
        session_idle_timeout=42.0,
    )
    assert config.host == "127.0.0.1"
    assert config.port == 8888
    assert config.path == "/cli/mcp"
    assert config.token == "cli-token"
    assert config.stateless is False
    assert config.json_response is True
    assert config.session_idle_timeout == 42.0
    assert config.check() is None


def test_token_file_strips_whitespace_and_overrides_env_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token_file = tmp_path / "token.txt"
    token_file.write_text("\n  file-token-7f3a  \n\n", encoding="utf-8")
    monkeypatch.setenv(ENV_TOKEN, "env-token")

    assert load_token_file(token_file) == "file-token-7f3a"
    config = HttpConfig.from_env(token_file=token_file)
    assert config.token == "file-token-7f3a"
    assert config.check() is None
    assert "file-token-7f3a" not in repr(config)
    assert "file-token-7f3a" not in str(config)


@pytest.mark.parametrize(
    "bad_token",
    [
        "tökén",
        "token with space",
        "line\nbreak",
        "tab\tseparator",
        "control\x01char",
        "trailing\x7fdel",
    ],
)
def test_printable_ascii_token_validation_rejects_invalid_values(
    bad_token: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="printable ASCII") as flag_error:
        HttpConfig.from_env(token=bad_token)
    assert bad_token not in str(flag_error.value)

    with pytest.raises(ValueError, match="printable ASCII") as check_error:
        HttpConfig(token=bad_token).check()
    assert bad_token not in str(check_error.value)

    monkeypatch.setenv(ENV_TOKEN, bad_token)
    with pytest.raises(ValueError, match="printable ASCII") as env_error:
        HttpConfig.from_env()
    assert bad_token not in str(env_error.value)

    token_file = tmp_path / "bad-token.txt"
    token_file.write_text(f"  {bad_token}  \n", encoding="utf-8")
    with pytest.raises(ValueError, match="printable ASCII") as file_error:
        HttpConfig.from_env(token_file=token_file)
    assert bad_token not in str(file_error.value)


def test_http_config_repr_redacts_token() -> None:
    config = HttpConfig.from_env(token="super-secret-token-xyz")
    assert config.token == "super-secret-token-xyz"
    assert "super-secret-token-xyz" not in repr(config)
    assert "super-secret-token-xyz" not in str(config)


def test_token_file_missing_or_empty_rejected(tmp_path: Path) -> None:
    missing = tmp_path / "missing-token"
    with pytest.raises(FileNotFoundError, match="Token file not found"):
        HttpConfig.from_env(token_file=missing)

    empty = tmp_path / "empty-token"
    empty.write_text(" \n\t\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Token file is empty"):
        HttpConfig.from_env(token_file=empty)

    directory = tmp_path / "token-dir"
    directory.mkdir()
    with pytest.raises(FileNotFoundError, match="Token file not found"):
        load_token_file(directory)


@pytest.mark.parametrize("bad_token", ["", "   ", "\n"])
def test_empty_token_flag_rejected(bad_token: str) -> None:
    with pytest.raises(ValueError, match="HTTP token must not be empty"):
        HttpConfig.from_env(token=bad_token)


def test_token_and_token_file_are_mutually_exclusive(tmp_path: Path) -> None:
    token_file = tmp_path / "token.txt"
    token_file.write_text("file-token\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot combine --token and --token-file"):
        HttpConfig.from_env(token="cli-token", token_file=token_file)


@pytest.mark.parametrize(
    ("case", "expected_error"),
    [
        ("missing-file", "Token file not found"),
        ("empty-file", "Token file is empty"),
        ("both-sources", "Cannot combine --token and --token-file"),
        ("blank-token", "HTTP token must not be empty"),
        ("non-ascii-token", "printable ASCII"),
        ("space-token", "printable ASCII"),
    ],
)
def test_server_main_token_errors_exit_2(
    case: str,
    expected_error: str,
    fixture_library: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = [
        "--transport",
        "http",
        "--library",
        str(fixture_library),
        "--index",
        str(tmp_path / "index.sqlite3"),
    ]
    secret = "sensitive-token-value"
    if case == "missing-file":
        argv += ["--token-file", str(tmp_path / "missing-token")]
    elif case == "empty-file":
        token_file = tmp_path / "empty-token"
        token_file.write_text(" \n", encoding="utf-8")
        argv += ["--token-file", str(token_file)]
    elif case == "both-sources":
        token_file = tmp_path / "token.txt"
        token_file.write_text("token\n", encoding="utf-8")
        argv += ["--token-file", str(token_file), "--token", "other"]
    elif case == "non-ascii-token":
        argv += ["--token", f"{secret}-tökén"]
    elif case == "space-token":
        argv += ["--token", f"{secret} with space"]
    else:
        argv += ["--token", ""]

    code = server_main(argv)
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "error:" in captured.err
    assert expected_error in captured.err
    assert secret not in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("port", [0, -1, 65536, 100000])
def test_invalid_port_rejected(port: int) -> None:
    with pytest.raises(ValueError, match="HTTP port must be an integer between 1 and 65535"):
        HttpConfig.from_env(port=port).check()


def test_port_boundaries_and_bool_validation() -> None:
    for port in (1, 65535):
        assert HttpConfig.from_env(port=port).check() is None
    with pytest.raises(ValueError, match="HTTP port"):
        HttpConfig(port=True).check()


def test_env_port_non_integer_and_out_of_range_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_PORT, "not-a-number")
    with pytest.raises(ValueError, match=f"{ENV_PORT} must be an integer"):
        HttpConfig.from_env()

    for raw in ("0", "65536"):
        monkeypatch.setenv(ENV_PORT, raw)
        config = HttpConfig.from_env()
        assert config.port == int(raw)
        with pytest.raises(ValueError, match="HTTP port"):
            config.check()


def test_http_path_normalization_and_validation() -> None:
    assert normalize_http_path("/mcp") == "/mcp"
    assert normalize_http_path("/mcp/") == "/mcp"
    assert normalize_http_path("/nested/mcp///") == "/nested/mcp"
    assert normalize_http_path("/") == "/"
    assert normalize_http_path(" /mcp ") == "/mcp"

    with pytest.raises(ValueError, match="must start with '/'"):
        normalize_http_path("mcp")
    for empty in ("", "   "):
        with pytest.raises(ValueError, match="must not be empty"):
            normalize_http_path(empty)
    for bad in ("/m cp", "/mcp\x00", "/m\ncp"):
        with pytest.raises(ValueError, match="whitespace or control"):
            normalize_http_path(bad)
    for reserved in ("/health", "/status", "/health/", "/status/"):
        with pytest.raises(ValueError, match="reserved endpoint"):
            normalize_http_path(reserved)


def test_http_path_env_and_reserved_collisions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_HTTP_PATH, "/api/mcp/")
    assert HttpConfig.from_env().path == "/api/mcp"

    for reserved in ("/health", "/status", "/health/", "/status/"):
        with pytest.raises(ValueError, match="reserved endpoint"):
            HttpConfig.from_env(path=reserved)
        with pytest.raises(ValueError, match="reserved endpoint"):
            HttpConfig(path=reserved).check()


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.0.0.2",
        "127.1.2.3",
        "localhost",
        "LOCALHOST",
        "::1",
        "[::1]",
        " 127.0.0.1 ",
    ],
)
def test_is_loopback_host_accepts_loopback(host: str) -> None:
    assert is_loopback_host(host) is True


@pytest.mark.parametrize(
    "host",
    [
        "0.0.0.0",
        "::",
        "192.168.1.10",
        "100.64.0.1",
        "example.com",
        "",
        "   ",
        "not-an-ip",
        "[127.0.0.1]",
        "::ffff:127.0.0.1",
        "[::ffff:127.0.0.1]",
        "localhost.localdomain",
    ],
)
def test_is_loopback_host_rejects_non_loopback(host: str) -> None:
    assert is_loopback_host(host) is False


def test_is_loopback_host_rejects_invalid_bracketed_ipv4_and_mapped_ipv6() -> None:
    assert is_loopback_host("[127.0.0.1]") is False
    assert is_loopback_host("::ffff:127.0.0.1") is False


def test_is_loopback_host_rejects_non_strings() -> None:
    assert is_loopback_host(None) is False  # type: ignore[arg-type]


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]"])
def test_http_config_accepts_loopback_hosts(host: str) -> None:
    config = HttpConfig.from_env(host=host)
    assert is_loopback_host(config.host) is True
    assert config.check() is None


def test_from_env_unwraps_bracketed_ipv6_host() -> None:
    config = HttpConfig.from_env(host="[::1]")
    assert config.host == "::1"
    assert config.check() is None
    assert http_server_module._listening_url(config) == "http://[::1]:8765/mcp"


def test_from_env_normalizes_loopback_host_variants() -> None:
    assert HttpConfig.from_env(host="LOCALHOST").host == "localhost"
    assert HttpConfig.from_env(host="LocalHost").host == "localhost"
    assert HttpConfig.from_env(host="[::1%lo0]").host == "::1"
    assert HttpConfig.from_env(host=" ::1%lo0 ").host == "::1"
    assert HttpConfig.from_env(host=" 127.0.0.1 ").host == "127.0.0.1"
    assert HttpConfig.from_env(host="[127.0.0.1]").host == "[127.0.0.1]"
    assert is_loopback_host(HttpConfig.from_env(host="[127.0.0.1]").host) is False


@pytest.mark.parametrize(
    ("host", "expected_host", "expected_origin"),
    [
        ("127.0.0.2", "127.0.0.2", "http://127.0.0.2"),
        ("LOCALHOST", "localhost", "http://localhost"),
        ("[::1]", "[::1]", "http://[::1]"),
    ],
)
def test_loopback_transport_security_covers_host_variants(
    host: str, expected_host: str, expected_origin: str
) -> None:
    settings = http_server_module._loopback_transport_security(host)
    assert settings.enable_dns_rebinding_protection is True
    for required in (
        "127.0.0.1:*",
        "127.0.0.1",
        "localhost:*",
        "localhost",
        "[::1]:*",
        "[::1]",
        f"{expected_host}:*",
        expected_host,
    ):
        assert required in settings.allowed_hosts
    for required in (
        "http://127.0.0.1:*",
        "http://127.0.0.1",
        "http://localhost:*",
        "http://localhost",
        "http://[::1]:*",
        "http://[::1]",
        f"{expected_origin}:*",
        expected_origin,
    ):
        assert required in settings.allowed_origins


def test_http_config_check_rejects_empty_host_and_whitespace_token() -> None:
    with pytest.raises(ValueError, match="HTTP host must not be empty"):
        HttpConfig(host=" ").check()
    with pytest.raises(ValueError, match="HTTP token must not be empty"):
        HttpConfig(token="  ").check()


@pytest.mark.parametrize("timeout", [0, -1, -1800.0])
def test_non_positive_session_idle_timeout_normalizes_to_none(timeout: float) -> None:
    config = HttpConfig.from_env(session_idle_timeout=timeout)
    assert config.session_idle_timeout is None
    assert config.check() is None


def test_session_idle_timeout_positive_and_invalid_values() -> None:
    assert HttpConfig.from_env(session_idle_timeout=90).session_idle_timeout == 90.0
    assert HttpConfig.from_env().session_idle_timeout == DEFAULT_SESSION_IDLE_TIMEOUT == 1800.0

    for invalid in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="session_idle_timeout must be a finite number"):
            HttpConfig.from_env(session_idle_timeout=invalid)
    with pytest.raises(ValueError, match="session_idle_timeout must be a number"):
        HttpConfig.from_env(session_idle_timeout="soon")  # type: ignore[arg-type]
    for invalid in (0, -1, float("inf")):
        with pytest.raises(ValueError, match="positive finite number or None"):
            HttpConfig(session_idle_timeout=invalid).check()


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10"])
def test_non_loopback_requires_auth_config_check(host: str) -> None:
    with pytest.raises(ValueError, match="Refusing to bind non-loopback host") as excinfo:
        HttpConfig.from_env(host=host).check()
    message = str(excinfo.value)
    assert "--token" in message
    assert "--token-file" in message
    assert "--allow-remote-no-auth" in message


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10"])
def test_server_main_refuses_unauthenticated_non_loopback(
    host: str,
    fixture_library: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = server_main(
        [
            "--transport",
            "http",
            "--host",
            host,
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "index.sqlite3"),
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "error:" in captured.err
    assert host in captured.err
    assert "non-loopback" in captured.err
    assert "authentication" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    "source", ["flag-token", "token-file", "env-token", "allow-remote-no-auth"]
)
def test_server_main_allows_authenticated_or_explicit_remote_binding(
    source: str,
    fixture_library: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[HttpConfig] = []
    monkeypatch.setattr(
        http_server_module,
        "run_http_server",
        lambda server, manager, config: captured.append(config),
    )
    argv = [
        "--transport",
        "http",
        "--host",
        "0.0.0.0",
        "--library",
        str(fixture_library),
        "--index",
        str(tmp_path / f"{source}.sqlite3"),
    ]
    expected_token: str | None
    if source == "flag-token":
        argv += ["--token", "cli-secret"]
        expected_token = "cli-secret"
    elif source == "token-file":
        token_file = tmp_path / "token.txt"
        token_file.write_text("file-secret\n", encoding="utf-8")
        argv += ["--token-file", str(token_file)]
        expected_token = "file-secret"
    elif source == "env-token":
        monkeypatch.setenv(ENV_TOKEN, "env-secret")
        expected_token = "env-secret"
    else:
        argv += ["--allow-remote-no-auth"]
        expected_token = None

    code = server_main(argv)
    assert code == 0
    assert len(captured) == 1
    config = captured[0]
    assert config.host == "0.0.0.0"
    assert config.token == expected_token
    if source == "allow-remote-no-auth":
        assert config.allow_remote_no_auth is True
    else:
        assert config.allow_remote_no_auth is False
    assert config.check() is None


@pytest.mark.parametrize("entrypoint", ["async", "sync"])
def test_non_loopback_without_auth_emits_warning_to_stderr(
    entrypoint: str,
    manager: IndexManager,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(http_server_module, "_GracefulUvicornServer", _FakeUvicornServer)
    config = HttpConfig(host="0.0.0.0", port=DEFAULT_HTTP_PORT, allow_remote_no_auth=True)
    server = build_server(manager)
    if entrypoint == "async":
        asyncio.run(run_http_server_async(server, manager, config))
    else:
        run_http_server(server, manager, config)
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "0.0.0.0" in err
    assert "without authentication" in err
    assert "auth=none" in err


def test_loopback_without_auth_does_not_emit_warning(
    manager: IndexManager,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(http_server_module, "_GracefulUvicornServer", _FakeUvicornServer)
    config = HttpConfig(host="127.0.0.1", port=DEFAULT_HTTP_PORT)
    asyncio.run(run_http_server_async(build_server(manager), manager, config))
    err = capsys.readouterr().err
    assert "WARNING" not in err
    assert "auth=none" in err


def test_server_main_defaults_to_stdio(
    fixture_library: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdio_calls: list[str] = []

    class FakeStdioServer:
        async def run_stdio_async(self) -> None:
            stdio_calls.append("stdio")

    def fail_http(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("HTTP transport should not run by default")

    monkeypatch.setattr(server_module, "build_server", lambda manager: FakeStdioServer())
    monkeypatch.setattr(http_server_module, "run_http_server", fail_http)
    code = server_main(
        [
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "stdio.sqlite3"),
        ]
    )
    assert code == 0
    assert stdio_calls == ["stdio"]


def test_cli_transport_flag_overrides_env_transport(
    fixture_library: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_TRANSPORT, "http")
    stdio_calls: list[str] = []

    class FakeStdioServer:
        async def run_stdio_async(self) -> None:
            stdio_calls.append("stdio")

    def fail_http(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("CLI --transport stdio must override ANNEX_LIBRARY_TRANSPORT=http")

    monkeypatch.setattr(server_module, "build_server", lambda manager: FakeStdioServer())
    monkeypatch.setattr(http_server_module, "run_http_server", fail_http)
    code = server_main(
        [
            "--transport",
            "stdio",
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "stdio.sqlite3"),
        ]
    )
    assert code == 0
    assert stdio_calls == ["stdio"]


@pytest.mark.parametrize(
    ("transport_args", "env_value"),
    [
        (["--transport", "http"], None),
        (["--transport", "streamable-http"], None),
        ([], "http"),
        ([], "streamable-http"),
    ],
    ids=["flag-http", "flag-streamable-http", "env-http", "env-streamable-http"],
)
def test_server_main_dispatches_http_transport(
    transport_args: list[str],
    env_value: str | None,
    fixture_library: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[HttpConfig] = []
    monkeypatch.setattr(
        http_server_module,
        "run_http_server",
        lambda server, manager, config: captured.append(config),
    )
    monkeypatch.setattr(server_module, "build_server", lambda manager: object())
    if env_value is not None:
        monkeypatch.setenv(ENV_TRANSPORT, env_value)
    code = server_main(
        [
            *transport_args,
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "http.sqlite3"),
        ]
    )
    assert code == 0
    assert len(captured) == 1
    config = captured[0]
    assert config.host == DEFAULT_HTTP_HOST
    assert config.port == DEFAULT_HTTP_PORT
    assert config.path == DEFAULT_HTTP_PATH
    assert config.token is None
    assert config.stateless is False


def test_server_main_receives_env_http_config_fallbacks(
    fixture_library: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[HttpConfig] = []
    monkeypatch.setattr(
        http_server_module,
        "run_http_server",
        lambda server, manager, config: captured.append(config),
    )
    monkeypatch.setattr(server_module, "build_server", lambda manager: object())
    monkeypatch.setenv(ENV_HOST, "localhost")
    monkeypatch.setenv(ENV_PORT, "9123")
    monkeypatch.setenv(ENV_HTTP_PATH, "/env/mcp/")
    monkeypatch.setenv(ENV_TOKEN, "env-token")
    monkeypatch.setenv(ENV_STATELESS, "1")

    code = server_main(
        [
            "--transport",
            "http",
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "http.sqlite3"),
        ]
    )
    assert code == 0
    assert len(captured) == 1
    config = captured[0]
    assert config.host == "localhost"
    assert config.port == 9123
    assert config.path == "/env/mcp"
    assert config.token == "env-token"
    assert config.stateless is True


def test_server_main_exits_2_for_invalid_transport_env(
    fixture_library: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(ENV_TRANSPORT, "bogus")
    code = server_main(
        [
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "index.sqlite3"),
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "Invalid transport" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("raw", ["0", "-5"])
def test_cli_session_idle_timeout_non_positive_disables_timeout(
    raw: str,
    fixture_library: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[HttpConfig] = []
    monkeypatch.setattr(
        http_server_module,
        "run_http_server",
        lambda server, manager, config: captured.append(config),
    )
    monkeypatch.setattr(server_module, "build_server", lambda manager: object())
    code = server_main(
        [
            "--transport",
            "http",
            f"--session-idle-timeout={raw}",
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "index.sqlite3"),
        ]
    )
    assert code == 0
    assert len(captured) == 1
    assert captured[0].session_idle_timeout is None


# --------------------------------------------------------------------------- #
# 2. Lazy import invariant
# --------------------------------------------------------------------------- #


def test_cli_import_does_not_load_mcp_uvicorn_or_starlette() -> None:
    script = (
        "import json, sys\n"
        "import annex_library.cli\n"
        "print(json.dumps({\n"
        "    'mcp': 'mcp' in sys.modules,\n"
        "    'uvicorn': 'uvicorn' in sys.modules,\n"
        "    'starlette': 'starlette' in sys.modules,\n"
        "    'file': annex_library.__file__,\n"
        "}))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        env={**os.environ, "PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    data = json.loads(completed.stdout)
    assert data["mcp"] is False
    assert data["uvicorn"] is False
    assert data["starlette"] is False
    assert Path(data["file"]).resolve().is_relative_to(SRC.resolve())


def test_build_http_app_and_run_validate_config(
    manager: IndexManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_config = HttpConfig(host="0.0.0.0", port=DEFAULT_HTTP_PORT)
    with pytest.raises(ValueError, match="Refusing to bind non-loopback host"):
        build_http_app(build_server(manager), manager, bad_config)

    called = {"serve": False}

    class FailingServer(_FakeUvicornServer):
        async def serve(self) -> None:
            called["serve"] = True

    monkeypatch.setattr(http_server_module, "_GracefulUvicornServer", FailingServer)
    with pytest.raises(ValueError, match="Refusing to bind non-loopback host"):
        asyncio.run(
            run_http_server_async(build_server(manager), manager, bad_config)
        )
    assert called["serve"] is False


# --------------------------------------------------------------------------- #
# 3. Live Uvicorn E2E: unauthenticated loopback
# --------------------------------------------------------------------------- #


def test_live_health_and_status_endpoints(manager: IndexManager) -> None:
    async def scenario() -> None:
        async with _live_http_server(manager) as live:
            async with httpx2.AsyncClient(trust_env=False, timeout=10.0) as client:
                health = await client.get(live.url("/health"))
                assert health.status_code == 200
                assert health.headers["content-type"].startswith("application/json")
                health_payload = health.json()
                assert health_payload == {
                    "status": "ok",
                    "service": "annex-library",
                    "version": EXPECTED_VERSION,
                    "transport": "streamable-http",
                    "ready": True,
                    "has_error": False,
                }
                assert health_payload["version"] == __version__

                status = await client.get(live.url("/status"))
                assert status.status_code == 200
                payload = status.json()
                assert payload == status_payload(manager)
                assert payload["version"] == EXPECTED_VERSION
                assert payload["entries"] > 0
                assert payload["stale"] is False
                assert payload["last_error"] is None

    asyncio.run(scenario())


def test_live_health_returns_503_when_degraded_and_redacts_error(
    fixture_library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = IndexManager(
        index=Index(tmp_path / "index.sqlite3", fixture_library), watch=False
    )

    def failing_snapshot(root: Path, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret/path error")

    monkeypatch.setattr(refresh_module, "catalog_snapshot", failing_snapshot)
    with pytest.raises(RuntimeError, match="secret/path error"):
        manager.refresh_now()
    assert manager.state.stats is None
    assert manager.state.last_error == "RuntimeError: secret/path error"

    async def scenario() -> None:
        async with _live_http_server(manager) as live:
            async with httpx2.AsyncClient(trust_env=False, timeout=10.0) as client:
                health = await client.get(live.url("/health"))
                assert health.status_code == 503
                payload = health.json()
                assert payload == {
                    "status": "degraded",
                    "service": "annex-library",
                    "version": EXPECTED_VERSION,
                    "transport": "streamable-http",
                    "ready": False,
                    "has_error": True,
                }
                assert "secret/path error" not in health.text

                status = await client.get(live.url("/status"))
                assert status.status_code == 200
                assert status.json()["last_error"] == "RuntimeError: secret/path error"

    try:
        asyncio.run(scenario())
    finally:
        manager.stop()


def test_live_health_does_not_scan_catalog(
    manager: IndexManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = {"snapshot": 0, "head": 0}
    original_snapshot = refresh_module.catalog_snapshot
    original_head = refresh_module.head_revision

    def counting_snapshot(root: Path, *args: Any, **kwargs: Any) -> Any:
        counts["snapshot"] += 1
        return original_snapshot(root, *args, **kwargs)

    def counting_head(root: Path, *args: Any, **kwargs: Any) -> Any:
        counts["head"] += 1
        return original_head(root, *args, **kwargs)

    monkeypatch.setattr(refresh_module, "catalog_snapshot", counting_snapshot)
    monkeypatch.setattr(refresh_module, "head_revision", counting_head)

    async def scenario() -> None:
        async with _live_http_server(manager) as live:
            async with httpx2.AsyncClient(trust_env=False, timeout=10.0) as client:
                health = await client.get(live.url("/health"))
                assert health.status_code == 200
                assert health.json()["ready"] is True
                assert health.json()["has_error"] is False
                assert counts == {"snapshot": 0, "head": 0}

                # The spies do fire for /status, which legitimately scans the catalog.
                status = await client.get(live.url("/status"))
                assert status.status_code == 200
                assert status.json()["stale"] is False
                assert counts["snapshot"] >= 1
                assert counts["head"] >= 1

    asyncio.run(scenario())


def test_live_health_does_not_block_while_manager_lock_is_held(
    manager: IndexManager,
) -> None:
    acquired = threading.Event()
    release = threading.Event()

    def hold_manager_lock() -> None:
        with manager._lock:
            acquired.set()
            release.wait(timeout=10.0)

    holder = threading.Thread(target=hold_manager_lock, daemon=True)
    holder.start()
    try:
        assert acquired.wait(timeout=2.0)

        async def scenario() -> None:
            async with _live_http_server(manager) as live:
                async with httpx2.AsyncClient(trust_env=False, timeout=2.0) as client:
                    started = time.monotonic()
                    response = await client.get(live.url("/health"))
                    elapsed = time.monotonic() - started
                    assert response.status_code == 200
                    assert response.json()["ready"] is True
                    assert response.json()["has_error"] is False
                    assert elapsed < 0.5

        asyncio.run(scenario())
    finally:
        release.set()
        holder.join(timeout=5.0)


@pytest.mark.parametrize(
    ("host", "portless_host"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("LOCALHOST", "localhost"),
        ("127.0.0.2", "127.0.0.2"),
        ("[::1]", "[::1]"),
    ],
)
def test_live_dns_rebinding_protection_rejects_evil_host_and_origin_on_all_routes(
    host: str, portless_host: str, manager: IndexManager
) -> None:
    async def scenario() -> None:
        async with _live_http_server(manager, host=host) as live:
            async with httpx2.AsyncClient(trust_env=False, timeout=10.0) as client:
                for path in ("/health", "/status", "/mcp"):
                    bad_host = await client.get(
                        live.url(path), headers={"Host": "evil.example"}
                    )
                    assert bad_host.status_code == 421, (path, bad_host.text)
                    assert "Invalid Host header" in bad_host.text

                    bad_origin = await client.get(
                        live.url(path),
                        headers={"Origin": "http://evil.example"},
                    )
                    assert bad_origin.status_code == 403, (path, bad_origin.text)
                    assert "Invalid Origin header" in bad_origin.text

                portless = await client.get(
                    live.url("/health"), headers={"Host": portless_host}
                )
                assert portless.status_code == 200

                good_origin = await client.get(
                    live.url("/health"), headers={"Origin": "http://localhost:3000"}
                )
                assert good_origin.status_code == 200

    asyncio.run(scenario())


def test_live_mcp_sessions_initialize_list_tools_and_search(manager: IndexManager) -> None:
    async def scenario() -> None:
        async with _live_http_server(manager) as live:
            async with _mcp_session(live) as (first, first_init):
                assert first_init.server_info.name == "annex-library"
                assert first_init.server_info.version == EXPECTED_VERSION
                tools = await first.list_tools()
                names = {tool.name for tool in tools.tools}
                assert names == EXPECTED_TOOLS
                assert len(names) == len(EXPECTED_TOOLS)
                assert all(name.startswith("annex-lib-") for name in names)

                first_search = await _call_tool(first, "annex-lib-search", {"title": "heme"})
                assert first_search["total_works"] == 1
                assert first_search["works"]
                assert first_search["works"][0]["versions"]

                second_search = await _call_tool(first, "annex-lib-search", {"doi": WILEY_DOI})
                assert second_search["total_works"] == 1
                assert second_search["works"][0]["matched_version"] == WILEY_ENTRY_ID

                # A second independent session can connect while the first is open.
                async with _mcp_session(live) as (second, second_init):
                    assert second_init.server_info.name == "annex-library"
                    second_tools = await second.list_tools()
                    assert {tool.name for tool in second_tools.tools} == EXPECTED_TOOLS
                    second_payload = await _call_tool(
                        second, "annex-lib-search", {"title": "heme"}
                    )
                    assert second_payload["total_works"] == 1
                    assert (
                        second_payload["works"][0]["work_id"]
                        == first_search["works"][0]["work_id"]
                    )
                    concurrent_first = await _call_tool(
                        first, "annex-lib-search", {"doi": WILEY_DOI}
                    )
                    assert concurrent_first["total_works"] == 1

                after_second_closed = await _call_tool(
                    first, "annex-lib-search", {"title": "heme"}
                )
                assert after_second_closed["total_works"] == 1

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# 4. Live Uvicorn E2E: Bearer token enabled
# --------------------------------------------------------------------------- #


def test_live_bearer_token_protects_status_and_mcp_but_not_health(
    manager: IndexManager,
) -> None:
    token = "e2e-bearer-token-2f7a"

    async def scenario() -> None:
        async with _live_http_server(manager, token=token) as live:
            async with httpx2.AsyncClient(trust_env=False, timeout=10.0) as client:
                health = await client.get(live.url("/health"))
                assert health.status_code == 200
                assert health.json()["status"] == "ok"
                assert health.json()["ready"] is True
                assert health.json()["has_error"] is False

                bad_headers: list[Any] = [
                    {},
                    {"Authorization": "Bearer wrong-token"},
                    {"Authorization": "Basic dXNlcjpwYXNz"},
                    {"Authorization": "Bearer"},
                    {"Authorization": f"Bearer {token} extra"},
                    {"Authorization": f"Bearer  {token}  extra"},
                    [
                        ("Authorization", f"Bearer {token}"),
                        ("Authorization", f"Bearer {token}"),
                    ],
                ]
                for headers in bad_headers:
                    status = await client.get(live.url("/status"), headers=headers)
                    _assert_unauthorized(status)
                    delete = await client.delete(live.url("/mcp"), headers=headers)
                    _assert_unauthorized(delete)
                    post = await client.post(
                        live.url("/mcp"),
                        headers=headers,
                        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    )
                    _assert_unauthorized(post)

                for scheme in ("Bearer", "bearer", "BEARER"):
                    authorized = {"Authorization": f"{scheme} {token}"}
                    status = await client.get(live.url("/status"), headers=authorized)
                    assert status.status_code == 200
                    assert status.json()["version"] == EXPECTED_VERSION
                    assert status.json()["entries"] > 0
                    assert status.json()["stale"] is False

            async with _mcp_session(live, headers={"Authorization": f"Bearer {token}"}) as (
                session,
                init,
            ):
                assert init.server_info.name == "annex-library"
                tools = await session.list_tools()
                assert {tool.name for tool in tools.tools} == EXPECTED_TOOLS
                payload = await _call_tool(session, "annex-lib-search", {"title": "heme"})
                assert "error" not in payload, payload
                assert payload["total_works"] == 1

    asyncio.run(scenario())


def test_bearer_auth_rejects_duplicate_and_malformed_headers_directly() -> None:
    seen: list[dict[str, Any]] = []

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        seen.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = http_server_module._BearerAuthMiddleware(app, "direct-token-7a1")

    def run(headers: list[tuple[bytes, bytes]]) -> list[tuple[int, Any]]:
        sent: list[tuple[int, Any]] = []

        async def send(message: Any) -> None:
            if message["type"] == "http.response.start":
                sent.append((message["status"], message))

        async def receive() -> dict[str, Any]:
            return {"type": "http.disconnect"}

        scope = {
            "type": "http",
            "path": "/mcp",
            "headers": headers,
        }
        asyncio.run(middleware(scope, receive, send))
        return sent

    assert run([(b"authorization", b"Bearer direct-token-7a1")])[0][0] == 200
    assert run(
        [
            (b"authorization", b"Bearer direct-token-7a1"),
            (b"authorization", b"Bearer direct-token-7a1"),
        ]
    )[0][0] == 401
    assert run([(b"authorization", b"bearer direct-token-7a1")])[0][0] == 200
    assert run([(b"authorization", b"Bearer direct-token-7a1 extra")])[0][0] == 401
    assert run([(b"authorization", b"Bearer")])[0][0] == 401
    assert run([(b"authorization", b"Basic ZGlyZWN0LXRva2Vu")])[0][0] == 401
    assert run([(b"authorization", b"Bearer t\xf6ken")])[0][0] == 401
    assert len(seen) == 2


# --------------------------------------------------------------------------- #
# 5. Live Uvicorn E2E: stateless + json_response
# --------------------------------------------------------------------------- #


def test_live_stateless_json_response_server(manager: IndexManager) -> None:
    async def scenario() -> None:
        async with _live_http_server(
            manager, stateless=True, json_response=True
        ) as live:
            async with httpx2.AsyncClient(trust_env=False, timeout=10.0) as client:
                response = await client.post(
                    live.url("/mcp"),
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "stateless-probe", "version": "1"},
                        },
                    },
                    headers={"Accept": "application/json, text/event-stream"},
                )
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("application/json")
                assert "mcp-session-id" not in response.headers
                assert response.json()["result"]["serverInfo"]["name"] == "annex-library"

            async with _mcp_session(live) as (session, init):
                assert init.server_info.name == "annex-library"
                assert init.server_info.version == EXPECTED_VERSION
                tools = await session.list_tools()
                assert {tool.name for tool in tools.tools} == EXPECTED_TOOLS
                payload = await _call_tool(session, "annex-lib-search", {"title": "heme"})
                assert "error" not in payload, payload
                assert payload["total_works"] == 1
                assert payload["works"]

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# 6. Concurrency E2E
# --------------------------------------------------------------------------- #


def test_live_concurrent_searches_scratch_and_status_health(manager: IndexManager) -> None:
    async def scenario() -> None:
        async with _live_http_server(manager) as live:
            async def search_task() -> dict[str, Any]:
                async with _mcp_session(live) as (session, _init):
                    return await _call_tool(session, "annex-lib-search", {"title": "heme"})

            async def status_task() -> dict[str, Any]:
                async with httpx2.AsyncClient(trust_env=False, timeout=15.0) as client:
                    response = await client.get(live.url("/status"))
                    assert response.status_code == 200
                    return response.json()

            async def health_task() -> dict[str, Any]:
                async with httpx2.AsyncClient(trust_env=False, timeout=15.0) as client:
                    response = await client.get(live.url("/health"))
                    assert response.status_code == 200
                    return response.json()

            results = await asyncio.gather(
                *(search_task() for _ in range(4)),
                *(status_task() for _ in range(4)),
                *(health_task() for _ in range(4)),
            )
            searches = results[:4]
            statuses = results[4:8]
            healths = results[8:]

            for payload in searches:
                assert "error" not in payload, payload
                assert payload["total_works"] == 1
                assert payload["works"]
                assert payload["works"][0]["versions"]
            for payload in statuses:
                assert payload["version"] == EXPECTED_VERSION
                assert payload["entries"] > 0
                assert payload["stale"] is False
                assert payload["last_error"] is None
            for payload in healths:
                assert payload["status"] == "ok"
                assert payload["ready"] is True
                assert payload["has_error"] is False
            assert manager.state.last_error is None

            async with httpx2.AsyncClient(trust_env=False, timeout=15.0) as client:
                final_health = await client.get(live.url("/health"))
                assert final_health.status_code == 200
                assert final_health.json()["ready"] is True
                assert final_health.json()["has_error"] is False

    asyncio.run(scenario())


def test_live_concurrent_saves_serialize_and_become_searchable(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    manager = IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)
    manager.start()
    try:
        before_head = _git(root, "rev-parse", "HEAD")
        entries = [
            (
                "concurrent-http-save-alpha",
                _selfhosted_metadata("Concurrent HTTP Alpha", "https://example.org/http-alpha"),
            ),
            (
                "concurrent-http-save-beta",
                _selfhosted_metadata("Concurrent HTTP Beta", "https://example.org/http-beta"),
            ),
        ]

        async def scenario() -> None:
            async with _live_http_server(manager) as live:
                async def save_task(
                    request_id: str, metadata: dict[str, Any]
                ) -> dict[str, Any]:
                    async with _mcp_session(live) as (session, _init):
                        return await _call_tool(
                            session,
                            "annex-lib-save",
                            {"metadata": metadata, "request_id": request_id},
                        )

                payloads = await asyncio.gather(
                    *(save_task(request_id, metadata) for request_id, metadata in entries)
                )
                assert len(payloads) == 2
                for payload in payloads:
                    assert "error" not in payload, payload
                    assert payload["status"] == "committed", payload
                    assert payload["replayed"] is False
                    assert re.fullmatch(r"[0-9a-f]{40}", payload["commit_sha"])
                    assert payload["bundle"].startswith("SelfHosted/")
                    assert payload["record_path"] == f"{payload['bundle']}/summary.md"
                    assert payload["metadata_path"] == f"{payload['bundle']}/metadata.json"
                    assert payload["entry_id"] == payload["id"]

                assert payloads[0]["id"] != payloads[1]["id"]
                assert payloads[0]["commit_sha"] != payloads[1]["commit_sha"]

                # The two commits form a serialized chain on top of the initial fixture commit.
                commits = {payload["commit_sha"] for payload in payloads}
                head = _git(root, "rev-parse", "HEAD")
                assert head in commits
                assert _git(root, "rev-list", "--count", f"{before_head}..{head}") == "2"
                ordered = sorted(
                    commits,
                    key=lambda sha: int(
                        _git(root, "rev-list", "--count", f"{before_head}..{sha}")
                    ),
                )
                assert _git(root, "rev-parse", f"{ordered[1]}^") == ordered[0]
                assert _git(root, "status", "--porcelain") == ""
                assert manager.state.last_error is None

                async with _mcp_session(live) as (session, _init):
                    for _request_id, metadata in entries:
                        found = await _call_tool(
                            session, "annex-lib-search", {"text": metadata["title"]}
                        )
                        assert found["total_works"] == 1, found
                        version = found["works"][0]["versions"][0]
                        matching = next(
                            payload
                            for payload in payloads
                            if payload["entry_id"] == version["entry_id"]
                        )
                        assert version["record_path"] == matching["record_path"]
                    all_saved = await _call_tool(
                        session, "annex-lib-search", {"collection": "SelfHosted"}
                    )
                    found_ids = {
                        version["entry_id"]
                        for work in all_saved["works"]
                        for version in work["versions"]
                    }
                    assert {payload["entry_id"] for payload in payloads} <= found_ids

        asyncio.run(scenario())
    finally:
        manager.stop()


def test_live_watch_concurrent_writes_reads_status_and_health(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    manager = IndexManager(
        Index(tmp_path / "watch-index.sqlite3", root), poll_interval=0.1, watch=True
    )
    manager.start()
    entries = [
        (
            f"watch-concurrent-{index}",
            _selfhosted_metadata(
                f"Watch Concurrent {index}",
                f"https://example.org/watch-{index}",
            ),
        )
        for index in range(2)
    ]
    try:
        async def scenario() -> None:
            async with _live_http_server(manager) as live:
                async def save_task(
                    request_id: str, metadata: dict[str, Any]
                ) -> dict[str, Any]:
                    async with _mcp_session(live) as (session, _init):
                        return await _call_tool(
                            session,
                            "annex-lib-save",
                            {"metadata": metadata, "request_id": request_id},
                        )

                async def search_task() -> dict[str, Any]:
                    async with _mcp_session(live) as (session, _init):
                        return await _call_tool(session, "annex-lib-search", {"title": "heme"})

                async def status_task() -> dict[str, Any]:
                    async with httpx2.AsyncClient(trust_env=False, timeout=20.0) as client:
                        response = await client.get(live.url("/status"))
                        assert response.status_code == 200
                        return response.json()

                async def health_task() -> tuple[int, dict[str, Any]]:
                    async with httpx2.AsyncClient(trust_env=False, timeout=20.0) as client:
                        response = await client.get(live.url("/health"))
                        return response.status_code, response.json()

                results = await asyncio.wait_for(
                    asyncio.gather(
                        *(save_task(request_id, metadata) for request_id, metadata in entries),
                        *(search_task() for _ in range(3)),
                        *(status_task() for _ in range(3)),
                        *(health_task() for _ in range(5)),
                    ),
                    timeout=45.0,
                )
                saves = results[:2]
                searches = results[2:5]
                statuses = results[5:8]
                healths = results[8:]

                for payload in saves:
                    assert "error" not in payload, payload
                    assert payload["status"] == "committed", payload
                    assert payload["replayed"] is False
                for payload in searches:
                    assert "error" not in payload, payload
                    assert payload["total_works"] >= 1
                for payload in statuses:
                    assert payload["version"] == EXPECTED_VERSION
                    assert payload["entries"] > 0
                for status_code, payload in healths:
                    assert status_code == 200
                    assert payload["status"] == "ok"
                    assert payload["ready"] is True
                    assert payload["has_error"] is False

                async with _mcp_session(live) as (session, _init):
                    for _request_id, metadata in entries:
                        found = await _call_tool(
                            session, "annex-lib-search", {"text": metadata["title"]}
                        )
                        assert found["total_works"] == 1, found

        asyncio.run(scenario())
    finally:
        manager.stop()


# --------------------------------------------------------------------------- #
# 7. Subprocess CLI E2E, SIGTERM shutdown and secret non-leakage
# --------------------------------------------------------------------------- #


def test_subprocess_cli_serves_bearer_auth_and_shuts_down_without_leaking_token(
    tmp_path: Path,
) -> None:
    root = build_fixture(tmp_path / "Library")
    index_path = tmp_path / "index.sqlite3"
    token = "subprocess-secret-token-8c41d9"
    token_file = tmp_path / "token.txt"
    # Leading/trailing whitespace proves the token file loader strips it.
    token_file.write_text(f"  {token}\n", encoding="utf-8")
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "annex_library.server",
            "--transport",
            "http",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--library",
            str(root),
            "--index",
            str(index_path),
            "--token-file",
            str(token_file),
        ],
        cwd=REPO,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    stdout = ""
    stderr = ""
    try:
        deadline = time.monotonic() + 30.0
        health_payload: dict[str, Any] | None = None
        with httpx2.Client(trust_env=False, timeout=2.0) as client:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    stdout, stderr = proc.communicate()
                    pytest.fail(
                        f"server exited before becoming ready (code {proc.returncode}): {stderr}"
                    )
                try:
                    response = client.get(f"{base_url}/health")
                except (httpx2.HTTPError, OSError):
                    time.sleep(0.1)
                    continue
                if response.status_code == 200:
                    payload = response.json()
                    if payload.get("ready") is True:
                        health_payload = payload
                        break
                time.sleep(0.05)

            assert health_payload is not None, f"server never became ready; stderr:\n{stderr}"
            assert health_payload["status"] == "ok"
            assert health_payload["service"] == "annex-library"
            assert health_payload["version"] == EXPECTED_VERSION
            assert health_payload["transport"] == "streamable-http"
            assert health_payload["has_error"] is False

            without_token = client.get(f"{base_url}/status")
            _assert_unauthorized(without_token)
            with_token = client.get(
                f"{base_url}/status", headers={"Authorization": f"Bearer {token}"}
            )
            assert with_token.status_code == 200
            status = with_token.json()
            assert status["version"] == EXPECTED_VERSION
            assert status["entries"] > 0
            assert status["stale"] is False

        proc.terminate()
        try:
            stdout, stderr = proc.communicate(timeout=20.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
            pytest.fail(f"server did not exit after SIGTERM; stderr:\n{stderr}")

        # Graceful shutdown returns from serve() normally, stops the manager,
        # and exits with status 0 rather than dying from the signal.
        assert proc.returncode == 0, (
            f"unclean exit {proc.returncode}; stderr:\n{stderr}"
        )
        assert (
            f"annex-library {EXPECTED_VERSION} listening on {base_url}/mcp" in stderr
        )
        assert "Application shutdown complete" in stderr
        assert token not in stderr, "Bearer token leaked into stderr"
        assert token not in stdout, "Bearer token leaked into stdout"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()


def test_library_root_has_no_hardcoded_default(capsys: pytest.CaptureFixture[str]) -> None:
    assert not hasattr(config_module, "DEFAULT_LIBRARY_ROOT")
    assert default_library_root() is None
    with pytest.raises(ValueError, match="ANNEX_LIBRARY_ROOT"):
        Config.from_env()

    for argv in (["--transport", "http"], ["--status"]):
        code = server_main(argv)
        assert code == 2
        err = capsys.readouterr().err
        assert "ANNEX_LIBRARY_ROOT" in err
