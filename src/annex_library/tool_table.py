"""One shared table of the Annex Library tools.

The table is the single source of truth for each tool's name, title,
description, parameters and implementation. ``server.py`` registers the MCP
tools from it, and the ``annex-lib`` CLI builds its argparse subcommands from
it, so the two surfaces cannot drift apart.
"""

from __future__ import annotations

import argparse
import inspect
import json
from dataclasses import dataclass
from typing import Any, Callable, Literal, Sequence

from .refresh import IndexManager
from .tools import (
    ToolError,
    annex_lib_check,
    annex_lib_delete,
    annex_lib_edit,
    annex_lib_extract_metadata,
    annex_lib_locate_attachments,
    annex_lib_save,
    annex_lib_search,
    annex_lib_sync,
    annex_lib_tag,
    annex_lib_tags,
)

JsonType = Literal["string", "integer", "number", "boolean", "array", "object"]

_ANNOTATION_TYPES: dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "object": dict,
}


@dataclass(frozen=True)
class Param:
    """One tool parameter, shared by the MCP schema and the CLI flag."""

    name: str
    type: JsonType
    required: bool = False
    default: Any = None
    nullable: bool = False
    description: str = ""
    items: JsonType | None = None

    def annotation(self) -> Any:
        """Return the Python annotation that reproduces this schema type."""
        if self.type == "array":
            if self.items is None:
                raise ValueError(f"array parameter {self.name!r} needs an item type")
            base: Any = list[_ANNOTATION_TYPES[self.items]]  # type: ignore[valid-type]
        else:
            base = _ANNOTATION_TYPES[self.type]
        return base | None if self.nullable else base


