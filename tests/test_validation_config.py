"""Config-driven catalog checks against ``config.json``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.spec import SpecError
from annex_library.tools import ToolError, annex_lib_check
from annex_library.validation import check_catalog

from tests.fixtures import _run, _write, _write_json, build_fixture

WILEY_BUNDLE = "DOI/DOI-10.1002_smll.202311661"
WILEY_META_PATH = f"{WILEY_BUNDLE}/metadata.json"

DOI_ONLY = {
    "schema": 2,
    "format": {
        "doi": r"^10\.\d{4,}/[^\s/]+(?:/[^\s/]+)*$",
        "stage": r"^library$",
        "published": "YYYY-MM-dd",
        "captured": "YYYY-MM-dd",
    },
    "collections": {
        "DOI": {
            "bundle": "DOI-{doi}",
            "entry_id": "DOI-{doi}",
            "classification": "doi",
            "kind": "paper",
            "case_insensitive": True,
            "encode": {"doi": ["/", "_"]},
            "required": ["doi", "title", "source", "published", "captured", "stage", "tags", "journal"],
        }
    },
}

DOI_NARROWED = {
    "schema": 2,
    "format": {
        "doi": r"^10\.1017/[^\s/]+$",
        "stage": r"^library$",
        "published": "YYYY-MM-dd",
        "captured": "YYYY-MM-dd",
    },
    "collections": {
        "DOI": {
            "bundle": "DOI-{doi}",
            "entry_id": "DOI-{doi}",
            "classification": "doi",
            "kind": "paper",
            "case_insensitive": True,
            "encode": {"doi": ["/", "_"]},
            "required": ["doi"],
        }
    },
}


def _manager(root: Path, tmp_path: Path) -> IndexManager:
    return IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)


def _commit(root: Path, *paths: str) -> None:
    _run(root, "add", *paths)
    _run(root, "commit", "-qm", "fixture: " + ", ".join(paths))


def _add_doi(root: Path, bundle_name: str, *, doi: str, journal: str | None = "Journal of Configuration") -> str:
    bundle = f"DOI/{bundle_name}"
    meta = {
        "doi": doi,
        "title": "Configurable Catalogs",
        "authors": ["Ada Lovelace"],
        "source": "publisher",
        "url": f"https://doi.org/{doi}",
        "published": "2026-01-01",
        "captured": "2026-12-01",
        "stage": "library",
        "tags": ["config"],
        "version_type": "journal-article",
    }
    if journal is not None:
        meta["journal"] = journal
    _write_json(root, f"{bundle}/metadata.json", meta)
    _write(root, f"{bundle}/summary.md", "# Configurable Catalogs\n")
    _commit(root, f"{bundle}/metadata.json", f"{bundle}/summary.md")
    return f"{bundle}/metadata.json"


def test_default_spec_rejects_mismatched_bundle_template(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    bad = _add_doi(root, "DOI-10.1017_", doi="10.1017/CBO9780511811166")
    problems = check_catalog(root)[1]

    assert {p["rule"] for p in problems if p["path"] == bad} == {"bundle.name"}
    assert not [p for p in problems if p["path"] == WILEY_META_PATH]


def test_config_narrows_the_accepted_doi_format(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    _write_json(root, "config.json", DOI_NARROWED)
    accepted = _add_doi(root, "DOI-10.1017_CBO9780511811166", doi="10.1017/CBO9780511811166")

    problems = check_catalog(root)[1]
    assert [p for p in problems if p["path"] == WILEY_META_PATH and p["rule"] == "metadata.format.doi"]
    assert not [p for p in problems if p["path"] == accepted]


def test_required_fields_come_from_config(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    _write_json(root, "config.json", DOI_ONLY)
    with_journal = _add_doi(root, "DOI-10.1017_CBO9780511811166", doi="10.1017/CBO9780511811166")
    without_journal = _add_doi(
        root,
        "DOI-10.1017_CBO9780511811999",
        doi="10.1017/CBO9780511811999",
        journal=None,
    )

    problems = check_catalog(root)[1]
    first = {p["rule"] for p in problems if p["path"] == with_journal}
    second = {p["rule"] for p in problems if p["path"] == without_journal}
    assert "metadata.required.url" not in first
    assert "metadata.required.journal" not in first
    assert "metadata.required.journal" in second


def test_metadata_doi_must_agree_with_the_bundle_as_error(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    meta_path = _add_doi(root, "DOI-10.1017_CBO9780511811166", doi="10.1017/DIFFERENT")

    problems = check_catalog(root)[1]
    hits = [p for p in problems if p["path"] == meta_path and p["rule"] == "bundle.name"]
    assert len(hits) == 1
    assert hits[0]["severity"] == "error"


def test_disabled_collections_only_warn_and_are_not_validated(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    _write_json(root, "config.json", DOI_ONLY)

    result = annex_lib_check(_manager(root, tmp_path), path="Misc")
    assert result["ok"] is True
    assert result["diagnostics"] == []


def test_invalid_config_is_an_explicit_error(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    _write(root, "config.json", "{not valid json\n")

    with pytest.raises(SpecError):
        check_catalog(root)
    with pytest.raises(ToolError) as caught:
        annex_lib_check(_manager(root, tmp_path))
    assert caught.value.code == "invalid_config"
    assert "config.json" in str(caught.value)


def test_check_reports_the_effective_config(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    config_path = root / "config.json"
    config_path.unlink()
    with pytest.raises(SpecError):
        check_catalog(root)
    with pytest.raises(ToolError) as missing:
        annex_lib_check(_manager(root, tmp_path))
    assert missing.value.code == "invalid_config"
    assert "config.json" in str(missing.value)

    _write_json(root, "config.json", DOI_ONLY)
    configured = annex_lib_check(_manager(root, tmp_path))
    assert configured["config"]["source"] == "file"
    assert configured["config"]["path"].endswith("config.json")
    assert list(configured["config"]["collections"]) == ["DOI"]


def test_video_bundle_template_checks_author_and_published_strictly(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    bad_video = "Bilibili/BV1bad123/WrongAuthor_2026-11-05_Title"
    _write_json(
        root,
        f"{bad_video}/metadata.json",
        {
            "video_id": "BV1bad123",
            "title": "Title",
            "authors": ["ExpectedAuthor"],
            "source": "Bilibili",
            "url": "https://www.bilibili.com/video/BV1bad123",
            "published": "2026-11-05T10:00:00+08:00",
            "captured": "2026-11-06",
            "stage": "library",
            "tags": [],
        },
    )
    _write(root, f"{bad_video}/summary.md", "")
    _commit(root, f"{bad_video}/metadata.json", f"{bad_video}/summary.md")

    result = annex_lib_check(_manager(root, tmp_path), path="Bilibili/BV1bad123")
    assert result["ok"] is False
    assert {d["rule"] for d in result["diagnostics"]} == {"bundle.name"}
