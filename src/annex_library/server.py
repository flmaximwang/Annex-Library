"""MCP server exposing the Annex Library catalog.

One MCP service (``annex-library``) serves exactly one Library checkout. The
catalog's source of truth is each bundle's ``metadata.json`` + ``summary.md``
pair in that checkout, Git holds history, git-annex owns attachments and the
SQLite index lives outside the checkout at ``ANNEX_LIBRARY_INDEX``.
"""

from __future__ import annotations

import argparse
import asyncio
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

Catalog rules (configured by ``config.json`` at the Library root):
* Every catalog record is a bundle directory containing both ``metadata.json``
  (structured metadata + optional ``sources``) and ``summary.md`` (pure Markdown,
  may be empty). Attachment-only folders are not synthesized into entries.
* Short IDs (``entry_id``): ``DOI-<doi with / -> _>``, ``ISBN-<isbn>``,
  ``<timestamp>`` (Misc/SelfHosted), or ``<video_id>`` (videos).
* Collections:
  - DOI: ``DOI/DOI-<encoded_doi>/{metadata.json, summary.md}`` (2 levels, flat)
  - ISBN: ``ISBN/ISBN-<isbn>/{metadata.json, summary.md}``
  - Misc / SelfHosted: ``<Collection>/<id>/{metadata.json, summary.md}``
  - Bilibili / YouTube: ``<Platform>/<video_id>/<author>_<YYYY-MM-DD>_*/{metadata.json, summary.md}``
  - Vimeo: ``Vimeo/<video_id>/{metadata.json, summary.md}``
* Non-``summary.md`` Markdown files inside a bundle are attachments, not catalog records.

Saving is available for every configured collection: ``body`` is optional
(defaults to empty ``summary.md``), ``stage`` defaults to ``"library"``,
``captured`` defaults to today (UTC), and ``tags`` defaults to ``[]``. When
staging a PDF with incomplete metadata, local extraction runs automatically and
falls back to online Crossref/OpenLibrary lookup unless ``local=true``.
``.md`` attachments are committed as Git files; everything else goes through
git-annex.

Tags are arbitrary-depth ``/``-separated hierarchical strings (for example
``Projects/4N课题``). ``annex-lib-search`` matches a tag and its descendants by
default; pass ``exact_tags=true`` for an exact tag match. ``annex-lib-tags``
lists the tag tree with direct/subtree counts, and ``annex-lib-tag`` adds,
removes, replaces, clears, or globally renames tags with a ``request_id``.
Search export (``--export DIR``) is a CLI-only flag on ``annex-lib search``,
not an MCP tool parameter.

Search uses ``metadata.json`` + ``summary.md`` FTS. Results are grouped by
``work_id``, name the matched ``entry_id``, and carry the bundle locator,
relative ``summary.md`` path, ``metadata.json`` revision, and tracked
attachments. Pass ``include_local_status=true`` for batched git-annex content
availability.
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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    transport = DEFAULT_TRANSPORT
    http_config: HttpConfig | None = None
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
            from .http_server import run_http_server

            assert http_config is not None
            run_http_server(server, manager, http_config)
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
