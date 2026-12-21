"""Configuration for the Annex Library MCP service.

The service always works against exactly one configured Library checkout.
The SQLite index deliberately lives *outside* that checkout so that rebuilding
or deleting it never shows up as a catalog change.
"""

from __future__ import annotations

import hashlib
import ipaddress
import math
import os
import re
import sys
import unicodedata
from dataclasses import dataclass, field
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
ENV_AUTO_PUSH = "ANNEX_LIBRARY_AUTO_PUSH"
ENV_SYNC_INTERVAL = "ANNEX_LIBRARY_SYNC_INTERVAL"
ENV_SYNC_ON_WRITE = "ANNEX_LIBRARY_SYNC_ON_WRITE"
ENV_SYNC_DEBOUNCE = "ANNEX_LIBRARY_SYNC_DEBOUNCE"
ENV_SYNC_CONTENT_REMOTE = "ANNEX_LIBRARY_SYNC_CONTENT_REMOTE"
ENV_SYNC_GET = "ANNEX_LIBRARY_SYNC_GET"
ENV_BUDGET_GIB = "ANNEX_LIBRARY_BUDGET_GIB"
ENV_BUDGET_INTERVAL = "ANNEX_LIBRARY_BUDGET_INTERVAL"
ENV_BUDGET_MODE = "ANNEX_LIBRARY_BUDGET_MODE"
ENV_BUDGET_GRACE_DAYS = "ANNEX_LIBRARY_BUDGET_GRACE_DAYS"
ENV_BUDGET_REQUIRE_REMOTE = "ANNEX_LIBRARY_BUDGET_REQUIRE_REMOTE"
ENV_BUDGET_DRY_RUN = "ANNEX_LIBRARY_BUDGET_DRY_RUN"

INDEX_FILENAME = "index-v1.sqlite3"

DEFAULT_TRANSPORT = "stdio"
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765
DEFAULT_HTTP_PATH = "/mcp"
DEFAULT_SESSION_IDLE_TIMEOUT = 1800.0
DEFAULT_SYNC_DEBOUNCE = 3.0
DEFAULT_BUDGET_INTERVAL = 900.0
DEFAULT_BUDGET_MODE = "disk"
DEFAULT_BUDGET_GRACE_DAYS = 14.0


def _cache_slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-")[:40] or "library"


def default_index_path(library_root: str | os.PathLike[str] | None = None) -> Path:
    """Return the default index path, isolated per checkout when ``library_root`` is given."""
    override = os.environ.get(ENV_INDEX_PATH)
    if override:
        return Path(override).expanduser()
    cache_home = os.environ.get("XDG_CACHE_HOME")
    if cache_home:
        base = Path(cache_home).expanduser() / "annex-library"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches" / "annex-library"
    elif sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        base = Path(os.environ["LOCALAPPDATA"]) / "annex-library"
    else:
        base = Path.home() / ".cache" / "annex-library"
    if library_root is None:
        return base / INDEX_FILENAME
    resolved = Path(library_root).expanduser().resolve()
    digest = hashlib.sha256(
        str(resolved).encode("utf-8", "surrogateescape")
    ).hexdigest()[:12]
    return base / f"{_cache_slug(resolved.name)}-{digest}.sqlite3"


def default_library_root() -> Path | None:
    override = os.environ.get(ENV_LIBRARY_ROOT, "").strip()
    if override:
        return Path(override).expanduser()
    return None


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


def _normalize_http_host(raw_host: str) -> str:
    """Normalize an HTTP listen host without changing its meaning.

    ``localhost`` is matched case-insensitively and returned lowercased,
    bracketed IPv6 literals are unwrapped, and IPv6 zone identifiers or
    surrounding whitespace are stripped.
    """
    host = raw_host.strip()
    if not host:
        return host
    if host.lower() == "localhost":
        return "localhost"
    if host.startswith("[") and host.endswith("]"):
        inner = host[1:-1].strip()
        nozone = inner.split("%", 1)[0]
        try:
            ipaddress.IPv6Address(nozone)
        except ValueError:
            pass
        else:
            host = nozone
    elif "%" in host:
        host = host.split("%", 1)[0]
    if host.lower() == "localhost":
        return "localhost"
    return host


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
        inner = candidate[1:-1].strip()
        nozone = inner.split("%", 1)[0]
        try:
            address = ipaddress.IPv6Address(nozone)
        except ValueError:
            return False
        return address == ipaddress.IPv6Address("::1")
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        return address == ipaddress.IPv6Address("::1")
    return address.is_loopback


