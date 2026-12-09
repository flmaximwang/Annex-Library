"""One shared table of the Annex Library tools.

The table is the single source of truth for each tool's name, title,
description, parameters and implementation. ``server.py`` registers the MCP
tools from it, and the ``annex-lib`` CLI builds its argparse subcommands from
it, so the two surfaces cannot drift apart.

Parameter ``description`` values are CLI help text only. They are deliberately
not put into the MCP input schema: the published schema must stay exactly as it
was before the table existed (a pydantic model generated from the parameter
signature carries names, types and defaults but no per-parameter descriptions).

``schema_name`` is the legacy Python function name of a tool. Pydantic derives
the ``<name>Arguments`` title inside the MCP input schema from the callable's
``__name__``, so the table keeps the original names to keep ``tools/list``
byte-compatible.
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
    annex_lib_edit,
    annex_lib_locate_attachments,
    annex_lib_save,
    annex_lib_search,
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
            "inclusive captured date range, exact tags combined with AND, collection "
            "or free text. ISBN matching is hyphen- and space-insensitive, and free text also "
            "matches stored identifier values such as ISBN. Returns works grouped by work_id with "
            "the directly matched version, each version's archive locator (relative glance path), "
            "content revision, and tracked attachments. Set include_local_status=true to add "
            "batched git-annex local content availability for the returned page."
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
                description="Exact tag; repeat the flag to require several tags (AND).",
                nullable=True,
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
            Param("collection", "string", description="Collection name.", nullable=True),
            Param(
                "text",
                "string",
                description="Free text; also matches stored identifiers such as ISBN.",
                nullable=True,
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
        name="annex-lib-attachments",
        title="Locate archived attachments for one record",
        description=(
            "Return the tracked attachments of one bundle by record path (or entry id), "
            "with per-file role and, when refresh_local=true, a fresh filesystem probe "
            "of git-annex local content so placeholders are reported as missing."
        ),
        schema_name="attachments_tool",
        params=(
            Param("path", "string", description="Record path (relative glance path).", nullable=True),
            Param("entry_id", "string", description="Index entry id.", nullable=True),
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
        description="Read-only structural validation of one path or the whole checkout.",
        schema_name="check_tool",
        params=(
            Param(
                "path",
                "string",
                description="Path relative to the checkout; omit to check the whole checkout.",
                nullable=True,
            ),
        ),
        handler=annex_lib_check,
    ),
    ToolSpec(
        name="annex-lib-save",
        title="Archive a prepared entry in any catalog collection",
        description=(
            "Archive one prepared record in any catalog collection. metadata.collection selects "
            "DOI, ISBN, Misc, Bilibili, YouTube, Vimeo or SelfHosted: it is required for the video "
            "collections and SelfHosted, and may be omitted for DOI (inferred from doi), ISBN "
            "(from isbn) or Misc (from body). Pass SelfHosted explicitly: its metadata carries no "
            "identifier, so a SelfHosted save without collection is archived as a Misc note. "
            "metadata.body is always required and must be "
            "nonempty Markdown; never pass id, because the service allocates Misc and SelfHosted "
            "timestamp ids. The record layout follows the collection: DOI/DOI-<doi with / as _>/"
            "<journal>-<author>-<date>-<title>/<source>-glance.md, ISBN/ISBN-<isbn>/<source>-"
            "glance.md (an existing canonical ISBN-<isbn> directory with the same digits is reused), "
            "SelfHosted/<UTC timestamp>/<source>-glance.md, Misc/<UTC timestamp>/<title>.md, and "
            "<Platform>/<video_id>/<author>_<YYYY-MM-DD>_<short title>/summary.md. ISBN also needs "
            "isbn and authors (url may be empty); videos need video_id without path separators or "
            "whitespace, authors and a published date containing YYYY-MM-DD; SelfHosted accepts "
            "optional authors. staged_files are absolute paths: Markdown (.md) is committed as an "
            "ordinary Git file and everything else goes to git-annex, with an existing path "
            "reused only when its content is byte-identical. A save with nothing new returns "
            "unchanged; reuse request_id to make retries replay-safe, because a repeated request "
            "returns the original commit with replayed: true."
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
                description="Idempotency key for replay-safe retries.",
                nullable=True,
            ),
        ),
        handler=annex_lib_save,
    ),
    ToolSpec(
        name="annex-lib-edit",
        title="Patch one catalog record",
        description="Patch one catalog YAML record using a search result's path and revision.",
        schema_name="edit_tool",
        params=(
            Param("path", "string", required=True, description="Record path from a search result."),
            Param("revision", "string", required=True, description="Content revision from a search result."),
            Param("field_updates", "object", required=True, description="Field updates as a JSON object."),
            Param(
                "request_id",
                "string",
                description="Idempotency key for replay-safe retries.",
                nullable=True,
            ),
        ),
        handler=annex_lib_edit,
    ),
)

TOOL_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOLS}
TOOL_BY_COMMAND: dict[str, ToolSpec] = {spec.command: spec for spec in TOOLS}


def make_tool_callable(spec: ToolSpec, manager: IndexManager) -> Callable[..., dict]:
    """Return the MCP-facing callable for one table entry.

    The callable carries a synthesized signature so the published input schema
    is identical to the one the previous hand-written function produced, and it
    converts ``ToolError`` into the established ``{"error": ...}`` payload.
    """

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
    """Build the CLI parser: one subcommand per tool, one flag per parameter.

    ``common`` is an optional parent parser whose flags (``--library`` and
    ``--index`` for the real CLI) are accepted both before and after the
    subcommand. ``parser_class`` lets the caller substitute a parser that
    reports usage errors as JSON.
    """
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
