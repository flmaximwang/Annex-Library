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
import sys

from mcp.server.mcpserver import MCPServer

from . import __version__
from .config import Config
from .index import Index
from .refresh import IndexManager
from .tool_table import TOOLS, make_tool_callable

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

Search uses ``metadata.json`` + ``summary.md`` FTS. Results are grouped by
``work_id``, name the matched ``entry_id``, and carry the bundle locator,
relative ``summary.md`` path, ``metadata.json`` revision, and tracked
attachments. Pass ``include_local_status=true`` for batched git-annex content
availability.
"""


def build_server(manager: IndexManager) -> MCPServer:
    server = MCPServer(SERVICE_NAME, instructions=_INSTRUCTIONS, version=__version__)
    for spec in TOOLS:
        server.tool(name=spec.name, title=spec.title, description=spec.description)(
            make_tool_callable(spec, manager)
        )
    return server


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=SERVICE_NAME, description="Annex Library MCP service")
    parser.add_argument("--library", default=None, help="Library checkout path")
    parser.add_argument("--index", default=None, help="SQLite index path (outside the checkout)")
    parser.add_argument("--no-watch", action="store_true", help="disable the refresh watchdog")
    parser.add_argument("--rebuild", action="store_true", help="rebuild the index and exit")
    parser.add_argument("--status", action="store_true", help="print index status and exit")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    config = Config.from_env(library_root=args.library, index_path=args.index)
    config.check()
    manager = IndexManager(
        index=Index(config.index_path, config.library_root),
        watch=False if args.no_watch else config.watch,
    )
    if args.rebuild:
        manager.refresh_now(force=True)
        print(json_status(manager))
        manager.stop()
        return 0
    if args.status:
        manager.ensure_fresh()
        print(json_status(manager))
        manager.stop()
        return 0
    manager.start()
    server = build_server(manager)
    try:
        asyncio.run(server.run_stdio_async())
    finally:
        manager.stop()
    return 0


def status_payload(manager: IndexManager) -> dict:
    """Return the status document shared by ``--status`` and ``annex-lib status``."""
    return {"version": __version__, **manager.describe()}


def json_status(manager: IndexManager) -> str:
    return json.dumps(status_payload(manager), ensure_ascii=False, indent=2)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
