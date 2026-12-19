#!/usr/bin/env python3
"""Migrate an Annex Library catalog ``config.json`` from schema 1 to schema 2.

The script is standalone: it uses only the Python standard library and does
not import ``annex_library``. It can migrate a checkout directory (containing
``config.json``) or a direct JSON config file path, either in place or to a
separate ``--output`` path, and can print a unified diff with ``--dry-run``.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

SCHEMA_2_COLLECTION_DEFAULTS: dict[str, dict[str, object]] = {
    "DOI": {
        "classification": "doi",
        "kind": "paper",
        "case_insensitive": True,
    },
    "ISBN": {
        "classification": "isbn",
        "kind": "book",
    },
    "Misc": {
        "auto_id": "utc_timestamp",
        "assets_dir": "assets",
        "kind": "misc-note",
    },
    "SelfHosted": {
        "auto_id": "utc_timestamp",
        "assets_dir": "assets",
        "kind": "document",
    },
    "Bilibili": {
        "assets_dir": "assets",
        "kind": "video-summary",
    },
    "YouTube": {
        "assets_dir": "assets",
        "kind": "video-summary",
    },
    "Vimeo": {
        "assets_dir": "assets",
        "kind": "video-summary",
    },
}


def migrate_config_dict(data: dict) -> dict:
    """Return a deep-copied schema-2 version of a schema-1 config dictionary.

    The input mapping is never mutated. Known v1 collections gain their
    explicit schema-2 keys via ``setdefault`` so user-supplied values win;
    custom collections, customized templates, and unknown keys are preserved
    verbatim.
    """
    if not isinstance(data, dict):
        raise ValueError("config must be a JSON object")

    schema = data.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int):
        raise ValueError(f"unsupported schema {schema!r}; expected 1")
    if schema == 2:
        raise ValueError("config is already schema 2")
    if schema != 1:
        raise ValueError(f"unsupported schema {schema!r}; expected 1")

    result = copy.deepcopy(data)

    if "collections" in result and not isinstance(result["collections"], dict):
        raise ValueError("collections must be an object")

    collections = result.get("collections", {})
    if isinstance(collections, dict):
        for name, defaults in SCHEMA_2_COLLECTION_DEFAULTS.items():
            if name not in collections:
                continue
            collection = collections[name]
            if not isinstance(collection, dict):
                raise ValueError(f"collections.{name} must be an object")
            for key, value in defaults.items():
                collection.setdefault(key, value)

    result["schema"] = 2
    return result


def _serialize(config: dict) -> str:
    return json.dumps(config, indent=2, ensure_ascii=False) + "\n"


def _atomic_write(path: Path, text: str, *, preserve_mode: bool) -> None:
    """Write ``text`` to ``path`` via a temporary file in the same directory."""
    parent = path.parent if str(path.parent) else Path(".")
    mode = None
    if preserve_mode:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            mode = None

    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Migrate an Annex Library config.json from schema 1 to schema 2. "
            "TARGET may be a Library checkout directory containing config.json "
            "or a direct path to a JSON config file."
        )
    )
    parser.add_argument(
        "target",
        help="Library checkout directory (containing config.json) or a JSON config file path.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Print a unified diff of the migrated config without writing anything.",
    )
    mode.add_argument(
        "--output",
        metavar="PATH",
        help="Write migrated JSON to PATH instead of overwriting the source config.",
    )
    return parser


def main(argv=None) -> int:
    """Run the schema 1 -> 2 migration CLI and return an exit status."""
    args = _build_parser().parse_args(argv)

    target = Path(args.target).expanduser()
    config_path = target / "config.json" if target.is_dir() else target

    try:
        original_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        print(f"error: config file not found: {config_path}", file=sys.stderr)
        return 1
    except UnicodeDecodeError as exc:
        print(f"error: {config_path} is not valid UTF-8: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: cannot read {config_path}: {exc.strerror or exc}", file=sys.stderr)
        return 1

    try:
        data = json.loads(original_text)
    except json.JSONDecodeError as exc:
        print(f"error: invalid JSON in {config_path}: {exc}", file=sys.stderr)
        return 1

    try:
        migrated = migrate_config_dict(data)
    except ValueError as exc:
        print(f"error: {config_path}: {exc}", file=sys.stderr)
        return 1

    migrated_text = _serialize(migrated)

    if args.dry_run:
        diff = difflib.unified_diff(
            original_text.splitlines(),
            migrated_text.splitlines(),
            fromfile=str(config_path),
            tofile=str(config_path),
            lineterm="",
        )
        for line in diff:
            print(line)
        return 0

    if args.output is not None:
        output_path = Path(args.output).expanduser()
        try:
            _atomic_write(output_path, migrated_text, preserve_mode=False)
        except OSError as exc:
            print(f"error: cannot write {output_path}: {exc.strerror or exc}", file=sys.stderr)
            return 1
        return 0

    try:
        _atomic_write(config_path, migrated_text, preserve_mode=True)
    except OSError as exc:
        print(f"error: cannot write {config_path}: {exc.strerror or exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