def _validate_token(token: str, *, source: str) -> str:
    """Validate a Bearer token without ever echoing its value."""
    if not isinstance(token, str) or not token.strip():
        raise ValueError(f"{source} must not be empty")
    if any(not (0x21 <= ord(character) <= 0x7E) for character in token):
        raise ValueError(
            f"{source} must contain only printable ASCII characters without "
            "whitespace or control characters"
        )
    return token


def validate_remote_name(value: object, *, source: str) -> str:
    """Validate a Git/remote name without allowing option injection."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{source} must not be empty")
    if value.startswith("-"):
        raise ValueError(f"{source} must not start with '-'")
    if any(
        character.isspace() or unicodedata.category(character).startswith("C")
        for character in value
    ):
        raise ValueError(
            f"{source} must not contain whitespace or control characters"
        )
    return value


def _parse_bool_value(value: object, *, source: str) -> bool:
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        raise ValueError(
            f"{source} must be a boolean (1/true/yes/on or 0/false/no/off): {value!r}"
        )
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(
        f"{source} must be a boolean (1/true/yes/on or 0/false/no/off): {value!r}"
    )


def _parse_finite_float(
    value: object, *, source: str, allow_bool: bool = False
) -> float:
    if isinstance(value, bool) and not allow_bool:
        raise ValueError(f"{source} must be a finite number: {value!r}")
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{source} must be a finite number: {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{source} must be a finite number: {value!r}")
    return parsed


def _env_optional_float(
    name: str,
    explicit: object | None,
    *,
    default: float | None,
    disallow_zero: bool,
) -> float | None:
    raw: object | None = explicit
    source = _field_source(name)
    if raw is None:
        env = os.environ.get(name)
        if env is None or not env.strip():
            return default
        raw = env.strip()
    value = _parse_finite_float(raw, source=source)
    if disallow_zero:
        if value < 0:
            raise ValueError(f"{source} must not be negative: {value!r}")
        return None if value == 0 else value
    if value < 0:
        raise ValueError(f"{source} must not be negative: {value!r}")
    return value


def _env_positive_float(
    name: str, explicit: object | None, *, default: float
) -> float:
    raw: object | None = explicit
    if raw is None:
        env = os.environ.get(name)
        if env is None or not env.strip():
            return default
        raw = env.strip()
    value = _parse_finite_float(raw, source=_field_source(name))
    if value <= 0:
        raise ValueError(
            f"{_field_source(name)} must be a positive finite number: {value!r}"
        )
    return value


def _env_bool(
    name: str, explicit: object | None, *, default: bool
) -> bool:
    if explicit is not None:
        return _parse_bool_value(explicit, source=_field_source(name))
    env = os.environ.get(name)
    if env is None:
        return default
    return _parse_bool_value(env, source=_field_source(name))


def _env_remote(
    name: str, explicit: object | None
) -> str | None:
    raw: object | None = explicit
    if raw is None:
        env = os.environ.get(name)
        if env is None or not env.strip():
            return None
        raw = env
    return validate_remote_name(raw, source=_field_source(name))


_ENV_FIELD_NAMES = {
    ENV_SYNC_INTERVAL: "sync_interval",
    ENV_SYNC_ON_WRITE: "sync_on_write",
    ENV_SYNC_DEBOUNCE: "sync_debounce",
    ENV_SYNC_CONTENT_REMOTE: "sync_content_remote",
    ENV_SYNC_GET: "sync_get",
    ENV_BUDGET_GIB: "budget_gib",
    ENV_BUDGET_INTERVAL: "budget_interval",
    ENV_BUDGET_MODE: "budget_mode",
    ENV_BUDGET_GRACE_DAYS: "budget_grace_days",
    ENV_BUDGET_REQUIRE_REMOTE: "budget_require_remote",
    ENV_BUDGET_DRY_RUN: "budget_dry_run",
}


def _field_source(name: str) -> str:
    field = _ENV_FIELD_NAMES.get(name, name)
    return field if field == name else f"{field} ({name})"


def load_token_file(path: str | os.PathLike[str]) -> str:
    """Read a Bearer token from a UTF-8 file."""
    token_path = Path(path).expanduser()
    if not token_path.is_file():
        raise FileNotFoundError(f"Token file not found: {token_path}")
    token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError(f"Token file is empty: {token_path}")
    return _validate_token(token, source=f"Token file {token_path}")


@dataclass(frozen=True)
class HttpConfig:
    host: str = DEFAULT_HTTP_HOST
    port: int = DEFAULT_HTTP_PORT
    path: str = DEFAULT_HTTP_PATH
    token: str | None = field(default=None, repr=False)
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
            resolved_token = _validate_token(stripped, source="HTTP token")
        else:
            env_token = os.environ.get(ENV_TOKEN, "").strip()
            resolved_token = (
                _validate_token(env_token, source="HTTP token") if env_token else None
            )

        raw_host = host if host is not None else (os.environ.get(ENV_HOST) or DEFAULT_HTTP_HOST)
        resolved_host = _normalize_http_host(raw_host)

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
        if self.token is not None:
            _validate_token(self.token, source="HTTP token")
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
class MaintenanceConfig:
    """Opt-in background sync and local disk budget settings.

    Background maintenance is only ever started by the persistent Streamable
    HTTP server. Stdio, one-shot CLI modes, ``--status`` and ``--rebuild``
    ignore these settings entirely.
    """

    sync_interval: float | None = None
    sync_on_write: bool = False
    sync_debounce: float = DEFAULT_SYNC_DEBOUNCE
    sync_content_remote: str | None = None
    sync_get: bool = False
    budget_gib: float | None = None
    budget_interval: float = DEFAULT_BUDGET_INTERVAL
    budget_mode: str = DEFAULT_BUDGET_MODE
    budget_grace_days: float = DEFAULT_BUDGET_GRACE_DAYS
    budget_require_remote: str | None = None
    budget_dry_run: bool = False

    def __post_init__(self) -> None:
        for name in ("sync_interval", "budget_gib"):
            value = getattr(self, name)
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and value == 0
            ):
                object.__setattr__(self, name, None)

    @classmethod
    def from_env(
        cls,
        *,
        sync_interval: object | None = None,
        sync_on_write: object | None = None,
        sync_debounce: object | None = None,
        sync_content_remote: object | None = None,
        sync_get: object | None = None,
        budget_gib: object | None = None,
        budget_interval: object | None = None,
        budget_mode: object | None = None,
        budget_grace_days: object | None = None,
        budget_require_remote: object | None = None,
        budget_dry_run: object | None = None,
    ) -> "MaintenanceConfig":
        configured = cls(
            sync_interval=_env_optional_float(
                ENV_SYNC_INTERVAL, sync_interval, default=None, disallow_zero=True
            ),
            sync_on_write=_env_bool(
                ENV_SYNC_ON_WRITE, sync_on_write, default=False
            ),
            sync_debounce=_env_optional_float(
                ENV_SYNC_DEBOUNCE,
                sync_debounce,
                default=DEFAULT_SYNC_DEBOUNCE,
                disallow_zero=False,
            ),
            sync_content_remote=_env_remote(
                ENV_SYNC_CONTENT_REMOTE, sync_content_remote
            ),
            sync_get=_env_bool(ENV_SYNC_GET, sync_get, default=False),
            budget_gib=_env_optional_float(
                ENV_BUDGET_GIB, budget_gib, default=None, disallow_zero=True
            ),
            budget_interval=_env_positive_float(
                ENV_BUDGET_INTERVAL, budget_interval, default=DEFAULT_BUDGET_INTERVAL
            ),
            budget_mode=_resolve_budget_mode(budget_mode),
            budget_grace_days=_env_optional_float(
                ENV_BUDGET_GRACE_DAYS,
                budget_grace_days,
                default=DEFAULT_BUDGET_GRACE_DAYS,
                disallow_zero=False,
            ),
            budget_require_remote=_env_remote(
                ENV_BUDGET_REQUIRE_REMOTE, budget_require_remote
            ),
            budget_dry_run=_env_bool(
                ENV_BUDGET_DRY_RUN, budget_dry_run, default=False
            ),
        )
        configured.check()
        return configured

    @property
    def sync_enabled(self) -> bool:
        return self.sync_interval is not None or self.sync_on_write

    @property
    def budget_enabled(self) -> bool:
        return self.budget_gib is not None

    @property
    def enabled(self) -> bool:
        return self.sync_enabled or self.budget_enabled

    @property
    def effective_budget_remote(self) -> str | None:
        return self.budget_require_remote or self.sync_content_remote

    def check(self) -> None:
        """Validate every maintenance setting before the server starts."""
        for name, value in (
            ("sync_interval", self.sync_interval),
            ("budget_gib", self.budget_gib),
        ):
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(
                    f"{name} must be a positive finite number or None: {value!r}"
                )
        if not isinstance(self.sync_on_write, bool):
            raise ValueError("sync_on_write must be a boolean")
        if not isinstance(self.sync_get, bool):
            raise ValueError("sync_get must be a boolean")
        if not isinstance(self.budget_dry_run, bool):
            raise ValueError("budget_dry_run must be a boolean")
        for name, value, allow_zero in (
            ("sync_debounce", self.sync_debounce, True),
            ("budget_grace_days", self.budget_grace_days, True),
            ("budget_interval", self.budget_interval, False),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or (value < 0 if allow_zero else value <= 0)
            ):
                qualifier = "non-negative" if allow_zero else "positive"
                raise ValueError(
                    f"{name} must be a {qualifier} finite number: {value!r}"
                )
        if self.sync_content_remote is not None:
            validate_remote_name(
                self.sync_content_remote, source="sync_content_remote"
            )
        if self.budget_require_remote is not None:
            validate_remote_name(
                self.budget_require_remote, source="budget_require_remote"
            )
        if self.budget_mode not in {"disk", "content"}:
            raise ValueError(
                f"budget_mode must be one of 'disk' or 'content': {self.budget_mode!r}"
            )


def _resolve_budget_mode(explicit: object | None) -> str:
    if explicit is None:
        raw = os.environ.get(ENV_BUDGET_MODE)
        if raw is None or not raw.strip():
            return DEFAULT_BUDGET_MODE
        value = raw.strip().lower()
    else:
        if not isinstance(explicit, str):
            raise ValueError(
                f"budget_mode ({ENV_BUDGET_MODE}) must be one of 'disk' or "
                f"'content': {explicit!r}"
            )
        value = explicit.strip().lower()
    if value not in {"disk", "content"}:
        raise ValueError(
            f"budget_mode ({ENV_BUDGET_MODE}) must be one of 'disk' or "
            f"'content': {explicit if explicit is not None else raw!r}"
        )
    return value


@dataclass(frozen=True)
class Config:
    library_root: Path
    index_path: Path
    watch: bool = True
    auto_push: bool = False

    @classmethod
    def from_env(
        cls,
        library_root: str | os.PathLike[str] | None = None,
        index_path: str | os.PathLike[str] | None = None,
    ) -> "Config":
        root = Path(library_root).expanduser() if library_root else default_library_root()
        if root is None:
            raise ValueError(
                f"Library checkout path is required (pass --library or set {ENV_LIBRARY_ROOT})"
            )
        resolved_root = root.resolve()
        idx = Path(index_path).expanduser() if index_path else default_index_path(resolved_root)
        watch_env = os.environ.get(ENV_WATCH, "1").strip().lower()
        watch = watch_env not in {"0", "false", "no", "off"}
        auto_push_env = os.environ.get(ENV_AUTO_PUSH, "").strip().lower()
        if auto_push_env in {"1", "true", "yes", "on"}:
            auto_push = True
        elif auto_push_env in {"0", "false", "no", "off", ""}:
            auto_push = False
        else:
            raise ValueError(
                f"{ENV_AUTO_PUSH} must be a boolean (1/true/yes/on or 0/false/no/off): "
                f"{auto_push_env!r}"
            )
        return cls(
            library_root=resolved_root,
            index_path=idx.resolve(),
            watch=watch,
            auto_push=auto_push,
        )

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
