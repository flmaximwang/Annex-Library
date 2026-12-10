"""Focused tests for the ISBN identifier search criterion."""

from __future__ import annotations

from pathlib import Path

import pytest

from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.tools import ToolError, annex_lib_search

from tests.fixtures import ISBN_META, _run, _write, _write_json, build_fixture, clone_fixture

ISBN = "978-0-306-40615-7"
ISBN_DIGITS = "9780306406157"
ISBN_ENTRY_ID = f"ISBN-{ISBN}"
ISBN_BUNDLE = f"ISBN/{ISBN_ENTRY_ID}"
ISBN_SUMMARY = f"{ISBN_BUNDLE}/summary.md"


def _manager(root: Path, tmp_path: Path) -> IndexManager:
    manager = IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)
    manager.start()
    return manager


def test_isbn_matches_regardless_of_hyphenation_in_either_direction(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    manager = _manager(root, tmp_path)
    try:
        digits_only = annex_lib_search(manager, isbn=ISBN_DIGITS)
        assert digits_only["total_works"] == 1
        assert digits_only["works"][0]["matched_version"] == ISBN_ENTRY_ID
        assert digits_only["query"]["isbn"] == ISBN_DIGITS
        assert digits_only["works"][0]["versions"][0]["identifiers"]["isbn"] == ISBN

        spaced = annex_lib_search(manager, isbn="978 0 306 40615 7")
        assert spaced["total_works"] == 1
    finally:
        manager.stop()

    digits_root = clone_fixture(root, tmp_path / "DigitsLibrary")
    _write_json(digits_root, f"{ISBN_BUNDLE}/metadata.json", {**ISBN_META, "isbn": ISBN_DIGITS})
    _run(digits_root, "add", f"{ISBN_BUNDLE}/metadata.json")
    _run(digits_root, "commit", "-qm", "fixture: digits-only ISBN")
    manager = _manager(digits_root, tmp_path / "digits")
    try:
        hyphenated = annex_lib_search(manager, isbn=ISBN)
        assert hyphenated["total_works"] == 1
        assert hyphenated["works"][0]["matched_version"] == f"ISBN-{ISBN_DIGITS}"
        assert hyphenated["works"][0]["versions"][0]["identifiers"]["isbn"] == ISBN_DIGITS
    finally:
        manager.stop()


def test_free_text_search_finds_the_book_by_its_isbn(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    manager = _manager(root, tmp_path)
    try:
        for query in (ISBN, ISBN_DIGITS):
            payload = annex_lib_search(manager, text=query)
            assert payload["total_works"] == 1
            version = payload["works"][0]["versions"][0]
            assert version["record_path"] == ISBN_SUMMARY
            assert version["identifiers"]["isbn"] == ISBN
    finally:
        manager.stop()


@pytest.mark.parametrize("value", ["12345", "not-an-isbn", ISBN[:12]])
def test_invalid_isbn_argument_raises_invalid_argument(tmp_path: Path, value: str) -> None:
    root = build_fixture(tmp_path / "Library")
    manager = _manager(root, tmp_path)
    try:
        with pytest.raises(ToolError) as failure:
            annex_lib_search(manager, isbn=value)
        assert failure.value.code == "invalid_argument"
        assert "isbn is not a 10- or 13-digit ISBN" in str(failure.value)
    finally:
        manager.stop()


def test_unknown_isbn_returns_no_works(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    manager = _manager(root, tmp_path)
    try:
        payload = annex_lib_search(manager, isbn="978-1-4028-9462-6")
        assert payload["total_works"] == 0
        assert payload["works"] == []
    finally:
        manager.stop()
