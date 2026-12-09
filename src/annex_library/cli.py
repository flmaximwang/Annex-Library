"""The ``annex-lib`` command line.

One invocation runs exactly one tool (or ``status``) against one Library
checkout, writes one JSON document to stdout and exits. There is no watchdog:
the selected tool performs its own freshness check, the manager is closed and
the process ends.

The subcommands and their flags come from :mod:`annex_library.tool_table`, the
same table that registers the MCP tools, so the two surfaces cannot drift.
Only ``status`` and the two payload conveniences (``@file`` and ``-`` for
stdin) are CLI-specific.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .catalog import COLLECTIONS
from .config import DEFAULT_LIBRARY_ROOT, ENV_LIBRARY_ROOT, Config
from .index import Index
from .refresh import IndexManager
from .server import status_payload
from .tool_table import TOOL_BY_COMMAND, ToolSpec, build_cli_parser
from .tools import ToolError

# Object-valued tool parameters whose CLI value may also be a file or stdin.
_PAYLOAD_FLAGS = {"--metadata", "--field-updates"}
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
            "Library checkout path (default: $ANNEX_LIBRARY_ROOT, the Git root of the "
            "current directory when it looks like a Library, or ~/digitalmind/Library)"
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
    """Build the full CLI parser from the shared tool table plus ``status``."""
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
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return Path(value) if value else None


def looks_like_library(root: Path) -> bool:
    """Return whether ``root`` is a Git checkout with the catalog's collections."""
    try:
        return root.is_dir() and (root / ".git").exists() and any(
            (root / collection).is_dir() for collection in COLLECTIONS
        )
    except OSError:
        return False


def resolve_library(explicit: str | None) -> Path:
    """Resolve the Library: flag > env > Git root of cwd > ~/digitalmind/Library."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    from_env = os.environ.get(ENV_LIBRARY_ROOT)
    if from_env:
        return Path(from_env).expanduser().resolve()
    git_root = _git_root(Path.cwd())
    if git_root is not None and looks_like_library(git_root):
        return git_root.resolve()
    return DEFAULT_LIBRARY_ROOT.expanduser().resolve()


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
        if param.type == "object" and not isinstance(kwargs.get(param.name), dict):
            flag = "--" + param.name.replace("_", "-")
            raise CLIError("usage", f"{flag} must be a JSON object", exit_code=2)


def _build_manager(namespace: argparse.Namespace) -> IndexManager:
    try:
        config = Config.from_env(
            library_root=resolve_library(getattr(namespace, "library", None)),
            index_path=getattr(namespace, "index", None),
        )
        config.check()
    except (FileNotFoundError, ValueError) as exc:
        raise CLIError("config", str(exc), exit_code=2) from exc
    return IndexManager(index=Index(config.index_path, config.library_root), watch=False)


def run(namespace: argparse.Namespace) -> dict:
    """Execute the selected command and return its JSON payload."""
    manager = _build_manager(namespace)
    try:
        if namespace.command == "status":
            manager.ensure_fresh()
            return status_payload(manager)
        spec = TOOL_BY_COMMAND[namespace.command]
        kwargs = {param.name: getattr(namespace, param.name) for param in spec.params}
        _validate_object_params(spec, kwargs)
        return spec.handler(manager, **kwargs)
    finally:
        manager.stop()


def _write_json(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _error_payload(code: str, message: str, detail: dict | None = None) -> dict:
    error = {"code": code, "message": message}
    if detail:
        error.update(detail)
    return {"error": error}


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command; return the process exit code."""
    try:
        namespace = build_parser().parse_args(
            _expand_payload_args(sys.argv[1:] if argv is None else argv)
        )
        _write_json(run(namespace))
        return 0
    except CLIError as exc:
        _write_json(_error_payload(exc.code, str(exc), exc.detail))
        return exc.exit_code
    except ToolError as exc:
        _write_json(_error_payload(exc.code, str(exc), exc.detail))
        return 1
    except Exception as exc:  # noqa: BLE001 - the CLI must still emit one JSON document
        _write_json(_error_payload("error", f"{type(exc).__name__}: {exc}"))
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