@dataclass(frozen=True)
class ToolSpec:
    """A public tool and its implementation."""

    name: str
    title: str
    description: str
    schema_name: str
    params: tuple[Param, ...]
    handler: Callable[..., dict]

    @property
    def command(self) -> str:
        """CLI subcommand for this tool (the name without the ``annex-lib-`` prefix)."""
        return self.name.removeprefix("annex-lib-")

    def signature(self) -> inspect.Signature:
        """Build the signature pydantic uses to publish the MCP input schema."""
        parameters = [
            inspect.Parameter(
                param.name,
                inspect.Parameter.KEYWORD_ONLY,
                default=inspect.Parameter.empty if param.required else param.default,
                annotation=param.annotation(),
            )
            for param in self.params
        ]
        return inspect.Signature(parameters, return_annotation=dict)


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="annex-lib-search",
        title="Search the Annex Library",
        description=(
            "Search catalog records by exact DOI, exact ISBN, title keywords, coauthor surname, "
            "inclusive captured date range, hierarchical tags combined with AND (subtree "
            "matching by default; set exact_tags=true for exact matching), collection (any "
            "collection enabled by config.json), metadata field filters (fields: object of "
            "key/value pairs for exact case-insensitive NFKC matches, or operator objects "
            "supporting eq, contains, gt, gte, lt and lte, combined with AND) or free text. "
            "Field filters also address scalar sub-fields of nested objects and object arrays "
            "under dotted keys (for example observations.source, observations.place, "
            "visits.note, quotes.currency). "
            "GPS search selects records with WGS-84 coordinates anywhere in their metadata "
            "(top-level lat/lon, a nested object, or any object array whose items carry "
            "lat/lon) inside a WGS-84 bounding box (bbox: object with lat_min, lat_max, "
            "lon_min and lon_max) or within radius_km kilometres of near (\"lat,lon\", using "
            "exact Haversine distance), and can be combined with every other filter. "
            "Free text matches titles, authors, tags, summary.md body, custom metadata field "
            "values (including dotted sub-field values such as place names), and stored "
            "identifier values such as ISBN. "
            "ISBN matching is hyphen- and "
            "space-insensitive. Returns works grouped by work_id with the "
            "directly matched entry_id, each version's archive locator (summary.md and "
            "metadata.json paths), metadata revision, and tracked attachments. Set "
            "include_local_status=true to add batched git-annex local content availability."
        ),
        schema_name="search_tool",
        params=(
            Param("doi", "string", description="Exact DOI.", nullable=True),
            Param("isbn", "string", description="Exact ISBN; hyphens and spaces are ignored.", nullable=True),
            Param("title", "string", description="Title keywords.", nullable=True),
            Param("author", "string", description="Coauthor surname.", nullable=True),
            Param(
                "tags",
                "array",
                items="string",
                description=(
                    "Tag or hierarchical tag prefix; repeat the flag to require several tags (AND). "
                    "Matches the tag and its descendants unless exact_tags=true."
                ),
                nullable=True,
            ),
            Param(
                "exact_tags",
                "boolean",
                default=False,
                description="Match tags strictly without including descendant tags.",
            ),
            Param(
                "captured_from",
                "string",
                description="Inclusive captured date lower bound (ISO date).",
                nullable=True,
            ),
            Param(
                "captured_to",
                "string",
                description="Inclusive captured date upper bound (ISO date).",
                nullable=True,
            ),
            Param(
                "collection",
                "string",
                description="Collection name as enabled by config.json.",
                nullable=True,
            ),
            Param(
                "text",
                "string",
                description=(
                    "Free text; matches titles, authors, tags, summary.md body, custom "
                    "metadata field values (including dotted sub-field values), and stored "
                    "identifiers such as ISBN."
                ),
                nullable=True,
            ),
            Param(
                "fields",
                "object",
                nullable=True,
                description=(
                    "Metadata field filters: scalar values match exactly (case-insensitive "
                    "NFKC), or use an operator object with eq, contains, gt, gte, lt, or lte "
                    "(e.g. {\"sku\": {\"contains\": \"70-119\"}} or "
                    "{\"price\": {\"gte\": 100, \"lte\": 500}}). Dotted keys address scalar "
                    "sub-fields of nested objects and object arrays (e.g. "
                    "{\"observations.source\": \"plantnet\"}, "
                    "{\"visits.note\": {\"contains\": \"campus\"}}). Combined with AND."
                ),
            ),
            Param(
                "bbox",
                "object",
                nullable=True,
                description=(
                    'GPS bounding box object: {"lat_min", "lat_max", "lon_min", "lon_max"} '
                    "in WGS-84 decimal degrees; matches coordinates at top-level lat/lon, a "
                    "nested object, or any object array whose items carry lat/lon."
                ),
            ),
            Param(
                "near",
                "string",
                nullable=True,
                description=(
                    'Center coordinate "lat,lon" in WGS-84 decimal degrees for radius search '
                    "(requires radius_km) over coordinates anywhere in the metadata."
                ),
            ),
            Param(
                "radius_km",
                "number",
                nullable=True,
                description="Search radius in kilometers around near (>= 0; requires near).",
            ),
            Param("limit", "integer", default=20, description="Maximum works to return (1-100)."),
            Param("offset", "integer", default=0, description="Number of works to skip."),
            Param(
                "include_local_status",
                "boolean",
                default=False,
                description="Add git-annex local content availability for the returned page.",
            ),
            Param(
                "include_attachments",
                "boolean",
                default=True,
                description="Include tracked attachments for each version.",
            ),
        ),
        handler=annex_lib_search,
    ),
    ToolSpec(
        name="annex-lib-tags",
        title="List hierarchical tags and counts",
        description=(
            "List the hierarchical tag tree with direct and subtree entry counts. Tags use '/' "
            "separators; set prefix to limit the result to the subtree rooted at that tag "
            "(a trailing '/' is accepted, so 'topic/' is treated as 'topic') and collection to "
            "filter by collection."
        ),
        schema_name="tags_tool",
        params=(
            Param(
                "prefix",
                "string",
                nullable=True,
                description=(
                    "Filter to the tag subtree rooted at this prefix. A single trailing '/' "
                    "is accepted (e.g. 'topic/' is treated as 'topic')."
                ),
            ),
            Param(
                "collection",
                "string",
                nullable=True,
                description="Collection name (or comma-separated list).",
            ),
        ),
        handler=annex_lib_tags,
    ),
    ToolSpec(
        name="annex-lib-tag",
        title="Add, remove, replace, or rename hierarchical tags",
        description=(
            "Update hierarchical tags on one or more catalog entries, or rename a tag and "
            "its whole subtree globally. Entry-targeted updates accept record paths, bundle "
            "paths, summary.md or metadata.json paths, or short entry_ids; pass add, remove, "
            "set_tags, or clear (mutually exclusive replacements). Pass both rename_from and "
            "rename_to without paths or other mutations to rename the tag and every "
            "descendant prefix across matching entries, preserving the remaining segments."
        ),
        schema_name="tag_tool",
        params=(
            Param(
                "paths",
                "array",
                items="string",
                nullable=True,
                description="Record path, bundle path, or short entry_id; repeat for batch updates.",
            ),
            Param(
                "add",
                "array",
                items="string",
                nullable=True,
                description="Tag to add; repeat for multiple tags.",
            ),
            Param(
                "remove",
                "array",
                items="string",
                nullable=True,
                description=(
                    "Tag to remove (exact case/NFKC-insensitive match); repeat for multiple tags."
                ),
            ),
            Param(
                "set_tags",
                "array",
                items="string",
                nullable=True,
                description="Replace entry tags with this list; repeat for multiple tags.",
            ),
            Param(
                "clear",
                "boolean",
                default=False,
                description="Remove all tags from the targeted entries.",
            ),
            Param(
                "revision",
                "string",
                nullable=True,
                description="Expected metadata.json Git blob SHA-1 (only allowed with a single path).",
            ),
            Param(
                "rename_from",
                "string",
                nullable=True,
                description="Global rename source tag prefix (renames exact tag and all descendants).",
            ),
            Param(
                "rename_to",
                "string",
                nullable=True,
                description="Global rename target tag prefix.",
            ),
            Param(
                "request_id",
                "string",
                nullable=True,
                description="Idempotency key for replay-safe retries (auto-generated when omitted).",
            ),
        ),
        handler=annex_lib_tag,
    ),
    ToolSpec(
        name="annex-lib-attachments",
        title="Locate archived attachments for one record",
        description=(
            "Return the tracked attachments of one bundle by record path, bundle path, or short "
            "entry_id, with per-file role and, when refresh_local=true, a fresh filesystem probe "
            "of git-annex local content so placeholders are reported as missing."
        ),
        schema_name="attachments_tool",
        params=(
            Param("path", "string", description="Record path, bundle path, or short entry_id.", nullable=True),
            Param("entry_id", "string", description="Short entry_id.", nullable=True),
            Param(
                "refresh_local",
                "boolean",
                default=False,
                description="Probe the filesystem for fresh git-annex local content.",
            ),
        ),
        handler=annex_lib_locate_attachments,
    ),
    ToolSpec(
        name="annex-lib-check",
        title="Check archive structure",
        description="Read-only structural validation of one path or the whole checkout against config.json.",
        schema_name="check_tool",
        params=(
            Param(
                "path",
                "string",
                description="Path relative to the checkout; omit to check the whole checkout.",
                nullable=True,
            ),
            Param(
                "as_of",
                "string",
                nullable=True,
                description=(
                    "Reference ISO date (YYYY-MM-DD, defaults to today UTC) for "
                    "date-based checks such as expired quotes."
                ),
            ),
        ),
        handler=annex_lib_check,
    ),
    ToolSpec(
        name="annex-lib-save",
        title="Archive a prepared entry in any catalog collection",
        description=(
            "Archive one entry as metadata.json + summary.md in any collection enabled by "
            "config.json. metadata.collection is required and must name an enabled collection; "
            "bundle and entry_id templates, encode mappings, required fields, classification, "
            "auto_id generation and assets_dir are all config-driven (schema 2). metadata.body "
            "is optional (defaults to empty summary.md). When staged_files includes a PDF with "
            "incomplete bibliography fields, local extraction runs automatically and falls back "
            "to online Crossref/OpenLibrary lookup unless local=true (--local). staged_files are "
            "absolute paths: .md files are committed as Git objects and everything else goes "
            "through git-annex."
        ),
        schema_name="save_tool",
        params=(
            Param("metadata", "object", required=True, description="Record metadata as a JSON object."),
            Param(
                "staged_files",
                "array",
                items="string",
                description="Absolute staged file path; repeat the flag for several files.",
                nullable=True,
            ),
            Param(
                "request_id",
                "string",
                description="Idempotency key for replay-safe retries (auto-generated when omitted).",
                nullable=True,
            ),
            Param(
                "local",
                "boolean",
                default=False,
                description="Force offline PDF metadata extraction without online Crossref/OpenLibrary lookup.",
            ),
        ),
        handler=annex_lib_save,
    ),
    ToolSpec(
        name="annex-lib-edit",
        title="Patch one catalog record",
        description=(
            "Patch metadata.json of one catalog record by path or short entry_id using a "
            "search result's revision. Append to any array field with field_updates "
            "{\"<field>\": {\"$append\": <item or list>}} (or replace the list wholesale), "
            "and optionally add staged files to the bundle's assets directory in the same "
            "atomic commit."
        ),
        schema_name="edit_tool",
        params=(
            Param("path", "string", required=True, description="Record path, bundle path, or short entry_id."),
            Param("revision", "string", required=True, description="Content revision of metadata.json from search."),
            Param(
                "field_updates",
                "object",
                required=True,
                description=(
                    "Field updates as a JSON object; use {\"<field>\": {\"$append\": "
                    "<item or list>}} to append to any array field."
                ),
            ),
            Param(
                "staged_files",
                "array",
                items="string",
                description="Absolute staged file path to add to the bundle; repeat the flag for several files.",
                nullable=True,
            ),
            Param(
                "request_id",
                "string",
                description="Idempotency key for replay-safe retries (auto-generated when omitted).",
                nullable=True,
            ),
        ),
        handler=annex_lib_edit,
    ),
    ToolSpec(
        name="annex-lib-delete",
        title="Delete one or more catalog entries",
        description=(
            "Delete one or more catalog bundles (metadata.json, summary.md, and all "
            "tracked attachments inside each bundle) in one atomic Git commit using "
            "git rm. Preserves Git history and git-annex objects so deletions remain "
            "recoverable via git revert. Each entry in paths (record path, bundle path, "
            "metadata.json/summary.md path, or short entry_id) must be paired positionally "
            "with its expected metadata.json Git blob SHA-1 revision from search. Refuses "
            "bundles with uncommitted local changes or untracked files."
        ),
        schema_name="delete_tool",
        params=(
            Param(
                "paths",
                "array",
                items="string",
                required=True,
                description=(
                    "Record path, bundle path, metadata.json/summary.md path, or short "
                    "entry_id; repeat for batch deletion."
                ),
            ),
            Param(
                "revisions",
                "array",
                items="string",
                required=True,
                description=(
                    "Expected metadata.json Git blob SHA-1 from search, paired "
                    "positionally with paths (one per path); repeat for batch deletion."
                ),
            ),
            Param(
                "request_id",
                "string",
                nullable=True,
                description="Idempotency key for replay-safe retries (auto-generated when omitted).",
            ),
        ),
        handler=annex_lib_delete,
    ),
    ToolSpec(
        name="annex-lib-extract-metadata",
        title="Extract PDF metadata and optionally enrich online",
        description=(
            "Inspect a local PDF (absolute path or Library-relative path/bundle) and extract "
            "catalog metadata using the collection rules in config.json. An explicit collection "
            "must be enabled by config.json; when omitted it is inferred from the Library path's "
            "leading collection directory. When bibliography fields are missing and local=false "
            "(--local is not passed), automatically queries Crossref or OpenLibrary by DOI/ISBN."
        ),
        schema_name="extract_metadata_tool",
        params=(
            Param("path", "string", required=True, description="Absolute PDF path or Library-relative bundle/PDF path."),
            Param(
                "collection",
                "string",
                description="Target collection name; must be enabled by config.json.",
                nullable=True,
            ),
            Param("doi", "string", description="Known DOI hint for Crossref lookup.", nullable=True),
            Param("isbn", "string", description="Known ISBN hint for OpenLibrary lookup.", nullable=True),
            Param(
                "local",
                "boolean",
                default=False,
                description="Force offline extraction only; disable Crossref/OpenLibrary network lookup.",
            ),
        ),
        handler=annex_lib_extract_metadata,
    ),
    ToolSpec(
        name="annex-lib-sync",
        title="Synchronize the Library with Git remotes",
        description=(
            "Pull and/or push Git commits and git-annex content between this Library "
            "checkout and its configured remote(s). direction defaults to both; use push "
            "or pull for one-way sync. content controls whether annexed file contents are "
            "transferred (default true). remote defaults to origin/first remote for plain "
            "Git and all configured remotes for git-annex. Unrelated dirty worktree files "
            "are never committed."
        ),
        schema_name="sync_tool",
        params=(
            Param(
                "remote",
                "string",
                nullable=True,
                description="Git remote name; defaults to configured remotes.",
            ),
            Param(
                "direction",
                "string",
                default="both",
                description='Sync direction: "both" (pull then push), "push", or "pull".',
            ),
            Param(
                "content",
                "boolean",
                default=True,
                description="Transfer git-annex file contents as well as Git metadata.",
            ),
        ),
        handler=annex_lib_sync,
    ),
)

