"""Config-driven catalog checks (ticket annex-library-8cs.2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.spec import SpecError
from annex_library.tools import ToolError, annex_lib_check
from annex_library.validation import check_catalog

from tests.fixtures import _run, _write, build_fixture

WILEY_GLANCE = (
    "DOI/DOI-10.1002_smll.202311661/"
    "SMALL-Travaglini-2024-04-10-Conductive-Protein-Heme-Nanowires/wiley-glance.md"
)

BOOK_GLANCE = """\
---
title: Configurable Catalogs
source: publisher
doi: {doi}
journal: Journal of Configuration
published: 2026-01-01
captured: 2026-12-01
stage: library
tags: [config]
authors: [Ada Lovelace]
version_type: published
---

# Configurable Catalogs

A record used to exercise config.toml rules.
"""

DOI_ONLY = """\
schema = 1

[collections.DOI]
required = ["title", "source", "published", "captured", "stage", "tags", "journal"]

[[collections.DOI.bundles]]
pattern = '^DOI-(?P<identifier>10\\.\\d{4,}_.+)$'
format = "doi"
decode = { "_" = "/" }
field = "doi"
required = ["doi"]
label = "DOI-<DOI with / encoded as _>"
"""

DOI_NARROWED = """\
schema = 1

[collections.DOI]
required = []

[[collections.DOI.bundles]]
pattern = '^DOI-(?P<identifier>10\\.1017_.+)$'
format = "doi"
decode = { "_" = "/" }
field = "doi"
required = ["doi"]
label = "DOI-<10.1017/... with / encoded as _>"
"""


def _manager(root: Path, tmp_path: Path) -> IndexManager:
    return IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)


def _commit(root: Path, *paths: str) -> None:
    _run(root, "add", *paths)
    _run(root, "commit", "-qm", "fixture: " + ", ".join(paths))


def _add_book(root: Path, bundle: str, *, doi: str, journal: str | None = "Journal of Configuration") -> str:
    glance = f"DOI/{bundle}/book/book-glance.md"
    text = BOOK_GLANCE.format(doi=doi)
    if journal is None:
        text = text.replace("journal: Journal of Configuration\n", "")
    _write(root, glance, text)
    _commit(root, glance)
    return glance


def test_default_spec_rejects_a_bundle_with_an_extra_suffix(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    bad = _add_book(
        root,
        "DOI-10.1017_",
        doi="10.1017/CBO9780511811166",
    )
    problems = check_catalog(root)[1]

    assert {p["rule"] for p in problems if p["path"] == bad and p["rule"].startswith("doi.")} == {"doi.name"}
    assert not [p for p in problems if p["path"] == WILEY_GLANCE and p["rule"].startswith("doi.")]


def test_config_narrows_the_accepted_doi_bundles(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    _write(root, "config.toml", DOI_NARROWED)
    accepted = _add_book(root, "DOI-10.1017_CBO9780511811166", doi="10.1017/CBO9780511811166")

    problems = check_catalog(root)[1]
    wiley = [p for p in problems if p["path"] == WILEY_GLANCE and p["rule"] == "doi.name"]
    assert wiley
    assert not [p for p in problems if p["path"] == accepted and p["rule"].startswith("doi.")]


def test_required_fields_come_from_config(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    _write(root, "config.toml", DOI_ONLY)
    with_journal = _add_book(root, "DOI-10.1017_CBO9780511811166", doi="10.1017/CBO9780511811166")
    without_journal = _add_book(
        root,
        "DOI-10.1017_CBO9780511811999",
        doi="10.1017/CBO9780511811999",
        journal=None,
    )

    problems = check_catalog(root)[1]
    first = {p["rule"] for p in problems if p["path"] == with_journal}
    second = {p["rule"] for p in problems if p["path"] == without_journal}
    assert "frontmatter.required.url" not in first
    assert "frontmatter.required.journal" not in first
    assert "frontmatter.required.url" not in second
    assert "frontmatter.required.journal" in second


def test_frontmatter_doi_must_agree_with_the_bundle(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    glance = _add_book(root, "DOI-10.1017_CBO9780511811166", doi="10.1017/DIFFERENT")

    problems = check_catalog(root)[1]
    hits = [p for p in problems if p["path"] == glance and p["rule"] == "doi.bundle"]
    assert len(hits) == 1
    assert hits[0]["severity"] == "warning"


def test_disabled_collections_only_warn_and_are_not_validated(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    _write(root, "config.toml", DOI_ONLY)

    result = annex_lib_check(_manager(root, tmp_path), path="Misc")
    assert result["ok"] is True
    assert result["diagnostics"]
    assert {p["rule"] for p in result["diagnostics"]} == {"collection.disabled"}
    assert {p["severity"] for p in result["diagnostics"]} == {"warning"}
    # One warning per bundle, not one per record.
    paths = [p["path"] for p in result["diagnostics"]]
    assert len(paths) == len(set(paths))


def test_disabled_record_backed_bundle_warns_once(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    _write(root, "config.toml", DOI_ONLY)
    isbn = "978-0-12-457551-X"
    for name in ("one-glance.md", "two-glance.md"):
        path = f"ISBN/ISBN-{isbn}/{name}"
        _write(
            root,
            path,
            "---\ntitle: Book\nsource: publisher\nisbn: "
            + isbn
            + "\npublished: 2010\ncaptured: 2026-01-01\nstage: library\ntags: [book]\n---\n\n# Book\n",
        )
        _commit(root, path)

    result = annex_lib_check(_manager(root, tmp_path), path=f"ISBN/ISBN-{isbn}")
    assert result["ok"] is True
    assert {p["rule"] for p in result["diagnostics"]} == {"collection.disabled"}
    assert len(result["diagnostics"]) == 1


def test_invalid_config_is_an_explicit_error(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    _write(root, "config.toml", "[collections.DOI\n")

    with pytest.raises(SpecError):
        check_catalog(root)
    with pytest.raises(ToolError) as caught:
        annex_lib_check(_manager(root, tmp_path))
    assert caught.value.code == "invalid_config"
    assert "config.toml" in str(caught.value)


def test_check_reports_the_effective_config(tmp_path: Path) -> None:
    root = build_fixture(tmp_path / "Library")
    default = annex_lib_check(_manager(root, tmp_path))
    assert default["config"]["source"] == "default"
    assert default["config"]["path"] is None

    _write(root, "config.toml", DOI_ONLY)
    configured = annex_lib_check(_manager(root, tmp_path))
    assert configured["config"]["source"] == "file"
    assert configured["config"]["path"].endswith("config.toml")
    assert list(configured["config"]["collections"]) == ["DOI"]
