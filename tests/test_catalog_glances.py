"""Acceptance tests for v0.4.0 metadata.json + summary.md bundles."""

from __future__ import annotations

import json
from pathlib import Path

from annex_library.catalog import catalog_snapshot
from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.tools import annex_lib_check, annex_lib_search
from annex_library.validation import check_catalog

from tests.fixtures import _pdf_bytes, _run, _write, _write_bytes, _write_json, build_fixture

ISBN = "978-0-306-40615-7"
ISBN_BUNDLE = f"ISBN/ISBN-{ISBN}"
ISBN_SUMMARY = f"{ISBN_BUNDLE}/summary.md"

SELFHOSTED_ID = "20261125T120037.076932Z"
SELFHOSTED_BUNDLE = f"SelfHosted/{SELFHOSTED_ID}"
SELFHOSTED_META = {
    "id": SELFHOSTED_ID,
    "title": "Field Report on Catalogs",
    "authors": ["Ada Lovelace"],
    "source": "internal",
    "url": "https://internal.example/report",
    "published": "2026-11-25",
    "captured": "2026-11-25",
    "stage": "library",
    "tags": ["report", "catalog"],
}


def _manager(root: Path, tmp_path: Path, *, started: bool = False) -> IndexManager:
    manager = IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)
    if started:
        manager.start()
    return manager


def _commit(root: Path, *paths: str) -> None:
    _run(root, "add", *paths)
    _run(root, "commit", "-qm", "fixture: " + ", ".join(paths))


def test_isbn_metadata_json_and_summary_keep_markdown_attachments(manager: IndexManager) -> None:
    payload = annex_lib_search(manager, collection="ISBN")
    assert payload["total_works"] == 1
    work = payload["works"][0]
    assert work["matched_version"] == f"ISBN-{ISBN}"

    version = work["versions"][0]
    assert version["entry_id"] == f"ISBN-{ISBN}"
    assert version["kind"] == "book"
    assert version["record_path"] == ISBN_SUMMARY
    assert version["title"] == "Quantum Chemistry"
    assert version["authors"] == ["Ira N. Levine"]
    assert version["identifiers"]["isbn"] == ISBN
    assert version["journal"] == "Springer"
    assert version["published"] == "2010"
    assert version["captured"] == "2026-11-25"
    assert version["extra"]["stage"] == "library"
    assert version["extra"]["publisher"] == "Springer"
    assert version["extra"]["edition"] == "5th"
    assert version["extra"]["language"] == "en"

    attachments = {a["path"]: a["role"] for a in version["attachments"]}
    assert attachments == {
        f"{ISBN_BUNDLE}/Levine. (2010). Quantum Chemistry. 5th ed..pdf": "document",
        f"{ISBN_BUNDLE}/ch01/verified.md": "file",
        f"{ISBN_BUNDLE}/ch01/skills/skill-x/SKILL.md": "file",
    }
    assert f"{ISBN_BUNDLE}/metadata.json" not in attachments
    assert ISBN_SUMMARY not in attachments