TOOL_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOLS}
TOOL_BY_COMMAND: dict[str, ToolSpec] = {spec.command: spec for spec in TOOLS}


def make_tool_callable(spec: ToolSpec, manager: IndexManager) -> Callable[..., dict]:
    """Return the MCP-facing callable for one table entry."""

    def call(**kwargs: Any) -> dict:
        try:
            return spec.handler(manager, **kwargs)
        except ToolError as exc:
            return {"error": {"code": exc.code, "message": str(exc), **exc.detail}}

    call.__name__ = spec.schema_name
    call.__qualname__ = spec.schema_name
    call.__doc__ = spec.description
    call.__signature__ = spec.signature()  # type: ignore[attr-defined]
    return call


def _argument_type(param: Param) -> Any:
    if param.type == "array":
        if param.items is None:
            raise ValueError(f"array parameter {param.name!r} needs an item type")
        return _ANNOTATION_TYPES[param.items]
    if param.type == "object":
        return json.loads
    return _ANNOTATION_TYPES[param.type]


def _add_argument(parser: argparse.ArgumentParser, param: Param) -> None:
    option = "--" + param.name.replace("_", "-")
    kwargs: dict[str, Any] = {
        "dest": param.name,
        "required": param.required,
        "help": param.description,
    }
    if param.type == "boolean":
        kwargs["action"] = argparse.BooleanOptionalAction
        kwargs["default"] = param.default
    elif param.type == "array":
        kwargs["action"] = "append"
        kwargs["type"] = _argument_type(param)
        kwargs["default"] = param.default
    else:
        kwargs["type"] = _argument_type(param)
        kwargs["default"] = param.default
    parser.add_argument(option, **kwargs)


