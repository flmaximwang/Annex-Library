"""The ``annex-lib`` command line.

One invocation runs exactly one tool (or ``status`` / ``rebuild``) against one Library
checkout, writes one document to stdout and exits. The default document is the
agent-friendly JSON payload; ``search --fmt table`` renders the same results as
a human-readable table. There is no watchdog: the selected tool performs its own
freshness check, the manager is closed and the process ends.

The subcommands and their flags come from :mod:`annex_library.tool_table`, the
same table that registers the MCP tools, so the two surfaces cannot drift.
Only ``status``, ``rebuild``, the search output format (``--fmt``/``--keys``) and the two
payload conveniences (``@file`` and ``-`` for stdin) are CLI-specific.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .config import ENV_LIBRARY_ROOT, Config
from .export import ExportError, export_search_results
from .index import Index
from .refresh import IndexManager
from .server import status_payload
from .spec import SpecError
from .tool_table import TOOL_BY_COMMAND, ToolSpec, build_cli_parser
from .tools import ToolError

# Object-valued tool parameters whose CLI value may also be a file or stdin.
_PAYLOAD_FLAGS = {"--metadata", "--field-updates", "--fields", "--bbox"}
_PAYLOAD_HELP = (
    "Object payloads accept inline JSON, @path to read a UTF-8 JSON file, "
    "or - to read stdin."
)


class CLIError(Exception):
    """A failure that the CLI reports as one JSON error document."""

    def __init__(self, code: str, message: str, *, exit_code: int = 2, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.detail = detail or {}


class _JSONArgumentParser(argparse.ArgumentParser):
    """Report argparse usage failures through the JSON error channel."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise CLIError("usage", message, exit_code=2)


def _common_parser() -> argparse.ArgumentParser:
    """Flags accepted both before and after the subcommand.

    ``default=argparse.SUPPRESS`` keeps the two copies from overwriting each
    other: only the occurrence the user actually typed is present in the
    namespace.
    """
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--library",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help=(
            "Library checkout path (required unless $ANNEX_LIBRARY_ROOT is set "
            "or the current directory is inside a Library Git checkout)"
        ),
    )
    common.add_argument(
        "--index",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="SQLite index path outside the checkout (default: $ANNEX_LIBRARY_INDEX or the user cache)",
    )
    return common


def _subparsers(parser: argparse.ArgumentParser) -> argparse._SubParsersAction:
    return next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))


def build_parser(prog: str = "annex-lib") -> argparse.ArgumentParser:
    """Build the full CLI parser from the shared tool table plus ``status`` and ``rebuild``."""
    common = _common_parser()
    parser = build_cli_parser(prog, common=common, parser_class=_JSONArgumentParser)
    parser.add_argument("--version", action="version", version=__version__)

    subparsers = _subparsers(parser)
    subparsers.add_parser(
        "status",
        parents=[common],
        help="Print the index status",
        description="Report the resolved Library, index and freshness status.",
    )
    subparsers.add_parser(
        "rebuild",
        parents=[common],
        help="Force a full rebuild of the SQLite index",
        description="Force a full rescan and atomic rebuild of the SQLite index, then print status.",
    )
    search_parser = subparsers.choices["search"]
    search_parser.add_argument(
        "--fmt",
        choices=("json", "table"),
        default="json",
        help="Output format: agent-friendly JSON (default) or a human-readable table.",
    )
    search_parser.add_argument(
        "--keys",
        action="append",
        metavar="KEY[,KEY]",
        help=(
            "Columns for --fmt table, comma-separated or repeated "
            f"(default: {','.join(DEFAULT_TABLE_KEYS)})."
        ),
    )
    search_parser.add_argument(
        "--export",
        dest="export_dir",
        metavar="DIR",
        default=None,
        help=(
            "Export matched bundles as directory symlinks (Unix) or .lnk shortcuts "
            "(Windows) plus manifest.json."
        ),
    )
    search_parser.add_argument(
        "--sync",
        "--overwrite",
        dest="export_sync",
        action="store_true",
        default=False,
        help=(
            "Refresh an existing export directory by removing only previously managed "
            "links from manifest.json."
        ),
    )
    search_parser.add_argument(
        "--fetch",
        dest="export_fetch",
        action="store_true",
        default=False,
        help=(
            "Run git annex get for missing annex-tracked attachments before writing "
            "manifest.json."
        ),
    )
    search_parser.add_argument(
        "--link-mode",
        dest="export_link_mode",
        choices=("auto", "symlink", "shortcut"),
        default="auto",
        help="Link format (auto picks symlink on Unix and shortcut on Windows).",
    )
    search_parser.add_argument(
        "--field",
        dest="field_filters",
        action="append",
        metavar="KEY=VALUE",
        default=None,
        help=(
            "Filter by metadata key=value (repeatable, AND; exact case-insensitive NFKC "
            "match). Use --fields for contains/gt/gte/lt/lte operator objects."
        ),
    )
    tags_parser = subparsers.choices["tags"]
    tags_parser.add_argument(
        "--fmt",
        choices=("json", "tree"),
        default="json",
        help="Output format: agent-friendly JSON (default) or an indented tag tree.",
    )
    for command in ("save", "edit"):
        subparsers.choices[command].epilog = _PAYLOAD_HELP
    return parser


