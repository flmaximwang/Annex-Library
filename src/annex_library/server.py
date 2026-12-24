"""MCP server exposing the Annex Library catalog.

One MCP service (``annex-library``) serves exactly one Library checkout. The
catalog's source of truth is each bundle's ``metadata.json`` + ``summary.md``
pair in that checkout, Git holds history, git-annex owns attachments and the
SQLite index lives outside the checkout at ``ANNEX_LIBRARY_INDEX``.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import sys
from typing import TYPE_CHECKING

from . import __version__
from .config import (
    DEFAULT_SESSION_IDLE_TIMEOUT,
    DEFAULT_TRANSPORT,
    ENV_TRANSPORT,
    Config,
    HttpConfig,
    MaintenanceConfig,
    normalize_transport,
)
from .index import Index
from .refresh import IndexManager
from .tool_table import TOOLS, make_tool_callable

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

SERVICE_NAME = "annex-library"

_INSTRUCTIONS = """\
Annex Library catalog service. It serves one configured Library checkout.

Catalog rules (configured by the schema 2 ``config.json`` at the Library root):
* Every catalog record is a bundle directory containing both ``metadata.json``
  (structured metadata + optional ``sources``) and ``summary.md`` (pure Markdown,
  may be empty). Attachment-only folders are not synthesized into entries.
* Collections are arbitrary and config-driven: ``config.json`` declares each
  enabled collection's ``bundle`` and ``entry_id`` templates, ``encode``
  mappings, ``required`` fields, optional ``classification`` handler,
  ``auto_id`` template, ``assets_dir``, ``kind`` and ``format`` overrides.
  There is no built-in collection list and no default config.
* The bundle path depth comes from each collection's ``bundle`` template
  (for example one folder for a flat collection, two for a platform/video
  layout), and ``entry_id`` is rendered from the ``entry_id`` template. When a
  collection configures ``auto_id``, omitted auto-ID fields are generated from
  that template instead of being supplied by the caller.
* Collections whose ``classification`` is ``doi`` skip ``*-notes.md`` files;
  other collections keep them.
* Non-``summary.md`` Markdown files inside a bundle are attachments, not catalog records.
* Every top-level ``metadata.json`` key except ``sources`` is indexed as a
  searchable field, so custom metadata can be filtered with the ``fields``
  object on ``annex-lib-search`` (exact case-insensitive NFKC key/value match,
  combined with AND).

Saving is available for every collection enabled by ``config.json``:
``metadata.collection`` is required and must name an enabled collection;
``body`` is optional (defaults to empty ``summary.md``), ``stage`` defaults to
``"library"``, ``captured`` defaults to today (UTC), and ``tags`` defaults to
``[]``. Bundle layouts, ``assets_dir``, ``auto_id`` fields and required fields
all follow ``config.json``. When staging a PDF with incomplete metadata, local
extraction runs automatically and falls back to online Crossref/OpenLibrary
lookup unless ``local=true``. ``.md`` attachments are committed as Git files;
everything else goes through git-annex.

Tags are arbitrary-depth ``/``-separated hierarchical strings (for example
``Projects/4N课题``). ``annex-lib-search`` matches a tag and its descendants by
default; pass ``exact_tags=true`` for an exact tag match. ``annex-lib-tags``
lists the tag tree with direct/subtree counts, and ``annex-lib-tag`` adds,
removes, replaces, clears, or globally renames tags with a ``request_id``.
Search export (``--export DIR``) is a CLI-only flag on ``annex-lib search``,
not an MCP tool parameter.

Search runs over the rebuildable SQLite index of ``metadata.json`` +
``summary.md``. Every top-level metadata key except ``sources`` is
searchable; array and nested-object values are preserved, and scalar
sub-fields of nested objects and object arrays are indexed under dotted
keys (``<field>.<subkey>``, for example ``observations.source``,
``visits.note``, ``quotes.currency``, ``location.place``) for ``fields``
filtering and free-text search. Results are grouped by ``work_id``, name the
matched ``entry_id``, and carry the bundle locator, relative ``summary.md``
path, ``metadata.json`` revision, and tracked attachments. Pass ``fields`` to
filter by metadata key/value pairs (including dotted sub-keys), ``bbox`` or
``near`` + ``radius_km`` for generic GPS search over coordinates stored
anywhere in metadata (top-level ``lat``/``lon``, a nested object, or any
object array item), and ``include_local_status=true`` for batched git-annex
content availability.

``annex-lib-edit`` accepts ``field_updates`` with
``{"<field>": {"$append": <item or list>}}`` for any array field, plus
optional ``staged_files`` (absolute paths) to add attachments to the
bundle's assets directory in the same atomic commit.
``save`` also accepts ``staged_files``; files are copied byte-for-byte so
original bytes (including EXIF headers on images) are preserved verbatim.
Any metadata object carrying ``lat``/``lon`` (and optional ``alt_m``) is
validated as a finite WGS-84 pair, and any object carrying ``date`` is
validated as strict ISO ``YYYY-MM-DD`` (``metadata.gps.invalid`` /
``metadata.date.invalid``). Unknown fields are always preserved without
error.

