"""Acceptance tests for the ``annex-lib`` command line (ticket nrs.2).

The CLI is a thin transport over the tool table: each command must hand the
same arguments to the same handler as MCP and print the handler's payload. The
tests compare CLI output with the MCP callable over the same fixture Library and
normalize only genuinely per-process fields (index generation, build time and
elapsed milliseconds).
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

from annex_library import __version__, cli
from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.server import status_payload
from annex_library.tool_table import TOOL_BY_COMMAND, TOOL_BY_NAME, make_tool_callable
from tests.fixtures import clone_fixture
from tests.test_search import WILEY_DOI, WILEY_ENTRY_ID, WILEY_GLANCE


def _run(capsys, *argv: str) -> tuple[int, dict]:
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def _run_text(capsys, *argv: str) -> tuple[int, str]:
    code = cli.main(list(argv))
    return code, capsys.readouterr().out


def _normalize_read(payload: dict) -> dict:
    """Drop fields that legitimately differ between two index processes."""
    normalized = json.loads(json.dumps(payload))
    normalized.pop("took_ms", None)
    if isinstance(normalized.get("index"), dict):
        normalized["index"].pop("generation", None)
        normalized["index"].pop("built_at", None)
    return normalized


@pytest.fixture()
def cli_clone(fixture_library: Path, tmp_path: Path) -> Path:
    return clone_fixture(fixture_library, tmp_path / "Library")


@pytest.mark.parametrize(
    ("command", "kwargs", "tool_name"),
    [
        ("search", {"title": "heme"}, "annex-lib-search"),
        ("attachments", {"path": WILEY_GLANCE}, "annex-lib-attachments"),
        ("check", {"path": "DOI"}, "annex-lib-check"),
    ],
    ids=["search", "attachments", "check"],
)
def test_read_commands_return_the_mcp_payload(
    fixture_library, manager, tmp_path, capsys, command, kwargs, tool_name
):
    argv = [command]
    for key, value in kwargs.items():
        argv += [f"--{key.replace('_', '-')}", value]
    code, payload = _run(
        capsys, *argv, "--library", str(fixture_library), "--index", str(tmp_path / "cli.sqlite3")
    )
    assert code == 0

    expected = make_tool_callable(TOOL_BY_NAME[tool_name], manager)(**kwargs)
    assert _normalize_read(payload) == _normalize_read(expected)


def test_attachments_and_edit_accept_short_entry_id(cli_clone: Path, tmp_path: Path, capsys):
    root = cli_clone
    index = tmp_path / "cli.sqlite3"
    code, att = _run(
        capsys,
        "attachments",
        "--entry-id",
        WILEY_ENTRY_ID,
        "--library",
        str(root),
        "--index",
        str(index),
    )
    assert code == 0
    assert att["entry_id"] == WILEY_ENTRY_ID

    code, found = _run(
        capsys, "search", "--doi", WILEY_DOI, "--library", str(root), "--index", str(index)
    )
    assert code == 0
    version = found["works"][0]["versions"][0]
    code, edited = _run(
        capsys,
        "edit",
        "--path",
        WILEY_ENTRY_ID,
        "--revision",
        version["revision"],
        "--field-updates",
        json.dumps({"tags": [*version["tags"], "cli-id-edit"]}),
        "--request-id",
        "cli-edit-short-id",
        "--library",
        str(root),
        "--index",
        str(index),
    )
    assert code == 0
    assert edited["status"] == "committed"
    assert edited["entry_id"] == WILEY_ENTRY_ID


def test_status_returns_the_server_status_payload(fixture_library, manager, tmp_path, capsys):
    code, payload = _run(
        capsys,
        "status",
        "--library",
        str(fixture_library),
        "--index",
        str(tmp_path / "cli.sqlite3"),
    )
    assert code == 0

    expected = status_payload(manager)
    for key in ("version", "entries", "attachments", "diagnostics", "stale", "last_error"):
        assert payload[key] == expected[key], key
    assert Path(payload["library_root"]).resolve() == Path(expected["library_root"]).resolve()
    assert payload["version"] == __version__


def test_rebuild_forces_full_index_rebuild_even_when_fresh(fixture_library, tmp_path, capsys):
    index = tmp_path / "cli.sqlite3"
    first_code, first = _run(
        capsys,
        "status",
        "--library",
        str(fixture_library),
        "--index",
        str(index),
    )
    assert first_code == 0
    assert first["rebuilds"] == 1

    status_code, adopted = _run(
        capsys,
        "status",
        "--library",
        str(fixture_library),
        "--index",
        str(index),
    )
    assert status_code == 0
    assert adopted["rebuilds"] == 0

    rebuild_code, rebuilt = _run(
        capsys,
        "rebuild",
        "--library",
        str(fixture_library),
        "--index",
        str(index),
    )
    assert rebuild_code == 0
    assert rebuilt["rebuilds"] == 1
    assert rebuilt["entries"] == first["entries"]
    assert rebuilt["stale"] is False
    assert rebuilt["last_error"] is None


def test_rebuild_fails_with_invalid_config_when_config_missing(tmp_path, capsys):
    library = tmp_path / "EmptyLib"
    library.mkdir()
    index = tmp_path / "cli.sqlite3"

    code, payload = _run(
        capsys,
        "rebuild",
        "--library",
        str(library),
        "--index",
        str(index),
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_config"


def test_library_and_index_work_before_and_after_the_subcommand(fixture_library, tmp_path, capsys):
    index = tmp_path / "cli.sqlite3"
    before_code, before = _run(
        capsys,
        "--library",
        str(fixture_library),
        "search",
        "--title",
        "heme",
        "--index",
        str(index),
    )
    after_code, after = _run(
        capsys,
        "search",
        "--title",
        "heme",
        "--library",
        str(fixture_library),
        "--index",
        str(index),
    )
    assert before_code == after_code == 0
    assert _normalize_read(before) == _normalize_read(after)


def test_project_cwd_resolves_the_git_root(fixture_library, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("ANNEX_LIBRARY_ROOT", raising=False)
    monkeypatch.chdir(fixture_library / "Misc")

    code, payload = _run(capsys, "status", "--index", str(tmp_path / "cli.sqlite3"))
    assert code == 0
    assert Path(payload["library_root"]).resolve() == fixture_library.resolve()


def test_flag_wins_over_the_environment(fixture_library, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("ANNEX_LIBRARY_ROOT", str(tmp_path / "not-a-library"))

    code, payload = _run(
        capsys,
        "status",
        "--library",
        str(fixture_library),
        "--index",
        str(tmp_path / "cli.sqlite3"),
    )
    assert code == 0
    assert Path(payload["library_root"]).resolve() == fixture_library.resolve()


def test_missing_library_outside_checkout_exits_2(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("ANNEX_LIBRARY_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)

    code, payload = _run(capsys, "status", "--index", str(tmp_path / "cli.sqlite3"))
    assert code == 2
    assert payload["error"]["code"] == "config"
    assert "ANNEX_LIBRARY_ROOT" in payload["error"]["message"]


def test_save_and_edit_replay_the_mcp_payload(cli_clone: Path, tmp_path: Path, capsys):
    root = cli_clone
    index = tmp_path / "cli.sqlite3"
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 cli acceptance")
    metadata = {
        "collection": "Misc",
        "title": "CLI acceptance note",
        "body": "# CLI acceptance note\n",
        "source": "cli",
        "url": "https://example.test/cli",
        "published": "2026-12-09",
        "captured": "2026-12-09",
        "tags": ["cli"],
    }
    metadata_file = tmp_path / "metadata.json"
    metadata_file.write_text(json.dumps(metadata), encoding="utf-8")

    code, saved = _run(
        capsys,
        "save",
        "--metadata",
        f"@{metadata_file}",
        "--staged-files",
        str(pdf),
        "--request-id",
        "cli-save",
        "--library",
        str(root),
        "--index",
        str(index),
    )
    assert code == 0
    assert saved["status"] == "committed"
    assert saved["replayed"] is False

    manager = IndexManager(Index(tmp_path / "mcp.sqlite3", root), watch=False)
    manager.start()
    try:
        replayed = make_tool_callable(TOOL_BY_NAME["annex-lib-save"], manager)(
            metadata=metadata,
            staged_files=[str(pdf)],
            request_id="cli-save",
        )
        assert replayed["commit_sha"] == saved["commit_sha"]
        assert replayed["record_path"] == saved["record_path"]
        assert replayed["replayed"] is True

        found = make_tool_callable(TOOL_BY_NAME["annex-lib-search"], manager)(
            text="CLI acceptance note"
        )
        version = found["works"][0]["versions"][0]
        updates = {"tags": ["cli", "edited"]}

        code, edited = _run(
            capsys,
            "edit",
            "--path",
            version["record_path"],
            "--revision",
            version["revision"],
            "--field-updates",
            json.dumps(updates),
            "--request-id",
            "cli-edit",
            "--library",
            str(root),
            "--index",
            str(index),
        )
        assert code == 0
        assert edited["status"] == "committed"

        replay_edit = make_tool_callable(TOOL_BY_NAME["annex-lib-edit"], manager)(
            path=version["record_path"],
            revision=version["revision"],
            field_updates=updates,
            request_id="cli-edit",
        )
        assert replay_edit["commit_sha"] == edited["commit_sha"]
        assert replay_edit["replayed"] is True
    finally:
        manager.stop()


def test_save_reads_stdin_and_replays_under_one_request_id(cli_clone, tmp_path, capsys, monkeypatch):
    root = cli_clone
    index = tmp_path / "cli.sqlite3"
    metadata = {
        "collection": "Misc",
        "title": "CLI stdin note",
        "body": "# CLI stdin note\n",
        "source": "cli",
        "url": "https://example.test/stdin",
        "published": "2026-12-09",
        "captured": "2026-12-09",
        "tags": ["cli"],
    }
    argv = [
        "save",
        "--metadata",
        "-",
        "--request-id",
        "cli-stdin",
        "--library",
        str(root),
        "--index",
        str(index),
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(metadata)))
    code, first = _run(capsys, *argv)
    assert code == 0
    assert first["status"] == "committed"

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(metadata)))
    code, replay = _run(capsys, *argv)
    assert code == 0
    assert replay["replayed"] is True
    assert replay["commit_sha"] == first["commit_sha"]
    assert replay["record_path"] == first["record_path"]


def test_usage_errors_are_json_and_exit_2(capsys):
    code = cli.main(["not-a-command"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["error"]["code"] == "usage"


def test_invalid_inline_payload_is_a_usage_error(fixture_library, tmp_path, capsys):
    code = cli.main(
        [
            "save",
            "--metadata",
            "{not json",
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "cli.sqlite3"),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["error"]["code"] == "usage"


def test_unreadable_payload_file_is_a_usage_error(fixture_library, tmp_path, capsys):
    code = cli.main(
        [
            "save",
            "--metadata",
            f"@{tmp_path / 'missing.json'}",
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "cli.sqlite3"),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["error"]["code"] == "usage"


def test_config_errors_are_json_and_exit_2(tmp_path, capsys):
    code = cli.main(["status", "--library", str(tmp_path / "missing")])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["error"]["code"] == "config"


def test_operation_errors_are_json_and_exit_1(fixture_library, tmp_path, capsys):
    code = cli.main(
        [
            "check",
            "--path",
            "../outside",
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "cli.sqlite3"),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["error"]["code"] == "invalid_argument"


def test_omitted_request_id_is_auto_generated(cli_clone, tmp_path, capsys):
    metadata = {
        "collection": "Misc",
        "title": "CLI auto request",
        "body": "# CLI auto request\n",
        "source": "cli",
        "url": "https://example.test/auto",
        "published": "2026-12-09",
        "captured": "2026-12-09",
        "tags": ["cli"],
    }
    code, saved = _run(
        capsys,
        "save",
        "--metadata",
        json.dumps(metadata),
        "--library",
        str(cli_clone),
        "--index",
        str(tmp_path / "cli.sqlite3"),
    )
    assert code == 0
    assert saved["status"] == "committed"
    request_id = saved["request_id"]
    assert isinstance(request_id, str) and request_id
    assert request_id.isascii() and len(request_id) <= 256


def test_blank_request_id_is_an_operation_error(cli_clone, tmp_path, capsys):
    metadata = {
        "collection": "Misc",
        "title": "CLI blank request",
        "body": "# CLI blank request\n",
        "source": "cli",
        "url": "https://example.test/blank",
        "published": "2026-12-09",
        "captured": "2026-12-09",
        "tags": ["cli"],
    }
    for blank in ("", "   "):
        code = cli.main(
            [
                "save",
                "--metadata",
                json.dumps(metadata),
                "--request-id",
                blank,
                "--library",
                str(cli_clone),
                "--index",
                str(tmp_path / "cli.sqlite3"),
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        assert code == 1
        assert payload["error"]["code"] == "invalid_argument"


def test_version_prints_the_package_version(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == __version__


def test_search_table_formats_selected_keys(fixture_library, tmp_path, capsys):
    code, out = _run_text(
        capsys,
        "search",
        "--doi",
        WILEY_DOI,
        "--fmt",
        "table",
        "--keys",
        "title,collection,record_path",
        "--library",
        str(fixture_library),
        "--index",
        str(tmp_path / "cli.sqlite3"),
    )
    assert code == 0
    lines = out.splitlines()
    assert lines[0].split() == ["title", "collection", "record_path"]
    rows = [line for line in lines[2:] if line.strip()]
    assert len(rows) == 1
    assert "DOI" in rows[0]
    assert WILEY_GLANCE in rows[0]


def test_search_table_defaults_to_common_columns(fixture_library, tmp_path, capsys):
    code, out = _run_text(
        capsys,
        "search",
        "--doi",
        WILEY_DOI,
        "--fmt",
        "table",
        "--library",
        str(fixture_library),
        "--index",
        str(tmp_path / "cli.sqlite3"),
    )
    assert code == 0
    assert out.splitlines()[0].split() == ["title", "collection", "published", "record_path"]


def test_search_table_keys_are_repeatable_and_deduplicated(fixture_library, tmp_path, capsys):
    code, out = _run_text(
        capsys,
        "search",
        "--doi",
        WILEY_DOI,
        "--fmt",
        "table",
        "--keys",
        "title",
        "--keys",
        "collection,title",
        "--library",
        str(fixture_library),
        "--index",
        str(tmp_path / "cli.sqlite3"),
    )
    assert code == 0
    assert out.splitlines()[0].split() == ["title", "collection"]


def test_search_table_without_matches_is_header_only(fixture_library, tmp_path, capsys):
    code, out = _run_text(
        capsys,
        "search",
        "--title",
        "no-such-work-anywhere",
        "--fmt",
        "table",
        "--library",
        str(fixture_library),
        "--index",
        str(tmp_path / "cli.sqlite3"),
    )
    assert code == 0
    assert len([line for line in out.splitlines() if line.strip()]) == 2


def test_render_table_aligns_wide_characters():
    text = cli.render_table(
        ("title", "marker"),
        [{"title": "中文标题", "marker": "1"}, {"title": "abcd", "marker": "2"}],
    )
    lines = text.splitlines()
    prefixes = [line.split(marker, 1)[0] for line, marker in zip(lines[2:], "12")]
    assert lines[2].startswith("中文标题")
    assert cli._display_width(prefixes[0]) == cli._display_width(prefixes[1]) == 10


def test_keys_require_table_format(fixture_library, tmp_path, capsys):
    code, payload = _run(
        capsys,
        "search",
        "--doi",
        WILEY_DOI,
        "--keys",
        "title",
        "--library",
        str(fixture_library),
        "--index",
        str(tmp_path / "cli.sqlite3"),
    )
    assert code == 2
    assert payload["error"]["code"] == "usage"
    assert "--fmt table" in payload["error"]["message"]