def _git_root(start: Path) -> Path | None:
    """Return the Git worktree root containing ``start``, if any."""
    try:
        result = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return Path(value) if value else None


def looks_like_library(root: Path) -> bool:
    """Return whether ``root`` is a Git checkout carrying a schema 2 ``config.json``."""
    try:
        return root.is_dir() and (root / ".git").exists() and (root / "config.json").is_file()
    except OSError:
        return False


def resolve_library(explicit: str | None) -> Path:
    """Resolve the Library: flag > env > Git root of cwd."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    from_env = os.environ.get(ENV_LIBRARY_ROOT, "").strip()
    if from_env:
        return Path(from_env).expanduser().resolve()
    git_root = _git_root(Path.cwd())
    if git_root is not None and looks_like_library(git_root):
        return git_root.resolve()
    raise ValueError(
        f"Library checkout path is required (pass --library, set {ENV_LIBRARY_ROOT}, "
        "or run inside a Library Git checkout)"
    )


def _read_payload(value: str, flag: str) -> str:
    """Expand ``@file`` and ``-`` for an object-valued parameter."""
    if value == "-":
        return sys.stdin.read()
    if value.startswith("@"):
        path = Path(value[1:]).expanduser()
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            reason = exc.strerror or str(exc)
            raise CLIError("usage", f"{flag}: cannot read {path}: {reason}", exit_code=2) from exc
    return value


def _expand_payload_args(argv: Sequence[str]) -> list[str]:
    """Turn ``--metadata @file`` / ``--metadata -`` into inline JSON before argparse."""
    expanded: list[str] = []
    index = 0
    while index < len(argv):
        argument = argv[index]
        flag = argument.split("=", 1)[0]
        if flag in _PAYLOAD_FLAGS:
            if "=" in argument:
                name, value = argument.split("=", 1)
                expanded.append(f"{name}={_read_payload(value, name)}")
                index += 1
                continue
            if index + 1 >= len(argv):
                # Leave it to argparse to report the missing value.
                expanded.append(argument)
                index += 1
                continue
            expanded.extend([argument, _read_payload(argv[index + 1], argument)])
            index += 2
            continue
        expanded.append(argument)
        index += 1
    return expanded


def _validate_object_params(spec: ToolSpec, kwargs: dict[str, Any]) -> None:
    for param in spec.params:
        if (
            param.type == "object"
            and not (param.nullable and kwargs.get(param.name) is None)
            and not isinstance(kwargs.get(param.name), dict)
        ):
            flag = "--" + param.name.replace("_", "-")
            raise CLIError("usage", f"{flag} must be a JSON object", exit_code=2)


def parse_field_filters(
    raw_filters: Sequence[str] | None,
    base_fields: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Merge repeatable ``--field KEY=VALUE`` pairs with a ``--fields`` object."""
    if base_fields is None and not raw_filters:
        return None
    merged: dict[str, Any] = dict(base_fields) if base_fields is not None else {}
    for item in raw_filters or ():
        if "=" not in item:
            raise CLIError(
                "usage", f"--field expects KEY=VALUE, got {item!r}", exit_code=2
            )
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise CLIError(
                "usage", f"--field requires a nonempty key: {item!r}", exit_code=2
            )
        merged[key] = value
    return merged


