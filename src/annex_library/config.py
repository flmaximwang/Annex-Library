"""Configuration for the Annex Library MCP service.

The service always works against exactly one configured Library checkout.
The SQLite index deliberately lives *outside* that checkout so that rebuilding
or deleting it never shows up as a catalog change.
"""

from __future__ import annotations

import ipaddress
import math
import os
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

# Environment variable names are part of the public interface of the service.
ENV_LIBRARY_ROOT = "ANNEX_LIBRARY_ROOT"
ENV_INDEX_PATH = "ANNEX_LIBRARY_INDEX"
ENV_WATCH = "ANNEX_LIBRARY_WATCH"
ENV_TRANSPORT = "ANNEX_LIBRARY_TRANSPORT"
ENV_HOST = "ANNEX_LIBRARY_HOST"
ENV_PORT = "ANNEX_LIBRARY_PORT"
ENV_HTTP_PATH = "ANNEX_LIBRARY_HTTP_PATH"
ENV_TOKEN = "ANNEX_LIBRARY_TOKEN"
ENV_STATELESS = "ANNEX_LIBRARY_STATELESS"

DEFAULT_LIBRARY_ROOT = Path.home() / "digitalmind" / "Library"
INDEX_FILENAME = "index-v1.sqlite3"

DEFAULT_TRANSPORT = "stdio"
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765
DEFAULT_HTTP_PATH = "/mcp"
DEFAULT_SESSION_IDLE_TIMEOUT = 1800.0


def default_index_path() -> Path:
    """Return the default index path, which is never inside the checkout."""
    override = os.environ.get(ENV_INDEX_PATH)
    if override:
        return Path(override).expanduser()
    cache_home = os.environ.get("XDG_CACHE_HOME")
    if cache_home:
        base = Path(cache_home).expanduser() / "annex-library"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches" / "annex-library"
    else:
        base = Path.home() / ".cache" / "annex-library"
    return base / INDEX_FILENAME


def default_library_root() -> Path:
    override = os.environ.get(ENV_LIBRARY_ROOT)
    if override:
        return Path(override).expanduser()
    return DEFAULT_LIBRARY_ROOT


def normalize_transport(value: str | None) -> str:
    """Return the canonical transport name for a CLI/env value."""
    if value is None:
        return DEFAULT_TRANSPORT
    normalized = value.strip().lower()
    if not normalized or normalized == "stdio":
        return "stdio"
    if normalized in {"http", "streamable-http"}:
        return "streamable-http"
    raise ValueError(
        f"Invalid transport {value!r}; expected one of: stdio, http, streamable-http"
    )


def normalize_http_path(path: str) -> str:
    """Validate and normalize the Streamable HTTP endpoint path."""
    if not isinstance(path, str):
        raise ValueError("HTTP path must be a string")
    normalized = path.strip()
    if not normalized:
        raise ValueError("HTTP path must not be empty")
    if not normalized.startswith("/"):
        raise ValueError(f"HTTP path must start with '/': {path!r}")
    if any(
        character.isspace() or unicodedata.category(character).startswith("C")
        for character in normalized
    ):
        raise ValueError(
            f"HTTP path must not contain whitespace or control characters: {path!r}"
        )
    if len(normalized) > 1:
        normalized = normalized.rstrip("/") or "/"
    if normalized in {"/health", "/status"}:
        raise ValueError(f"HTTP path must not collide with the reserved endpoint {normalized}")
    return normalized


def is_loopback_host(host: str) -> bool:
    """Return whether ``host`` names a loopback address."""
    if not isinstance(host, str):
        return False
    candidate = host.strip()
    if not candidate:
        return False
    if candidate.lower() == "localhost":
        return True
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def load_token_file(path: str | os.PathLike[str]) -> str:
    """Read a Bearer token from a UTF-8 file."""
    token_path = Path(path).expanduser()
    if not token_path.is_file():
        raise FileNotFoundError(f"Token file not found: {token_path}")
    token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError(f"Token file is empty: {token_path}")
    return token