def test_attachment_only_bundle_is_not_synthesized_and_fails_check(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    legacy_bundle = "ISBN/ISBN-978-0-08-087776-1"
    _write_bytes(root, f"{legacy_bundle}/book.pdf", _pdf_bytes("legacy-book"))
    _run(root, "annex", "add", f"{legacy_bundle}/book.pdf")
    _commit(root, f"{legacy_bundle}/book.pdf")

    manager = _manager(root, tmp_path, started=True)
    try:
        # Whitelist: attachment-only bundles are NOT synthesized into catalog entries.
        assert annex_lib_search(manager, isbn="978-0-08-087776-1")["total_works"] == 0
        checked = annex_lib_check(manager, path=legacy_bundle)
        assert checked["ok"] is False
        assert {d["rule"] for d in checked["diagnostics"]} == {"bundle.layout"}
        assert {d["severity"] for d in checked["diagnostics"]} == {"error"}
    finally:
        manager.stop()


def test_selfhosted_bundle_with_metadata_json_and_assets(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    _write_json(root, f"{SELFHOSTED_BUNDLE}/metadata.json", SELFHOSTED_META)
    _write(root, f"{SELFHOSTED_BUNDLE}/summary.md", "# Field Report on Catalogs\n")
    _write_bytes(root, f"{SELFHOSTED_BUNDLE}/assets/report.pdf", _pdf_bytes("selfhosted"))
    _write(root, f"{SELFHOSTED_BUNDLE}/assets/notes.md", "# supporting notes\n")
    _run(root, "annex", "add", f"{SELFHOSTED_BUNDLE}/assets/report.pdf")
    _commit(
        root,
        f"{SELFHOSTED_BUNDLE}/metadata.json",
        f"{SELFHOSTED_BUNDLE}/summary.md",
        f"{SELFHOSTED_BUNDLE}/assets/notes.md",
    )

    manager = _manager(root, tmp_path, started=True)
    try:
        payload = annex_lib_search(manager, collection="SelfHosted")
        assert payload["total_works"] == 1
        work = payload["works"][0]
        assert work["matched_version"] == SELFHOSTED_ID

        version = work["versions"][0]
        assert version["entry_id"] == SELFHOSTED_ID
        assert version["kind"] == "document"
        assert version["record_path"] == f"{SELFHOSTED_BUNDLE}/summary.md"
        assert version["identifiers"]["id"] == SELFHOSTED_ID
        assert version["title"] == "Field Report on Catalogs"
        assert version["authors"] == ["Ada Lovelace"]

        roles = {a["path"]: a["role"] for a in version["attachments"]}
        assert roles == {
            f"{SELFHOSTED_BUNDLE}/assets/report.pdf": "document",
            f"{SELFHOSTED_BUNDLE}/assets/notes.md": "file",
        }
    finally:
        manager.stop()


def test_catalog_snapshot_discovers_untracked_metadata_and_summary_only(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    bundle = "SelfHosted/20270101T000000.000000Z"
    _write_bytes(root, f"{bundle}/report.pdf", _pdf_bytes("selfhosted-untracked"))
    _run(root, "annex", "add", f"{bundle}/report.pdf")
    _commit(root)

    manager = _manager(root, tmp_path, started=True)
    try:
        assert annex_lib_search(manager, collection="SelfHosted")["total_works"] == 0

        _write_json(
            root,
            f"{bundle}/metadata.json",
            {**SELFHOSTED_META, "id": "20270101T000000.000000Z"},
        )
        _write(root, f"{bundle}/summary.md", "")
        _write(root, f"{bundle}/random-notes.md", "# ignored\n")

        files, _ = catalog_snapshot(root)
        assert f"{bundle}/metadata.json" in files
        assert f"{bundle}/summary.md" in files
        assert f"{bundle}/random-notes.md" not in files

        assert manager.refresh_now()
        payload = annex_lib_search(manager, collection="SelfHosted")
        assert payload["total_works"] == 1
        assert payload["works"][0]["matched_version"] == "20270101T000000.000000Z"
    finally:
        manager.stop()


def test_check_isbn_collision_and_checksum_errors(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    bad_bundle = "ISBN/ISBN-978-0-306-40615-8"
    isbn_meta = json.loads((root / f"{ISBN_BUNDLE}/metadata.json").read_text(encoding="utf-8"))
    _write_json(root, f"{bad_bundle}/metadata.json", {**isbn_meta, "isbn": "978-0-306-40615-8"})
    _write(root, f"{bad_bundle}/summary.md", "")
    _commit(root, f"{bad_bundle}/metadata.json", f"{bad_bundle}/summary.md")

    result = annex_lib_check(_manager(root, tmp_path), path=bad_bundle)
    assert result["ok"] is False
    assert {p["rule"] for p in result["diagnostics"]} == {"isbn.checksum"}
    assert {p["severity"] for p in result["diagnostics"]} == {"error"}

    # Same digits, different hyphenation: collision error.
    second = "ISBN/ISBN-9780306406157"
    _write_json(root, f"{second}/metadata.json", {**isbn_meta, "isbn": "9780306406157"})
    _write(root, f"{second}/summary.md", "")
    _commit(root, f"{second}/metadata.json", f"{second}/summary.md")

    problems = check_catalog(root)[1]
    collisions = [p for p in problems if p["rule"] == "isbn.collision"]
    assert {p["path"] for p in collisions} == {ISBN_BUNDLE, second}
    assert {p["severity"] for p in collisions} == {"error"}


def test_identifier_collision_reports_shared_doi_across_bundles(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    second_bundle = "DOI/DOI-10.1002_other.202400001"
    second_meta = f"{second_bundle}/metadata.json"
    _write_json(
        root,
        second_meta,
        {
            "doi": "10.1002/smll.202311661",
            "title": "Second paper reusing Wiley DOI",
            "authors": ["Ada Lovelace"],
            "source": "Crossref",
            "url": "https://doi.org/10.1002/smll.202311661",
            "published": "2024-01-01",
            "captured": "2026-11-25",
            "stage": "library",
            "tags": ["fixture"],
            "version_type": "journal-article",
        },
    )
    _write(root, f"{second_bundle}/summary.md", "")
    _commit(root, second_meta, f"{second_bundle}/summary.md")

    problems = check_catalog(root)[1]
    hits = [
        p
        for p in problems
        if p["rule"] == "identifier.collision" and "DOI-10.1002_smll.202311661" in p["message"]
    ]
    assert {p["path"] for p in hits} == {
        "DOI/DOI-10.1002_smll.202311661/metadata.json",
        second_meta,
    }
    assert {p["severity"] for p in hits} == {"error"}


def test_missing_summary_or_missing_metadata_is_an_error(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")

    # metadata.json without summary.md
    no_sum = "DOI/DOI-10.1016_j.test.2026.0001"
    _write_json(
        root,
        f"{no_sum}/metadata.json",
        {
            "doi": "10.1016/j.test.2026.0001",
            "title": "No Summary",
            "authors": ["Ada Lovelace"],
            "source": "Crossref",
            "url": "https://doi.org/10.1016/j.test.2026.0001",
            "published": "2026-01-01",
            "captured": "2026-12-01",
            "stage": "library",
            "tags": [],
            "version_type": "journal-article",
        },
    )
    _commit(root, f"{no_sum}/metadata.json")

    # summary.md without metadata.json
    no_meta = "DOI/DOI-10.1016_j.test.2026.0002"
    _write(root, f"{no_meta}/summary.md", "# Orphan summary\n")
    _commit(root, f"{no_meta}/summary.md")

    res1 = annex_lib_check(_manager(root, tmp_path), path=no_sum)
    assert res1["ok"] is False
    assert any("missing summary.md" in d["message"] for d in res1["diagnostics"])

    res2 = annex_lib_check(_manager(root, tmp_path), path=no_meta)
    assert res2["ok"] is False
    assert any("without metadata.json" in d["message"] for d in res2["diagnostics"])