def build_cli_parser(
    prog: str = "annex-lib",
    *,
    common: argparse.ArgumentParser | None = None,
    parser_class: type[argparse.ArgumentParser] = argparse.ArgumentParser,
) -> argparse.ArgumentParser:
    """Build the CLI parser: one subcommand per tool, one flag per parameter."""
    parents = [common] if common is not None else []
    parser = parser_class(
        prog=prog,
        description="Annex Library command line, generated from the shared tool table.",
        parents=parents,
    )
    subparsers = parser.add_subparsers(
        dest="command", required=True, metavar="command", parser_class=parser_class
    )
    for spec in TOOLS:
        subparser = subparsers.add_parser(
            spec.command,
            parents=parents,
            help=spec.title,
            description=spec.description,
        )
        for param in spec.params:
            _add_argument(subparser, param)
    return parser


def parse_cli_args(
    argv: Sequence[str] | None = None,
    *,
    parser: argparse.ArgumentParser | None = None,
) -> tuple[ToolSpec, dict[str, Any]]:
    """Parse CLI arguments into the selected tool and its handler keyword arguments."""
    namespace = (parser or build_cli_parser()).parse_args(argv)
    spec = TOOL_BY_COMMAND[namespace.command]
    return spec, {param.name: getattr(namespace, param.name) for param in spec.params}