@dataclass(frozen=True)
class HttpConfig:
    host: str = DEFAULT_HTTP_HOST
    port: int = DEFAULT_HTTP_PORT
    path: str = DEFAULT_HTTP_PATH
    token: str | None = None
    allow_remote_no_auth: bool = False
    stateless: bool = False
    json_response: bool = False
    session_idle_timeout: float | None = DEFAULT_SESSION_IDLE_TIMEOUT

    @classmethod
    def from_env(
        cls,
        host: str | None = None,
        port: int | None = None,
        path: str | None = None,
        token: str | None = None,
        token_file: str | os.PathLike[str] | None = None,
        allow_remote_no_auth: bool = False,
        stateless: bool | None = None,
        json_response: bool = False,
        session_idle_timeout: float | None = DEFAULT_SESSION_IDLE_TIMEOUT,
    ) -> "HttpConfig":
        if token is not None and token_file is not None:
            raise ValueError("Cannot combine --token and --token-file")

        if token_file is not None:
            resolved_token: str | None = load_token_file(token_file)
        elif token is not None:
            stripped = token.strip()
            if not stripped:
                raise ValueError("HTTP token must not be empty")
            resolved_token = stripped
        else:
            resolved_token = os.environ.get(ENV_TOKEN, "").strip() or None

        raw_host = host if host is not None else (os.environ.get(ENV_HOST) or DEFAULT_HTTP_HOST)
        resolved_host = raw_host.strip()
        if resolved_host.startswith("[") and resolved_host.endswith("]"):
            inner = resolved_host[1:-1]
            try:
                ipaddress.IPv6Address(inner)
            except ValueError:
                pass
            else:
                resolved_host = inner

        if port is not None:
            resolved_port = port
        else:
            raw_port = os.environ.get(ENV_PORT)
            if raw_port is not None and raw_port.strip():
                try:
                    resolved_port = int(raw_port.strip())
                except ValueError as exc:
                    raise ValueError(
                        f"{ENV_PORT} must be an integer: {raw_port!r}"
                    ) from exc
            else:
                resolved_port = DEFAULT_HTTP_PORT

        resolved_path = normalize_http_path(
            path if path is not None else (os.environ.get(ENV_HTTP_PATH) or DEFAULT_HTTP_PATH)
        )

        if stateless is not None:
            resolved_stateless = bool(stateless)
        else:
            raw_stateless = os.environ.get(ENV_STATELESS, "0").strip().lower()
            if raw_stateless in {"1", "true", "yes", "on"}:
                resolved_stateless = True
            elif raw_stateless in {"0", "false", "no", "off", ""}:
                resolved_stateless = False
            else:
                raise ValueError(
                    f"{ENV_STATELESS} must be a boolean (1/true/yes/on or 0/false/no/off): "
                    f"{raw_stateless!r}"
                )

        if session_idle_timeout is None:
            resolved_timeout: float | None = None
        else:
            try:
                timeout = float(session_idle_timeout)
            except (TypeError, ValueError) as exc:
                raise ValueError("session_idle_timeout must be a number") from exc
            if not math.isfinite(timeout):
                raise ValueError("session_idle_timeout must be a finite number")
            resolved_timeout = None if timeout <= 0 else timeout

        return cls(
            host=resolved_host,
            port=resolved_port,
            path=resolved_path,
            token=resolved_token,
            allow_remote_no_auth=bool(allow_remote_no_auth),
            stateless=resolved_stateless,
            json_response=bool(json_response),
            session_idle_timeout=resolved_timeout,
        )

    def check(self) -> None:
        """Validate the HTTP configuration before the server starts."""
        if not isinstance(self.host, str) or not self.host.strip():
            raise ValueError("HTTP host must not be empty")
        if (
            not isinstance(self.port, int)
            or isinstance(self.port, bool)
            or not 1 <= self.port <= 65535
        ):
            raise ValueError(
                f"HTTP port must be an integer between 1 and 65535: {self.port!r}"
            )
        normalize_http_path(self.path)
        if self.token is not None and (
            not isinstance(self.token, str) or not self.token.strip()
        ):
            raise ValueError("HTTP token must not be empty")
        if self.session_idle_timeout is not None:
            timeout = self.session_idle_timeout
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout)
                or timeout <= 0
            ):
                raise ValueError(
                    "session_idle_timeout must be a positive finite number or None"
                )
        if (
            not is_loopback_host(self.host)
            and not self.token
            and not self.allow_remote_no_auth
        ):
            raise ValueError(
                f"Refusing to bind non-loopback host {self.host!r} without authentication; "
                "provide --token, --token-file, or ANNEX_LIBRARY_TOKEN, "
                "or pass --allow-remote-no-auth explicitly"
            )


@dataclass(frozen=True)
class Config:
    library_root: Path
    index_path: Path
    watch: bool = True

    @classmethod
    def from_env(
        cls,
        library_root: str | os.PathLike[str] | None = None,
        index_path: str | os.PathLike[str] | None = None,
    ) -> "Config":
        root = Path(library_root).expanduser() if library_root else default_library_root()
        idx = Path(index_path).expanduser() if index_path else default_index_path()
        watch_env = os.environ.get(ENV_WATCH, "1").strip().lower()
        watch = watch_env not in {"0", "false", "no", "off"}
        return cls(library_root=root.resolve(), index_path=idx.resolve(), watch=watch)

    def check(self) -> None:
        """Validate the configuration before any work is attempted."""
        if not self.library_root.is_dir():
            raise FileNotFoundError(
                f"Library checkout not found: {self.library_root} "
                f"(set {ENV_LIBRARY_ROOT} or pass --library)"
            )
        if self.index_path.is_relative_to(self.library_root):
            raise ValueError(
                f"Index path {self.index_path} must live outside the Library checkout "
                f"{self.library_root}; set {ENV_INDEX_PATH} elsewhere."
            )