def _build_manager(namespace: argparse.Namespace) -> IndexManager:
    try:
        config = Config.from_env(
            library_root=resolve_library(getattr(namespace, "library", None)),
            index_path=getattr(namespace, "index", None),
        )
        config.check()
    except (FileNotFoundError, ValueError) as exc:
        raise CLIError("config", str(exc), exit_code=2) from exc
    return IndexManager(
        index=Index(config.index_path, config.library_root),
        watch=False,
        auto_push=config.auto_push,
    )


def run(namespace: argparse.Namespace) -> dict:
    """Execute the selected command and return its JSON payload."""
    manager = _build_manager(namespace)
    try:
        if namespace.command == "status":
            try:
                manager.ensure_fresh()
            except SpecError as exc:
                raise CLIError("invalid_config", str(exc), exit_code=1) from exc
            return status_payload(manager)
        if namespace.command == "rebuild":
            try:
                manager.refresh_now(force=True)
            except SpecError as exc:
                raise CLIError("invalid_config", str(exc), exit_code=1) from exc
            return status_payload(manager)
        spec = TOOL_BY_COMMAND[namespace.command]
        kwargs = {param.name: getattr(namespace, param.name) for param in spec.params}
        _validate_object_params(spec, kwargs)
        if namespace.command == "search":
            kwargs["fields"] = parse_field_filters(
                getattr(namespace, "field_filters", None),
                kwargs.get("fields"),
            )
        payload = spec.handler(manager, **kwargs)
        if namespace.command == "search" and namespace.export_dir:
            export_summary = export_search_results(
                manager.index.library_root,
                payload,
                Path(namespace.export_dir),
                sync=namespace.export_sync,
                fetch=namespace.export_fetch,
                link_mode=namespace.export_link_mode,
            )
            payload["export"] = export_summary
        return payload
    finally:
        manager.stop()


