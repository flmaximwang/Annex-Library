"""Tests for the CLI-only ``annex-lib search --export`` surface."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

from annex_library import cli
from annex_library.export import MANIFEST_NAME, read_lnk_target, resolve_link_mode
from annex_library.server import build_server
from tests.fixtures import clone_fixture, drop_annex_content

WILEY_DOI = "10.1002/smll.202311661"
WILEY_ENTRY_ID = "DOI-10.1002_smll.202311661"
ARXIV_ENTRY_ID = "DOI-10.48550_arXiv.2310.10042"
WILEY_BUNDLE = f"DOI/{WILEY_ENTRY_ID}"
ARXIV_BUNDLE = f"DOI/{ARXIV_ENTRY_ID}"
WILEY_PDF = (
    f"{WILEY_BUNDLE}/Small - 2024 - Travaglini - Fabrication of "
    "Electronically Conductive Protein%E2%80%90Heme Nanowires.pdf"
)


def _run(capsys, *argv: str) -> tuple[int, dict]:
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def _run_text(capsys, *argv: str) -> tuple[int, str]:
    code = cli.main(list(argv))
    return code, capsys.readouterr().out


def _read_manifest(dest: Path) -> dict:
    return json.loads((dest / MANIFEST_NAME).read_text(encoding="utf-8"))


def _expected_rel(rel: str, link_mode: str) -> str:
    return f"{rel}.lnk" if link_mode == "shortcut" else rel


def _assert_exported_entry(
    dest: Path, rel: str, link_mode: str, expected_target: Path | None = None
) -> Path:
    link = dest / rel
    if link_mode == "shortcut":
        assert link.is_file() and not link.is_symlink()
        if expected_target is not None:
            assert read_lnk_target(link) == str(expected_target.resolve())
    else:
        assert link.is_symlink()
        if expected_target is not None:
            assert link.resolve() == expected_target.resolve()
    return link


def _search_argv(library: Path, index: Path, *args: str) -> list[str]:
    return [
        "search",
        *args,
        "--library",
        str(library),
        "--index",
        str(index),
    ]


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "fixture")
    env.setdefault("GIT_AUTHOR_EMAIL", "fixture@example.test")
    env.setdefault("GIT_COMMITTER_NAME", "fixture")
    env.setdefault("GIT_COMMITTER_EMAIL", "fixture@example.test")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}")
    return proc


# --------------------------------------------------------------------------- #
# End-to-end export
# --------------------------------------------------------------------------- #


def test_search_export_creates_symlinks_manifest_and_json_summary(
    fixture_library: Path, tmp_path: Path, capsys
) -> None:
    dest = tmp_path / "Export"
    index = tmp_path / "cli.sqlite3"
    code, payload = _run(
        capsys,
        *_search_argv(
            fixture_library,
            index,
            "--tags",
            "gamma-prefoldin",
            "--tags",
            "preprint",
            "--export",
            str(dest),
        ),
    )
    assert code == 0
    assert payload["works"][0]["matched_version"] == ARXIV_ENTRY_ID

    expected_mode = resolve_link_mode("auto")
    expected_rel = _expected_rel(f"DOI/{ARXIV_ENTRY_ID}", expected_mode)
    link = _assert_exported_entry(
        dest, expected_rel, expected_mode, fixture_library / ARXIV_BUNDLE
    )
    if expected_mode == "symlink":
        assert (link / "metadata.json").is_file()
    assert not (dest / _expected_rel(f"DOI/{WILEY_ENTRY_ID}", expected_mode)).exists()

    manifest = _read_manifest(dest)
    summary = payload["export"]
    assert summary["managed_paths"] == manifest["managed_paths"] == [expected_rel]
    assert summary["exported_count"] == manifest["exported_count"] == 1
    assert summary["link_mode"] == manifest["link_mode"] == expected_mode
    assert summary["manifest_path"] == str(dest.resolve() / MANIFEST_NAME)
    assert manifest["entries"][0]["entry_id"] == ARXIV_ENTRY_ID


def test_link_mode_shortcut_writes_valid_lnk_files(
    fixture_library: Path, tmp_path: Path, capsys
) -> None:
    dest = tmp_path / "Export"
    index = tmp_path / "cli.sqlite3"
    code, payload = _run(
        capsys,
        *_search_argv(
            fixture_library,
            index,
            "--doi",
            WILEY_DOI,
            "--export",
            str(dest),
            "--link-mode",
            "shortcut",
        ),
    )
    assert code == 0
    assert payload["export"]["link_mode"] == "shortcut"

    link = dest / "DOI" / f"{WILEY_ENTRY_ID}.lnk"
    assert link.is_file() and not link.is_symlink()
    assert read_lnk_target(link) == str(fixture_library.resolve() / WILEY_BUNDLE)

    manifest = _read_manifest(dest)
    assert manifest["link_mode"] == "shortcut"
    assert manifest["entries"][0]["link_type"] == "shortcut"
    assert manifest["entries"][0]["link_path"] == f"DOI/{WILEY_ENTRY_ID}.lnk"


# --------------------------------------------------------------------------- #
# Refresh aliases and conflicts
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("alias", ["--sync", "--overwrite"])
def test_sync_and_overwrite_refresh_existing_export(
    fixture_library: Path, tmp_path: Path, capsys, alias: str
) -> None:
    dest = tmp_path / "Export"
    index = tmp_path / "cli.sqlite3"

    code, first = _run(
        capsys,
        *_search_argv(
            fixture_library,
            index,
            "--doi",
            WILEY_DOI,
            "--export",
            str(dest),
        ),
    )
    expected_mode = resolve_link_mode("auto")
    old_rel = _expected_rel(f"DOI/{WILEY_ENTRY_ID}", expected_mode)
    assert code == 0
    assert first["export"]["managed_paths"] == [old_rel]
    old_link = _assert_exported_entry(
        dest, old_rel, expected_mode, fixture_library / WILEY_BUNDLE
    )

    user_file = dest / "README-user.txt"
    user_file.write_text("keep me", encoding="utf-8")
    personal = dest / "personal" / "keep.md"
    personal.parent.mkdir()
    personal.write_text("personal", encoding="utf-8")

    code, second = _run(
        capsys,
        *_search_argv(
            fixture_library,
            index,
            "--collection",
            "ISBN",
            "--export",
            str(dest),
            alias,
        ),
    )
    assert code == 0
    isbn_entry = second["works"][0]["matched_version"]
    isbn_link_rel = _expected_rel(f"ISBN/{isbn_entry}", expected_mode)
    assert second["export"]["removed_count"] == 1
    assert second["export"]["managed_paths"] == [isbn_link_rel]
    _assert_exported_entry(dest, isbn_link_rel, expected_mode)
    assert not old_link.exists() and not old_link.is_symlink()
    assert not (dest / "DOI").exists()
    assert user_file.read_text(encoding="utf-8") == "keep me"
    assert personal.read_text(encoding="utf-8") == "personal"
    assert _read_manifest(dest)["managed_paths"] == [isbn_link_rel]


def test_non_empty_export_without_sync_conflicts(
    fixture_library: Path, tmp_path: Path, capsys
) -> None:
    dest = tmp_path / "Export"
    dest.mkdir()
    marker = dest / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    index = tmp_path / "cli.sqlite3"

    code, payload = _run(
        capsys,
        *_search_argv(
            fixture_library,
            index,
            "--doi",
            WILEY_DOI,
            "--export",
            str(dest),
        ),
    )
    assert code == 1
    assert payload["error"]["code"] == "export_conflict"
    assert marker.read_text(encoding="utf-8") == "keep"
    assert not (dest / MANIFEST_NAME).exists()


# --------------------------------------------------------------------------- #
# Destination safety
# --------------------------------------------------------------------------- #


def test_export_destination_at_or_inside_library_is_invalid(
    fixture_library: Path, tmp_path: Path, capsys
) -> None:
    index = tmp_path / "cli.sqlite3"
    nested = fixture_library / "nested" / "export"

    for dest in (fixture_library, nested):
        code, payload = _run(
            capsys,
            *_search_argv(
                fixture_library,
                index,
                "--doi",
                WILEY_DOI,
                "--export",
                str(dest),
            ),
        )
        assert code == 1
        assert payload["error"]["code"] == "invalid_argument"

    assert not (fixture_library / MANIFEST_NAME).exists()
    assert not nested.exists()


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #


def test_fetch_gets_missing_annex_content_and_reports_present(
    fixture_library: Path, tmp_path: Path, capsys
) -> None:
    library = clone_fixture(fixture_library, tmp_path / "Library")
    store = tmp_path / "store"
    store.mkdir()
    _git(
        library,
        "annex",
        "initremote",
        "storage",
        "type=directory",
        f"directory={store}",
        "encryption=none",
    )
    _git(library, "annex", "copy", "--to", "storage", "--", WILEY_PDF)
    drop_annex_content(library, WILEY_PDF)

    dest = tmp_path / "Export"
    index = tmp_path / "cli.sqlite3"
    code, payload = _run(
        capsys,
        *_search_argv(
            library,
            index,
            "--doi",
            WILEY_DOI,
            "--export",
            str(dest),
            "--fetch",
        ),
    )
    assert code == 0
    expected_fetch = {
        "requested": True,
        "attempted": 1,
        "fetched": 1,
        "failed": 0,
        "errors": [],
    }
    assert payload["export"]["fetch"] == expected_fetch
    assert payload["export"]["missing_attachment_count"] == 0

    manifest = _read_manifest(dest)
    assert manifest["fetch"] == expected_fetch
    entry = manifest["entries"][0]
    pdf = next(item for item in entry["attachments"] if item["path"] == WILEY_PDF)
    assert pdf["local_content"] == "present"
    assert entry["missing_attachments"] == []
    assert (library / WILEY_PDF).is_file()


# --------------------------------------------------------------------------- #
# Output formats and pagination
# --------------------------------------------------------------------------- #


def test_table_format_with_export_keeps_stdout_clean(
    fixture_library: Path, tmp_path: Path, capsys
) -> None:
    index = tmp_path / "cli.sqlite3"
    json_code, json_payload = _run(
        capsys,
        *_search_argv(
            fixture_library,
            index,
            "--doi",
            WILEY_DOI,
        ),
    )
    assert json_code == 0
    expected_table = (
        cli.render_table(cli.DEFAULT_TABLE_KEYS, cli._table_rows(json_payload)) + "\n"
    )

    dest = tmp_path / "Export"
    code, out = _run_text(
        capsys,
        *_search_argv(
            fixture_library,
            index,
            "--doi",
            WILEY_DOI,
            "--fmt",
            "table",
            "--export",
            str(dest),
        ),
    )
    assert code == 0
    assert out == expected_table
    expected_mode = resolve_link_mode("auto")
    _assert_exported_entry(
        dest,
        _expected_rel(f"DOI/{WILEY_ENTRY_ID}", expected_mode),
        expected_mode,
        fixture_library / WILEY_BUNDLE,
    )
    manifest = _read_manifest(dest)
    assert manifest["exported_count"] == 1


def test_export_respects_pagination(
    fixture_library: Path, tmp_path: Path, capsys
) -> None:
    dest = tmp_path / "Export"
    index = tmp_path / "cli.sqlite3"
    code, payload = _run(
        capsys,
        *_search_argv(
            fixture_library,
            index,
            "--collection",
            "Misc",
            "--limit",
            "1",
            "--offset",
            "0",
            "--export",
            str(dest),
        ),
    )
    assert code == 0
    assert len(payload["works"]) == 1
    assert payload["export"]["exported_count"] == 1
    assert payload["export"]["total_works"] == 2

    manifest = _read_manifest(dest)
    assert len(manifest["entries"]) == 1
    assert manifest["query"]["limit"] == 1
    assert manifest["query"]["offset"] == 0
    entry = manifest["entries"][0]
    _assert_exported_entry(dest, entry["link_path"], manifest["link_mode"])


def test_multi_version_work_exports_only_matched_version(
    fixture_library: Path, tmp_path: Path, capsys
) -> None:
    dest = tmp_path / "Export"
    index = tmp_path / "cli.sqlite3"
    code, payload = _run(
        capsys,
        *_search_argv(
            fixture_library,
            index,
            "--doi",
            WILEY_DOI,
            "--export",
            str(dest),
        ),
    )
    assert code == 0
    work = payload["works"][0]
    assert work["matched_version"] == WILEY_ENTRY_ID
    assert {version["entry_id"] for version in work["versions"]} == {
        WILEY_ENTRY_ID,
        ARXIV_ENTRY_ID,
    }
    expected_mode = resolve_link_mode("auto")
    wiley_rel = _expected_rel(f"DOI/{WILEY_ENTRY_ID}", expected_mode)
    assert payload["export"]["managed_paths"] == [wiley_rel]
    _assert_exported_entry(
        dest, wiley_rel, expected_mode, fixture_library / WILEY_BUNDLE
    )
    assert not (dest / _expected_rel(f"DOI/{ARXIV_ENTRY_ID}", expected_mode)).exists()
    manifest = _read_manifest(dest)
    assert [entry["entry_id"] for entry in manifest["entries"]] == [WILEY_ENTRY_ID]


# --------------------------------------------------------------------------- #
# Companion flag validation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "extra",
    [
        ["--sync"],
        ["--overwrite"],
        ["--fetch"],
        ["--link-mode", "symlink"],
    ],
    ids=["sync", "overwrite", "fetch", "link-mode"],
)
def test_export_companion_flags_require_export(
    fixture_library: Path, tmp_path: Path, capsys, extra: list[str]
) -> None:
    index = tmp_path / "cli.sqlite3"
    code, payload = _run(
        capsys,
        *_search_argv(
            fixture_library,
            index,
            "--doi",
            WILEY_DOI,
            *extra,
        ),
    )
    assert code == 2
    assert payload["error"]["code"] == "usage"
    assert "--export" in payload["error"]["message"]


def test_link_mode_auto_without_export_is_accepted(
    fixture_library: Path, tmp_path: Path, capsys
) -> None:
    index = tmp_path / "cli.sqlite3"
    code, payload = _run(
        capsys,
        *_search_argv(
            fixture_library,
            index,
            "--doi",
            WILEY_DOI,
            "--link-mode",
            "auto",
        ),
    )
    assert code == 0
    assert "export" not in payload


# --------------------------------------------------------------------------- #
# MCP boundary
# --------------------------------------------------------------------------- #


def test_export_is_cli_only_and_not_exposed_over_mcp() -> None:
    tools = asyncio.run(build_server(None).list_tools())
    assert all("export" not in tool.name.lower() for tool in tools)

    search_tool = next(tool for tool in tools if tool.name == "annex-lib-search")
    properties = set(search_tool.input_schema["properties"])
    assert properties.isdisjoint(
        {
            "export",
            "export_dir",
            "sync",
            "overwrite",
            "fetch",
            "link_mode",
            "export_sync",
            "export_fetch",
            "export_link_mode",
        }
    )
