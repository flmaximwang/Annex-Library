"""Acceptance tests for catalog discovery and ``annex-lib-search``."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from annex_library.catalog import Scanner, annex_state, probe_local_present
from annex_library.index import Index, lookup_by_path
from annex_library.normalize import normalize_doi, parse_iso_date
from annex_library.refresh import IndexManager
from annex_library.tools import ToolError, annex_lib_search

from tests.fixtures import build_fixture, drop_annex_content

WILEY_DOI = "10.1002/smll.202311661"
ARXIV_DOI = "10.48550/arXiv.2310.10042"
WORK_ID = "travaglini-conductive-heme-nanowires"
WILEY_ENTRY_ID = "DOI-10.1002_smll.202311661"
ARXIV_ENTRY_ID = "DOI-10.48550_arXiv.2310.10042"
WILEY_BUNDLE = f"DOI/{WILEY_ENTRY_ID}"
WILEY_GLANCE = f"{WILEY_BUNDLE}/summary.md"
ARXIV_GLANCE = f"DOI/{ARXIV_ENTRY_ID}/summary.md"
WILEY_PDF = (
    f"{WILEY_BUNDLE}/Small - 2024 - Travaglini - Fabrication of "
    "Electronically Conductive Protein%E2%80%90Heme Nanowires.pdf"
)


def test_metadata_json_bundle_selection_and_notes_exclusion(fixture_library: Path) -> None:
    scan = Scanner(fixture_library).scan()
    by_id = {entry.entry_id: entry for entry in scan.entries}

    assert WILEY_ENTRY_ID in by_id
    assert ARXIV_ENTRY_ID in by_id
    assert by_id[WILEY_ENTRY_ID].record_path == WILEY_GLANCE
    assert by_id[ARXIV_ENTRY_ID].record_path == ARXIV_GLANCE
    assert not any(path.endswith("-notes.md") for path in (e.record_path or "" for e in scan.entries))


def test_scanner_reads_title_and_authors_from_metadata_json(fixture_library: Path) -> None:
    entry = {e.entry_id: e for e in Scanner(fixture_library).scan().entries}[WILEY_ENTRY_ID]
    assert entry.title_source == "metadata"
    assert entry.title.startswith("Fabrication of Electronically Conductive")
    assert "Lorenzo Travaglini" in entry.authors
    assert "Artur Sawicki" in entry.authors


def test_search_by_doi_and_coauthor(manager: IndexManager) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)
    assert payload["total_works"] == 1
    work = payload["works"][0]
    assert work["work_id"] == WORK_ID
    assert work["matched_version"] == WILEY_ENTRY_ID
    assert {v["entry_id"] for v in work["versions"]} == {WILEY_ENTRY_ID, ARXIV_ENTRY_ID}
    assert payload["works"][0]["versions"][0]["revision"]

    by_author = annex_lib_search(manager, author="Sawicki")
    assert [w["work_id"] for w in by_author["works"]] == [WORK_ID]


def test_search_title_keywords(manager: IndexManager) -> None:
    payload = annex_lib_search(manager, title="conductive nanowires")
    assert payload["total_works"] == 1
    assert payload["works"][0]["work_id"] == WORK_ID


def test_search_captured_range_is_inclusive(manager: IndexManager) -> None:
    payload = annex_lib_search(
        manager,
        captured_from="2026-11-11",
        captured_to="2026-11-14",
        collection="Misc",
        include_local_status=False,
    )
    captured = sorted(
        version["captured"] for work in payload["works"] for version in work["versions"]
    )
    assert captured == ["2026-11-11", "2026-11-14"]

    payload = annex_lib_search(
        manager, captured_from="2026-11-11", captured_to="2026-11-13", collection="Misc"
    )
    assert payload["total_works"] == 1
    assert payload["works"][0]["versions"][0]["captured"] == "2026-11-11"


def test_search_exact_tags_combine_with_and(manager: IndexManager) -> None:
    both = annex_lib_search(manager, tags=["gamma-prefoldin", "nanowire"])
    assert both["total_works"] == 1

    single = annex_lib_search(manager, tags=["gamma-prefoldin"])
    assert single["total_works"] == 1

    author_and_tags = annex_lib_search(
        manager, author="Sawicki", tags=["preprint", "gamma-prefoldin"]
    )
    assert author_and_tags["total_works"] == 1
    assert author_and_tags["works"][0]["matched_version"] == ARXIV_ENTRY_ID

    impossible = annex_lib_search(manager, tags=["gamma-prefoldin", "pricing"])
    assert impossible["total_works"] == 0


def test_search_excludes_notes_from_index(manager: IndexManager) -> None:
    scan = Scanner(manager.index.library_root).scan()
    assert all(not (entry.record_path or "").endswith("-notes.md") for entry in scan.entries)
    payload = annex_lib_search(manager, text="malformed")
    assert payload["total_works"] == 0


def test_scanner_reads_summary_body(fixture_library: Path) -> None:
    entries = {entry.entry_id: entry for entry in Scanner(fixture_library).scan().entries}
    wiley = entries[WILEY_ENTRY_ID]
    assert "harvests power from humidity" in wiley.body
    assert "humidity" in wiley.body_norm


def test_text_search_matches_summary_md_body(manager: IndexManager) -> None:
    payload = annex_lib_search(manager, text="distillation")
    assert payload["total_works"] == 1
    assert payload["works"][0]["versions"][0]["title"] == "Quantum Chemistry"

    payload = annex_lib_search(manager, text="humidity")
    assert payload["total_works"] == 1
    assert payload["works"][0]["work_id"] == WORK_ID


def test_text_search_matches_chinese_summary_md_body(
    fixture_library: Path, tmp_path: Path
) -> None:
    library = tmp_path / "ChineseSummary"
    shutil.copytree(fixture_library, library, symlinks=True)
    summary = library / "Misc/20261121T125651.861611Z/summary.md"
    summary.write_text(
        summary.read_text(encoding="utf-8") + "\n\n独特的中文摘要词汇\n",
        encoding="utf-8",
    )

    manager = IndexManager(
        index=Index(tmp_path / "chinese-summary.sqlite3", library), watch=False
    )
    manager.start()
    try:
        payload = annex_lib_search(manager, text="独特的中文摘要词汇")
        assert payload["total_works"] == 1
        assert payload["works"][0]["work_id"] == "20261121T125651.861611Z"
    finally:
        manager.stop()


def test_wiley_pdf_placeholder_reports_local_state(manager: IndexManager) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI, include_local_status=True)
    version = payload["works"][0]["versions"][0]
    pdf = [a for a in version["attachments"] if a["path"] == WILEY_PDF][0]
    assert pdf["annex_tracked"] is True
    assert pdf["local_content"] == "present"
    assert json.loads(json.dumps(payload))["index"]["local_status"] == "requested"


def test_placeholder_reports_missing_after_drop(fixture_library: Path, tmp_path: Path) -> None:
    library = tmp_path / "Dropped"
    shutil.copytree(fixture_library, library, symlinks=True)
    drop_annex_content(library, WILEY_PDF)

    index = Index(tmp_path / "dropped.sqlite3", library)
    index.build()
    payload = annex_lib_search(
        IndexManager(index=index, watch=False), doi=WILEY_DOI, include_local_status=True
    )
    version = payload["works"][0]["versions"][0]
    pdf = [a for a in version["attachments"] if a["path"] == WILEY_PDF][0]
    assert pdf["local_content"] == "missing"
    assert pdf["annex_tracked"] is True


def test_filesystem_probe_matches_git_annex(tmp_path: Path) -> None:
    library = build_fixture(tmp_path / "Probe")
    present, absent = annex_state(library)
    for rel_path in list(present) + list(absent):
        assert probe_local_present(library / rel_path) is (rel_path in present)


def test_lookup_by_path_supports_short_id_bundle_and_summary(manager: IndexManager) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI, include_local_status=False)
    assert "local_content" not in payload["works"][0]["versions"][0]["attachments"][0]
    for ref in (WILEY_ENTRY_ID, WILEY_BUNDLE, WILEY_GLANCE, f"{WILEY_BUNDLE}/metadata.json"):
        record = lookup_by_path(manager.index, ref)
        assert record is not None, ref
        assert record["entry_id"] == WILEY_ENTRY_ID


def _snapshot(payload: dict) -> dict:
    return {
        "total_works": payload["total_works"],
        "works": [
            {
                "work_id": work["work_id"],
                "matched_version": work["matched_version"],
                "versions": [
                    {
                        "entry_id": version["entry_id"],
                        "revision": version["revision"],
                        "title": version["title"],
                        "attachments": [a["path"] for a in version["attachments"]],
                    }
                    for version in work["versions"]
                ],
            }
            for work in payload["works"]
        ],
    }


def test_delete_and_rebuild_is_equivalent(fixture_library: Path, tmp_path: Path) -> None:
    index_path = tmp_path / "rebuild.sqlite3"
    queries = [
        dict(doi=WILEY_DOI),
        dict(doi=WILEY_DOI, include_local_status=True),
        dict(author="Sawicki"),
        dict(title="conductive nanowires"),
        dict(captured_from="2026-11-11", captured_to="2026-11-14", collection="Misc"),
        dict(tags=["gamma-prefoldin", "nanowire"]),
        dict(text="模型选型"),
    ]
    first: list[dict] = []
    manager = IndexManager(index=Index(index_path, fixture_library), watch=False)
    manager.start()
    for kwargs in queries:
        first.append(_snapshot(annex_lib_search(manager, **kwargs)))
    manager.stop()

    index_path.unlink()
    for suffix in ("-wal", "-shm"):
        candidate = Path(str(index_path) + suffix)
        if candidate.exists():
            candidate.unlink()

    manager = IndexManager(index=Index(index_path, fixture_library), watch=False)
    manager.start()
    second = [_snapshot(annex_lib_search(manager, **kwargs)) for kwargs in queries]
    manager.stop()
    assert first == second


def test_rebuild_keeps_committed_revision(fixture_library: Path, tmp_path: Path) -> None:
    index = Index(tmp_path / "rev.sqlite3", fixture_library)
    index.build()
    revision = index.meta("library_revision")
    assert revision and len(revision) == 40


def test_external_edit_to_metadata_json_is_reflected_after_refresh(
    fixture_library: Path, tmp_path: Path
) -> None:
    library = tmp_path / "Fresh"
    shutil.copytree(fixture_library, library, symlinks=True)
    manager = IndexManager(index=Index(tmp_path / "fresh.sqlite3", library), watch=False)
    manager.start()
    assert annex_lib_search(manager, title="conductive nanowires")["total_works"] == 1

    meta_file = library / WILEY_BUNDLE / "metadata.json"
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    meta["title"] = "Unrelated retitled paper"
    meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    manager.refresh_now()
    payload = annex_lib_search(manager, title="unrelated retitled")
    assert payload["total_works"] == 1
    manager.stop()


def test_search_requires_a_criterion(manager: IndexManager) -> None:
    with pytest.raises(ToolError) as error:
        annex_lib_search(manager)
    assert error.value.code == "invalid_argument"


def test_search_rejects_invalid_dates(manager: IndexManager) -> None:
    with pytest.raises(ToolError):
        annex_lib_search(manager, captured_from="not-a-date")
    with pytest.raises(ToolError):
        annex_lib_search(manager, captured_from="2026-11-20", captured_to="2026-11-01")


def test_search_limit_is_capped(manager: IndexManager) -> None:
    with pytest.raises(ToolError):
        annex_lib_search(manager, text="library", limit=1000)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://doi.org/10.1002/SMLL.202311661", "10.1002/smll.202311661"),
        ("doi:10.1002/smll.202311661", "10.1002/smll.202311661"),
        ("10.1002/smll.202311661", "10.1002/smll.202311661"),
    ],
)
def test_normalize_doi(raw: str, expected: str) -> None:
    assert normalize_doi(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2024-04-10", "2024-04-10"),
        ("2024-04-10T00:00:00+08:00", "2024-04-10"),
        ("2026-11-07 1", "2026-11-07"),
        ("unknown", None),
        (None, None),
        ("2026-11", None),
    ],
)
def test_parse_iso_date(raw, expected) -> None:
    parsed = parse_iso_date(raw)
    assert (parsed.isoformat() if parsed else None) == expected
