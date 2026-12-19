"""Multi-process behaviour of the rebuildable SQLite index (ticket nrs.3).

The index is a cache shared by every CLI invocation and by a long-lived MCP
process. These tests exercise the cases that only show up across processes:

* several CLI processes starting with no index (or a stale one) must not leave
  a corrupt database or fail with ``database is locked``;
* a fresh process must adopt an index whose snapshot digest already matches
  instead of rebuilding it;
* a CLI write must coexist with an MCP watchdog that keeps refreshing the same
  index.

Every CLI call is a real subprocess so the flock behaviour is exercised for
real rather than through a mocked lock.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.tool_table import TOOL_BY_NAME, make_tool_callable
from tests.fixtures import clone_fixture
from tests.test_search import WILEY_DOI, WILEY_GLANCE

CLI = [sys.executable, "-m", "annex_library.cli"]


def _cli(*argv: str, timeout: float = 180.0) -> tuple[int, dict]:
    """Run one CLI command in a separate process and parse its JSON document."""
    completed = subprocess.run(
        [*CLI, *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    return completed.returncode, json.loads(completed.stdout)


def _integrity(path: Path) -> tuple[str, int]:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0], conn.execute(
            "SELECT count(*) FROM entries"
        ).fetchone()[0]
    finally:
        conn.close()


@pytest.fixture()
def library(fixture_library: Path, tmp_path: Path) -> Path:
    return clone_fixture(fixture_library, tmp_path / "Library")


def _assert_consistent(payloads: list[dict], entry_count: int) -> None:
    expected = payloads[0]["entries"]
    assert expected > 0
    for payload in payloads:
        assert payload["entries"] == expected
        assert payload["attachments"] == payloads[0]["attachments"]
        assert payload["diagnostics"] == payloads[0]["diagnostics"]
        assert payload["stale"] is False
        assert payload["last_error"] is None
    assert expected == entry_count


@pytest.mark.parametrize("stale", [False, True], ids=["missing-index", "stale-index"])
def test_concurrent_cli_processes_share_one_rebuild(
    library: Path, tmp_path: Path, stale: bool
) -> None:
    """Six simultaneous CLI processes produce one consistent index, no errors."""
    index = tmp_path / "shared.sqlite3"
    if stale:
        code, first = _cli("status", "--library", str(library), "--index", str(index))
        assert code == 0
        assert first["rebuilds"] == 1
        glance = library / WILEY_GLANCE
        glance.write_text(glance.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    processes = [
        subprocess.Popen(
            [*CLI, "status", "--library", str(library), "--index", str(index)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        for _ in range(6)
    ]
    outputs = [process.communicate(timeout=180) for process in processes]
    assert [process.returncode for process in processes] == [0] * len(processes), outputs
    payloads = [json.loads(stdout) for stdout, _ in outputs]

    integrity, entries = _integrity(index)
    assert integrity == "ok"
    _assert_consistent(payloads, entries)
    # Exactly one process rebuilt; the rest adopted its index under the lock.
    assert sum(payload["build_ms"] > 0 for payload in payloads) == 1
    assert not Path(str(index) + ".building").exists()
    assert list(index.parent.glob("*.building")) == []


def test_new_manager_adopts_a_fresh_index(library: Path, tmp_path: Path) -> None:
    """A CLI process must not rebuild an index whose snapshot digest matches."""
    index = tmp_path / "adopt.sqlite3"
    builder = IndexManager(Index(index, library), watch=False)
    builder.start()
    built = builder.describe()
    builder.stop()

    adopter = IndexManager(Index(index, library), watch=False)
    adopter.start()
    try:
        adopted = adopter.describe()
        assert adopted["rebuilds"] == 0
        assert adopted["build_ms"] == 0.0
        assert adopted["entries"] == built["entries"]
        assert adopted["stale"] is False
        assert adopter.state.generation == 1
    finally:
        adopter.stop()

    glance = library / WILEY_GLANCE
    glance.write_text(glance.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    refreshed = IndexManager(Index(index, library), watch=False)
    refreshed.start()
    try:
        assert refreshed.describe()["rebuilds"] == 1
        assert refreshed.describe()["stale"] is False
    finally:
        refreshed.stop()


def test_corrupt_index_is_rebuilt(library: Path, tmp_path: Path) -> None:
    """A damaged cache file is replaced by a valid index, not served or fatal."""
    index = tmp_path / "corrupt.sqlite3"
    index.write_bytes(b"this is not a SQLite database")

    code, payload = _cli("status", "--library", str(library), "--index", str(index))
    assert code == 0, payload
    assert payload["rebuilds"] == 1
    assert payload["entries"] > 0
    assert payload["stale"] is False
    assert payload["last_error"] is None
    integrity, entries = _integrity(index)
    assert integrity == "ok"
    assert entries == payload["entries"]


def test_watchdog_and_cli_writes_coexist(library: Path, tmp_path: Path) -> None:
    """A CLI save/edit works while an MCP-style watchdog refreshes the index."""
    index = tmp_path / "coexist.sqlite3"
    manager = IndexManager(
        Index(index, library), poll_interval=0.02, check_interval=0.02, watch=True
    )
    manager.start()
    pdf = tmp_path / "coexistence.pdf"
    pdf.write_bytes(b"%PDF-1.4 coexistence")
    metadata = {
        "collection": "Misc",
        "title": "Coexistence note",
        "body": "# Coexistence note\n",
        "source": "cli",
        "url": "https://example.test/coexistence",
        "published": "2026-12-09",
        "captured": "2026-12-09",
        "tags": ["coexistence"],
    }
    search = make_tool_callable(TOOL_BY_NAME["annex-lib-search"], manager)
    save = make_tool_callable(TOOL_BY_NAME["annex-lib-save"], manager)
    edit = make_tool_callable(TOOL_BY_NAME["annex-lib-edit"], manager)

    def wait_for(predicate, what: str) -> dict:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            manager.ensure_fresh()
            payload = search(text="Coexistence note")
            if predicate(payload):
                return payload
            time.sleep(0.02)
        raise AssertionError(f"watchdog did not observe {what}: {manager.describe()}")

    try:
        code, saved = _cli(
            "save",
            "--metadata",
            json.dumps(metadata),
            "--staged-files",
            str(pdf),
            "--request-id",
            "coexist-save",
            "--library",
            str(library),
            "--index",
            str(index),
        )
        assert code == 0, saved
        assert saved["status"] == "committed"
        found = wait_for(lambda payload: payload["total_works"] == 1, "the CLI save")
        version = found["works"][0]["versions"][0]
        assert version["record_path"] == saved["record_path"]

        # The MCP-side view must serve exactly what the CLI committed.
        replay = save(metadata=metadata, staged_files=[str(pdf)], request_id="coexist-save")
        assert replay["replayed"] is True
        assert replay["commit_sha"] == saved["commit_sha"]

        updates = {"tags": ["coexistence", "edited"]}
        code, edited = _cli(
            "edit",
            "--path",
            version["record_path"],
            "--revision",
            version["revision"],
            "--field-updates",
            json.dumps(updates),
            "--request-id",
            "coexist-edit",
            "--library",
            str(library),
            "--index",
            str(index),
        )
        assert code == 0, edited
        assert edited["status"] == "committed"
        edited_payload = wait_for(
            lambda payload: payload["total_works"] == 1
            and "edited" in payload["works"][0]["versions"][0]["tags"],
            "the CLI edit",
        )
        assert "edited" in edited_payload["works"][0]["versions"][0]["tags"]

        replay_edit = edit(
            path=version["record_path"],
            revision=version["revision"],
            field_updates=updates,
            request_id="coexist-edit",
        )
        assert replay_edit["replayed"] is True
        assert replay_edit["commit_sha"] == edited["commit_sha"]
        assert manager.state.last_error is None
    finally:
        manager.stop()

    integrity, entries = _integrity(index)
    assert integrity == "ok"
    assert entries >= 1

    # A fresh CLI process still sees the committed record and the edited tag.
    code, payload = _cli(
        "search",
        "--text",
        "Coexistence note",
        "--library",
        str(library),
        "--index",
        str(index),
    )
    assert code == 0, payload
    assert payload["total_works"] == 1
    version = payload["works"][0]["versions"][0]
    assert "edited" in version["tags"]
    assert version["doi"] == ""  # Misc record, so the DOI search must not match
    code, wrong = _cli(
        "search",
        "--doi",
        WILEY_DOI,
        "--library",
        str(library),
        "--index",
        str(index),
    )
    assert code == 0, wrong
    assert any(work["versions"][0]["doi"] == WILEY_DOI for work in wrong["works"])