def _write_json(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _configure_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 on Windows consoles and pipes."""
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        encoding = getattr(stream, "encoding", None)
        reconfigure = getattr(stream, "reconfigure", None)
        if (
            callable(reconfigure)
            and isinstance(encoding, str)
            and encoding.replace("-", "").lower() != "utf8"
        ):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _error_payload(code: str, message: str, detail: dict | None = None) -> dict:
    error = {"code": code, "message": message}
    if detail:
        error.update(detail)
    return {"error": error}


DEFAULT_TABLE_KEYS = ("title", "collection", "published", "record_path")


def _display_width(text: str) -> int:
    """Terminal cells occupied by ``text`` (CJK wide characters count as two)."""
    width = 0
    for character in text:
        if unicodedata.combining(character):
            continue
        width += 2 if unicodedata.east_asian_width(character) in ("W", "F") else 1
    return width


def _cell(value: Any) -> str:
    """Render one table cell without newlines or tabs."""
    if value is None:
        return ""
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (list, tuple)):
        if all(isinstance(item, str) for item in value):
            text = ", ".join(value)
        else:
            text = json.dumps(value, ensure_ascii=False)
    elif isinstance(value, dict):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    else:
        text = str(value)
    return text.replace("\r", " ").replace("\n", " ").replace("\t", " ")


def _lookup(row: dict, key: str) -> Any:
    """Resolve ``key`` or a dotted path such as ``extra.platform``."""
    if key in row:
        return row[key]
    value: Any = row
    for part in key.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _table_rows(payload: dict) -> list[dict]:
    """Flatten each returned work to its matched version for one table row."""
    rows: list[dict] = []
    for work in payload.get("works") or []:
        versions = work.get("versions") or []
        matched = work.get("matched_version")
        version = next((item for item in versions if item.get("entry_id") == matched), None)
        if version is None and versions:
            version = versions[0]
        row = dict(version or {})
        row["work_id"] = work.get("work_id", "")
        row["matched_version"] = matched or ""
        row["version_count"] = len(versions)
        rows.append(row)
    return rows


def render_table(keys: Sequence[str], rows: Sequence[dict]) -> str:
    """Render selected keys as an aligned, borderless table."""
    columns = list(keys)
    cells = [[_cell(_lookup(row, key)) for key in keys] for row in rows]
    widths = [
        max([_display_width(keys[index]), *(_display_width(row[index]) for row in cells)])
        for index in range(len(keys))
    ]

    def line(values: Sequence[str]) -> str:
        return "  ".join(
            value + " " * (widths[index] - _display_width(value))
            for index, value in enumerate(values)
        ).rstrip()

    output = [line(columns), "  ".join("-" * width for width in widths)]
    output.extend(line(row) for row in cells)
    return "\n".join(output)


def _table_keys(raw: Sequence[str] | None) -> list[str]:
    """Normalize repeated/comma-separated ``--keys`` values, dropping duplicates."""
    if raw is None:
        return list(DEFAULT_TABLE_KEYS)
    keys: list[str] = []
    for group in raw:
        for part in group.split(","):
            key = part.strip()
            if key and key not in keys:
                keys.append(key)
    if not keys:
        raise CLIError("usage", "--keys must name at least one key", exit_code=2)
    return keys


def _write_table(payload: dict, keys: Sequence[str]) -> None:
    sys.stdout.write(render_table(keys, _table_rows(payload)) + "\n")


def render_tag_tree(payload: dict) -> str:
    """Render the hierarchical tag tree with two-space indentation per level."""
    lines: list[str] = []

    def visit(nodes: Sequence[dict], depth: int) -> None:
        for node in nodes:
            lines.append(
                "  " * depth
                + f"{node.get('name', '')} "
                + f"(total: {node.get('total_count', 0)}, direct: {node.get('direct_count', 0)})"
            )
            visit(node.get("children") or [], depth + 1)

    visit(payload.get("tree") or [], 0)
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command; return the process exit code."""
    _configure_stdio()
    try:
        namespace = build_parser().parse_args(
            _expand_payload_args(sys.argv[1:] if argv is None else argv)
        )
        table_keys: list[str] | None = None
        if namespace.command == "search":
            if not namespace.export_dir:
                if namespace.export_sync:
                    raise CLIError(
                        "usage", "--sync/--overwrite requires --export", exit_code=2
                    )
                if namespace.export_fetch:
                    raise CLIError("usage", "--fetch requires --export", exit_code=2)
                if namespace.export_link_mode != "auto":
                    raise CLIError(
                        "usage", "--link-mode requires --export", exit_code=2
                    )
            if namespace.keys and namespace.fmt != "table":
                raise CLIError("usage", "--keys requires --fmt table", exit_code=2)
            if namespace.fmt == "table":
                table_keys = _table_keys(namespace.keys)
        payload = run(namespace)
        if namespace.command == "tags" and namespace.fmt == "tree":
            sys.stdout.write(render_tag_tree(payload) + "\n")
        elif table_keys is not None:
            _write_table(payload, table_keys)
        else:
            _write_json(payload)
        return 0
    except CLIError as exc:
        _write_json(_error_payload(exc.code, str(exc), exc.detail))
        return exc.exit_code
    except ToolError as exc:
        _write_json(_error_payload(exc.code, str(exc), exc.detail))
        return 1
    except ExportError as exc:
        _write_json(_error_payload(exc.code, str(exc), exc.detail))
        return 1
    except Exception as exc:  # noqa: BLE001 - the CLI must still emit one JSON document
        _write_json(_error_payload("error", f"{type(exc).__name__}: {exc}"))
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