``annex-lib-delete`` deletes one or more catalog bundles in one atomic Git
commit using ``git rm`` only (preserving Git history and git-annex objects
for recovery via ``git revert``). Each target in ``paths`` must be paired
positionally with its expected ``metadata.json`` SHA-1 in ``revisions``;
bundles with uncommitted local changes or untracked files are rejected with
``conflict``.
"""


def build_server(manager: IndexManager) -> MCPServer:
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(SERVICE_NAME, instructions=_INSTRUCTIONS, version=__version__)
    for spec in TOOLS:
        server.tool(name=spec.name, title=spec.title, description=spec.description)(
            make_tool_callable(spec, manager)
        )
    return server


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=SERVICE_NAME, description="Annex Library MCP service")
    parser.add_argument(
        "--library",
        default=None,
        help="Library checkout path (required unless $ANNEX_LIBRARY_ROOT is set)",
    )
    parser.add_argument("--index", default=None, help="SQLite index path (outside the checkout)")
    parser.add_argument("--no-watch", action="store_true", help="disable the refresh watchdog")
    parser.add_argument("--rebuild", action="store_true", help="rebuild the index and exit")
    parser.add_argument("--status", action="store_true", help="print index status and exit")
    parser.add_argument(
        "--transport",
        choices=("stdio", "http", "streamable-http"),
        default=None,
        help=f"MCP transport (default: ${ENV_TRANSPORT} or {DEFAULT_TRANSPORT})",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="HTTP listen host (default: $ANNEX_LIBRARY_HOST or 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP listen port (default: $ANNEX_LIBRARY_PORT or 8765)",
    )
    parser.add_argument(
        "--path",
        default=None,
        help="Streamable HTTP endpoint path (default: $ANNEX_LIBRARY_HTTP_PATH or /mcp)",
    )
    parser.add_argument("--token", default=None, help="Bearer token for HTTP transport")
    parser.add_argument(
        "--token-file",
        default=None,
        help="Read the HTTP Bearer token from a UTF-8 file",
    )
    parser.add_argument(
        "--allow-remote-no-auth",
        action="store_true",
        default=False,
        help="Allow binding a non-loopback host without authentication",
    )
    parser.add_argument(
        "--stateless",
        action="store_true",
        default=None,
        help="Run Streamable HTTP without server-side sessions",
    )
    parser.add_argument(
        "--json-response",
        action="store_true",
        default=False,
        help="Return JSON HTTP responses instead of SSE where supported",
    )
    parser.add_argument(
        "--session-idle-timeout",
        type=float,
        default=DEFAULT_SESSION_IDLE_TIMEOUT,
        help=(
            f"Idle timeout in seconds for stateful HTTP sessions "
            f"(default: {DEFAULT_SESSION_IDLE_TIMEOUT:g}; <=0 disables)"
        ),
    )
    parser.add_argument(
        "--auto-push",
        action="store_true",
        default=False,
        help=(
            "Push committed writes to the configured remote(s) "
            "(default: $ANNEX_LIBRARY_AUTO_PUSH or disabled)"
        ),
    )
    parser.add_argument(
        "--sync-interval",
        type=float,
        default=None,
        help=(
            "Periodic background sync interval in seconds for persistent HTTP mode "
            "(0 disables; default: $ANNEX_LIBRARY_SYNC_INTERVAL or disabled)"
        ),
    )
    parser.add_argument(
        "--sync-on-write",
        action="store_true",
        default=None,
        help=(
            "Trigger a debounced background sync after committed HTTP writes "
            "(default: $ANNEX_LIBRARY_SYNC_ON_WRITE or disabled)"
        ),
    )
    parser.add_argument(
        "--sync-debounce",
        type=float,
        default=None,
        help=(
            "Seconds to debounce write-triggered background sync "
            "(default: $ANNEX_LIBRARY_SYNC_DEBOUNCE or 3.0)"
        ),
    )
    parser.add_argument(
        "--sync-content-remote",
        default=None,
        metavar="REMOTE",
        help=(
            "git-annex remote to copy local content to during background sync "
            "(default: $ANNEX_LIBRARY_SYNC_CONTENT_REMOTE)"
        ),
    )
    parser.add_argument(
        "--sync-get",
        action="store_true",
        default=None,
        help=(
            "Run git annex get --auto during background sync to fetch wanted content "
            "(default: $ANNEX_LIBRARY_SYNC_GET or disabled)"
        ),
    )
    parser.add_argument(
        "--budget-gib",
        type=float,
        default=None,
        help=(
            "Local annex content budget in GiB for background eviction "
            "(0 disables; default: $ANNEX_LIBRARY_BUDGET_GIB or disabled)"
        ),
    )
    parser.add_argument(
        "--budget-interval",
        type=float,
        default=None,
        help=(
            "Seconds between disk budget checks "
            "(default: $ANNEX_LIBRARY_BUDGET_INTERVAL or 900.0)"
        ),
    )
    parser.add_argument(
        "--budget-mode",
        choices=("disk", "content"),
        default=None,
        help=(
            "What the budget measures: full local disk copies or annex content only "
            "(default: $ANNEX_LIBRARY_BUDGET_MODE or disk)"
        ),
    )
    parser.add_argument(
        "--budget-grace-days",
        type=float,
        default=None,
        help=(
            "Minimum age in days since first added to Git before budget eviction "
            "(default: $ANNEX_LIBRARY_BUDGET_GRACE_DAYS or 14.0)"
        ),
    )
    parser.add_argument(
        "--budget-require-remote",
        default=None,
        metavar="REMOTE",
        help=(
            "Require a copy on this remote before local budget eviction "
            "(default: $ANNEX_LIBRARY_BUDGET_REQUIRE_REMOTE)"
        ),
    )
    parser.add_argument(
        "--budget-dry-run",
        action="store_true",
        default=None,
        help=(
            "Report budget eviction plans without dropping files "
            "(default: $ANNEX_LIBRARY_BUDGET_DRY_RUN or disabled)"
        ),
    )
    return parser.parse_args(argv)


def _run_http_server(
    server: object,
    manager: IndexManager,
    http_config: HttpConfig,
    maintenance_config: MaintenanceConfig | None,
) -> None:
    from . import http_server as http_server_module

    runner = http_server_module.run_http_server
    try:
        parameters = list(inspect.signature(runner).parameters.values())
    except (TypeError, ValueError):
        parameters = []
    positional = [
        p
        for p in parameters
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in parameters)
    has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters)
    names = {p.name for p in parameters}
    if has_varargs or len(positional) >= 4:
        runner(server, manager, http_config, maintenance_config)  # type: ignore[arg-type]
    elif "maintenance_config" in names or has_varkw:
        runner(server, manager, http_config, maintenance_config=maintenance_config)  # type: ignore[arg-type]
    elif has_varkw or len(positional) >= 3:
        runner(server, manager, http_config)  # type: ignore[arg-type]


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    transport = DEFAULT_TRANSPORT
    http_config: HttpConfig | None = None
    maintenance_config: MaintenanceConfig | None = None
    if not (args.rebuild or args.status):
        try:
            transport = normalize_transport(
                args.transport
                if args.transport is not None
                else os.environ.get(ENV_TRANSPORT)
            )
            if transport == "streamable-http":
                http_config = HttpConfig.from_env(
                    host=args.host,
                    port=args.port,
                    path=args.path,
                    token=args.token,
                    token_file=args.token_file,
                    allow_remote_no_auth=args.allow_remote_no_auth,
                    stateless=args.stateless,
                    json_response=args.json_response,
                    session_idle_timeout=args.session_idle_timeout,
                )
                http_config.check()
                maintenance_config = MaintenanceConfig.from_env(
                    sync_interval=args.sync_interval,
                    sync_on_write=args.sync_on_write,
                    sync_debounce=args.sync_debounce,
                    sync_content_remote=args.sync_content_remote,
                    sync_get=args.sync_get,
                    budget_gib=args.budget_gib,
                    budget_interval=args.budget_interval,
                    budget_mode=args.budget_mode,
                    budget_grace_days=args.budget_grace_days,
                    budget_require_remote=args.budget_require_remote,
                    budget_dry_run=args.budget_dry_run,
                )
                maintenance_config.check()
        except (ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    try:
        config = Config.from_env(library_root=args.library, index_path=args.index)
        config.check()
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    manager = IndexManager(
        index=Index(config.index_path, config.library_root),
        watch=False if args.no_watch else config.watch,
        auto_push=bool(args.auto_push or config.auto_push),
    )
    try:
        if args.rebuild:
            manager.refresh_now(force=True)
            print(json_status(manager))
            return 0
        if args.status:
            manager.ensure_fresh()
            print(json_status(manager))
            return 0
        manager.start()
        server = build_server(manager)
        if transport == "streamable-http":
            assert http_config is not None
            _run_http_server(server, manager, http_config, maintenance_config)
        else:
            asyncio.run(server.run_stdio_async())
        return 0
    finally:
        manager.stop()


def status_payload(manager: IndexManager) -> dict:
    """Return the status document shared by ``--status`` and ``annex-lib status``."""
    return {"version": __version__, **manager.describe()}


def json_status(manager: IndexManager) -> str:
    return json.dumps(status_payload(manager), ensure_ascii=False, indent=2)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
