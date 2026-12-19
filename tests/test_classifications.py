"""Unit tests for pluggable classification handlers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

import annex_library.metadata_extract as metadata_extract
from annex_library.classifications import (
    BASE_CLASSIFICATION,
    CLASSIFICATIONS,
    KNOWN_CLASSIFICATIONS,
    ClassificationHandler,
    DoiClassification,
    IsbnClassification,
    get_classification,
)
from annex_library.classifications.doi import (
    DOI_RE,
    NOTE_SUFFIX,
    doi_from_bundle,
)
from annex_library.classifications.isbn import (
    isbn_checksum_valid,
    isbn_digits,
    isbn_from_bundle,
    canonical_isbn,
)
from annex_library.spec import parse_spec

_CONFIG_EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.json"
_DEFAULT_SPEC = parse_spec(
    _CONFIG_EXAMPLE.read_text(encoding="utf-8"),
    source="file",
    path=_CONFIG_EXAMPLE,
)


class ConflictError(Exception):
    def __init__(self, message: str, *, bundle: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.bundle = bundle


class _FakeEntry:
    def __init__(self, name: str) -> None:
        self.name = name

    def is_dir(self) -> bool:
        return True


def _conflict_error(message: str, **kwargs: Any) -> ConflictError:
    return ConflictError(message, **kwargs)


def _ensure_recorder() -> tuple[list[tuple[Path, str]], Callable[[Path, str], Path]]:
    calls: list[tuple[Path, str]] = []

    def ensure_safe(root: Path, rel_path: str) -> Path:
        calls.append((root, rel_path))
        return root / rel_path

    return calls, ensure_safe


def _col_spec(
    collection: str,
    *,
    case_insensitive: bool = False,
    required: tuple[str, ...] | None = None,
) -> SimpleNamespace:
    real = _DEFAULT_SPEC.collections[collection]
    return SimpleNamespace(
        name=collection,
        bundle=real.bundle,
        bundle_depth=real.bundle_depth,
        case_insensitive=case_insensitive,
        render_bundle=real.render_bundle,
        template_values=real.template_values,
        required=real.required if required is None else required,
    )


def _custom_spec(
    name: str,
    render: Callable[..., str],
    *,
    bundle_depth: int,
    case_insensitive: bool = False,
    has_wildcard: bool = False,
    required: tuple[str, ...] = (),
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        bundle=SimpleNamespace(has_wildcard=has_wildcard),
        bundle_depth=bundle_depth,
        case_insensitive=case_insensitive,
        render_bundle=render,
        template_values=lambda fields: None,
        required=required,
    )


def _resolve(
    handler: ClassificationHandler,
    root: Path,
    spec: SimpleNamespace,
    fields: dict[str, Any],
    *,
    title_slug: str = "Untitled",
) -> tuple[str, list[tuple[Path, str]]]:
    calls, ensure_safe = _ensure_recorder()
    result = handler.resolve_bundle(
        root,
        spec,
        fields,
        title_slug=title_slug,
        ensure_safe=ensure_safe,
        conflict_error=_conflict_error,
    )
    return result, calls


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #


def test_get_classification_none_returns_base_handler() -> None:
    assert get_classification(None) is BASE_CLASSIFICATION
    assert isinstance(BASE_CLASSIFICATION, ClassificationHandler)
    assert BASE_CLASSIFICATION.name == "base"


def test_get_classification_named_handlers() -> None:
    assert get_classification("doi") is CLASSIFICATIONS["doi"]
    assert isinstance(get_classification("doi"), DoiClassification)
    assert get_classification("isbn") is CLASSIFICATIONS["isbn"]
    assert isinstance(get_classification("isbn"), IsbnClassification)
    assert KNOWN_CLASSIFICATIONS == frozenset({"doi", "isbn"})
    assert set(CLASSIFICATIONS) == {"doi", "isbn"}


def test_get_classification_unknown_name_raises_with_choices() -> None:
    with pytest.raises(ValueError) as caught:
        get_classification("bogus")
    assert str(caught.value) == "Unknown classification 'bogus'; expected one of doi, isbn"


# --------------------------------------------------------------------------- #
# Base handler
# --------------------------------------------------------------------------- #


def test_base_handler_defaults_are_noops(tmp_path: Path) -> None:
    handler = ClassificationHandler()
    spec = _col_spec("Misc")
    assert handler.skip_path("Misc/entry/-notes.md", spec) is False

    fields: dict[str, Any] = {"id": "20260101T000000.000000Z"}
    handler.extract_bundle_hints("Misc-whatever", fields)
    handler.normalize_save_fields(fields, spec)
    sources: dict[str, Any] = {}
    warnings: list[str] = []
    handler.enrich_metadata(
        fields,
        sources,
        warnings,
        required=("title",),
        local_only=False,
    )
    assert fields == {"id": "20260101T000000.000000Z"}
    assert sources == {}
    assert warnings == []
    assert handler.validate_entry(
        "Misc/entry",
        fields,
        spec,
        metadata_path="Misc/entry/metadata.json",
    ) == []
    assert handler.check_collection(tmp_path, {"Misc/entry/metadata.json": "x"}, spec) == []


def test_base_resolve_bundle_renders_and_checks_final_path(tmp_path: Path) -> None:
    handler = ClassificationHandler()
    spec = _custom_spec(
        "Misc",
        lambda fields, *, wildcard=None: str(fields["id"]),
        bundle_depth=1,
    )
    result, calls = _resolve(handler, tmp_path, spec, {"id": "abc"})
    assert result == "Misc/abc"
    assert calls == [(tmp_path, "Misc/abc")]


def test_base_resolve_bundle_case_insensitive_reuses_existing_dir(tmp_path: Path) -> None:
    handler = ClassificationHandler()
    spec = _custom_spec(
        "Books",
        lambda fields, *, wildcard=None: "Book-ABC",
        bundle_depth=1,
        case_insensitive=True,
    )
    (tmp_path / "Books" / "book-abc").mkdir(parents=True)
    result, calls = _resolve(handler, tmp_path, spec, {})
    assert result == "Books/book-abc"
    assert calls == [(tmp_path, "Books/placeholder")]


def test_base_resolve_bundle_case_insensitive_multiple_matches_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = ClassificationHandler()
    spec = _custom_spec(
        "Books",
        lambda fields, *, wildcard=None: "Book-ABC",
        bundle_depth=1,
        case_insensitive=True,
    )
    (tmp_path / "Books").mkdir(parents=True)
    entries = [_FakeEntry("book-abc"), _FakeEntry("BOOK-ABC")]
    monkeypatch.setattr(Path, "iterdir", lambda self: iter(entries))
    with pytest.raises(ConflictError) as caught:
        _resolve(handler, tmp_path, spec, {})
    assert str(caught.value) == "Multiple archive directories match Book-ABC"
    assert caught.value.bundle is None


def test_base_resolve_bundle_case_insensitive_no_match_uses_rendered(tmp_path: Path) -> None:
    handler = ClassificationHandler()
    spec = _custom_spec(
        "Books",
        lambda fields, *, wildcard=None: "Book-ABC",
        bundle_depth=1,
        case_insensitive=True,
    )
    (tmp_path / "Books" / "Book-OTHER").mkdir(parents=True)
    result, calls = _resolve(handler, tmp_path, spec, {})
    assert result == "Books/Book-ABC"
    assert calls == [(tmp_path, "Books/placeholder"), (tmp_path, "Books/Book-ABC")]


def _videos_render(fields: dict[str, Any], *, wildcard: str | None = None) -> str:
    return f"{fields['id']}/{fields['author']}_{fields['date']}_{wildcard or 'Untitled'}"


def test_base_resolve_bundle_two_level_wildcard_conflict(tmp_path: Path) -> None:
    handler = ClassificationHandler()
    spec = _custom_spec(
        "Videos",
        _videos_render,
        bundle_depth=2,
        has_wildcard=True,
    )
    (tmp_path / "Videos" / "BV1" / "Author_2026-01-01_Old Title").mkdir(parents=True)
    fields = {"id": "BV1", "author": "Author", "date": "2026-01-01"}
    calls, ensure_safe = _ensure_recorder()
    with pytest.raises(ConflictError) as caught:
        handler.resolve_bundle(
            tmp_path,
            spec,
            fields,
            title_slug="New Title",
            ensure_safe=ensure_safe,
            conflict_error=_conflict_error,
        )
    assert str(caught.value) == "Entry BV1 is already archived as Author_2026-01-01_Old Title"
    assert caught.value.bundle == "Videos/BV1/Author_2026-01-01_Old Title"
    assert calls == [(tmp_path, "Videos/BV1/placeholder")]


def test_base_resolve_bundle_two_level_wildcard_allows_same_folder(tmp_path: Path) -> None:
    handler = ClassificationHandler()
    spec = _custom_spec(
        "Videos",
        _videos_render,
        bundle_depth=2,
        has_wildcard=True,
    )
    (tmp_path / "Videos" / "BV1" / "Author_2026-01-01_New Title").mkdir(parents=True)
    fields = {"id": "BV1", "author": "Author", "date": "2026-01-01"}
    result, calls = _resolve(handler, tmp_path, spec, fields, title_slug="New Title")
    assert result == "Videos/BV1/Author_2026-01-01_New Title"
    assert calls == [
        (tmp_path, "Videos/BV1/placeholder"),
        (tmp_path, "Videos/BV1/Author_2026-01-01_New Title"),
    ]


def test_base_resolve_bundle_two_level_no_parent_returns_rendered(tmp_path: Path) -> None:
    handler = ClassificationHandler()
    spec = _custom_spec(
        "Videos",
        _videos_render,
        bundle_depth=2,
        has_wildcard=True,
    )
    fields = {"id": "BV1", "author": "Author", "date": "2026-01-01"}
    result, calls = _resolve(handler, tmp_path, spec, fields, title_slug="New Title")
    assert result == "Videos/BV1/Author_2026-01-01_New Title"
    assert calls == [
        (tmp_path, "Videos/BV1/placeholder"),
        (tmp_path, "Videos/BV1/Author_2026-01-01_New Title"),
    ]


# --------------------------------------------------------------------------- #
# DOI handler
# --------------------------------------------------------------------------- #


def test_doi_constants() -> None:
    assert NOTE_SUFFIX == "-notes.md"
    assert DOI_RE.fullmatch("10.1234/abc")
    assert not DOI_RE.fullmatch("10.12/abc")


def test_doi_skip_path_only_notes_suffix() -> None:
    handler = DoiClassification()
    spec = _col_spec("DOI")
    assert handler.skip_path("DOI/DOI-10.1017_CBO/arxiv-notes.md", spec) is True
    assert handler.skip_path("DOI/DOI-10.1017_CBO/-notes.md", spec) is True
    assert handler.skip_path("DOI/DOI-10.1017_CBO/notes.md", spec) is False
    assert handler.skip_path("DOI/DOI-10.1017_CBO/metadata.json", spec) is False


@pytest.mark.parametrize(
    ("bundle_name", "expected"),
    [
        ("DOI-10.1017_CBO9780511811166", "10.1017/CBO9780511811166"),
        ("doi-10.1234_ABC", "10.1234/ABC"),
        ("DOI-10.1234/ABC", "10.1234/ABC"),
        ("  DOI-10.5555_acceptance  ", "10.5555/acceptance"),
        ("DOI-10.1234_foo_bar", "10.1234/foo_bar"),
        ("DOI-10.48550_arXiv.2301.00001", "10.48550/arXiv.2301.00001"),
        ("DOI-10.1234_abc.", "10.1234/abc"),
        ("DOI-10.12_abc", None),
        ("DOI-", None),
        ("DOI-not-a-doi", None),
        ("10.1234_abc", None),
    ],
)
def test_doi_from_bundle(bundle_name: str, expected: str | None) -> None:
    assert doi_from_bundle(bundle_name) == expected


def test_doi_extract_bundle_hints_only_when_missing() -> None:
    handler = DoiClassification()
    fields: dict[str, Any] = {}
    handler.extract_bundle_hints("DOI-10.1017_ABC", fields)
    assert fields == {"doi": "10.1017/ABC"}

    existing = {"doi": "10.9999/existing"}
    handler.extract_bundle_hints("DOI-10.1017_ABC", existing)
    assert existing == {"doi": "10.9999/existing"}

    untouched: dict[str, Any] = {}
    handler.extract_bundle_hints("not-a-doi-bundle", untouched)
    assert untouched == {}


def test_doi_normalize_save_fields_normalizes() -> None:
    handler = DoiClassification()
    spec = _col_spec("DOI")
    fields = {"doi": " https://doi.org/10.1017/CBO9780511811166 "}
    handler.normalize_save_fields(fields, spec)
    assert fields["doi"] == "10.1017/cbo9780511811166"

    fields = {"doi": "doi:10.1234/ABC."}
    handler.normalize_save_fields(fields, spec)
    assert fields["doi"] == "10.1234/abc"


@pytest.mark.parametrize(
    "doi",
    [
        None,
        "",
        "   ",
        "not-a-doi",
        "10.12/abc",
        "10.1234/foo\\bar",
        "10.1234/foo\x00bar",
        1234,
    ],
)
def test_doi_normalize_save_fields_rejects_invalid(doi: object) -> None:
    handler = DoiClassification()
    fields = {} if doi is None else {"doi": doi}
    with pytest.raises(ValueError) as caught:
        handler.normalize_save_fields(fields, _col_spec("DOI"))
    assert str(caught.value) == "metadata.doi must be a valid archive DOI"


def test_doi_resolve_bundle_reuses_case_insensitive_existing_dir(tmp_path: Path) -> None:
    handler = DoiClassification()
    spec = _col_spec("DOI", case_insensitive=True)
    (tmp_path / "DOI" / "DOI-10.1017_CBO9780511811166").mkdir(parents=True)
    fields = {"doi": "10.1017/cbo9780511811166"}
    result, calls = _resolve(handler, tmp_path, spec, fields, title_slug="Title")
    assert result == "DOI/DOI-10.1017_CBO9780511811166"
    assert calls == [(tmp_path, "DOI/placeholder")]


def test_doi_resolve_bundle_multiple_case_matches_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = DoiClassification()
    spec = _col_spec("DOI", case_insensitive=True)
    (tmp_path / "DOI").mkdir(parents=True)
    entries = [
        _FakeEntry("DOI-10.1017_cbo9780511811166"),
        _FakeEntry("doi-10.1017_CBO9780511811166"),
    ]
    monkeypatch.setattr(Path, "iterdir", lambda self: iter(entries))
    fields = {"doi": "10.1017/cbo9780511811166"}
    with pytest.raises(ConflictError) as caught:
        _resolve(handler, tmp_path, spec, fields, title_slug="Title")
    assert str(caught.value) == "Multiple archive directories have this DOI"
    assert caught.value.bundle is None


def test_doi_resolve_bundle_preserves_canonical_arxiv_casing(tmp_path: Path) -> None:
    handler = DoiClassification()
    spec = _col_spec("DOI")
    fields = {"doi": "10.48550/arxiv.2301.00001"}
    result, calls = _resolve(handler, tmp_path, spec, fields, title_slug="Title")
    assert result == "DOI/DOI-10.48550_arXiv.2301.00001"
    assert calls == [(tmp_path, "DOI/placeholder")]


def test_doi_resolve_bundle_returns_rendered_when_no_dir(tmp_path: Path) -> None:
    handler = DoiClassification()
    spec = _col_spec("DOI")
    fields = {"doi": "10.1234/abc"}
    result, calls = _resolve(handler, tmp_path, spec, fields, title_slug="Title")
    assert result == "DOI/DOI-10.1234_abc"
    assert calls == [(tmp_path, "DOI/placeholder")]


def test_doi_resolve_bundle_uses_custom_collection_name(tmp_path: Path) -> None:
    handler = DoiClassification()
    spec = _custom_spec(
        "Papers",
        lambda fields, *, wildcard=None: "Paper-" + str(fields["doi"]).replace("/", "_"),
        bundle_depth=1,
        case_insensitive=True,
        has_wildcard=False,
    )
    (tmp_path / "Papers" / "Paper-10.1234_ABC").mkdir(parents=True)
    fields = {"doi": "10.1234/abc"}
    result, calls = _resolve(handler, tmp_path, spec, fields, title_slug="Title")
    assert result == "Papers/Paper-10.1234_ABC"
    assert calls == [(tmp_path, "Papers/placeholder")]


_DOI_REQUIRED = (
    "doi",
    "title",
    "source",
    "url",
    "published",
    "captured",
    "stage",
    "tags",
    "authors",
    "version_type",
)


def test_doi_enrich_metadata_local_only_skips_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(doi: str) -> None:
        raise AssertionError(f"unexpected Crossref call for {doi}")

    monkeypatch.setattr(metadata_extract, "fetch_crossref", fail)
    fields: dict[str, Any] = {"doi": "10.1234/abc", "title": "Incomplete"}
    sources: dict[str, Any] = {}
    warnings: list[str] = []
    DoiClassification().enrich_metadata(
        fields,
        sources,
        warnings,
        required=_DOI_REQUIRED,
        local_only=True,
    )
    assert fields == {"doi": "10.1234/abc", "title": "Incomplete"}
    assert sources == {}
    assert warnings == []


def test_doi_enrich_metadata_ignores_non_bibliography_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(doi: str) -> None:
        raise AssertionError(f"unexpected Crossref call for {doi}")

    monkeypatch.setattr(metadata_extract, "fetch_crossref", fail)
    fields: dict[str, Any] = {
        "doi": "10.1234/abc",
        "title": "Complete bibliography",
        "source": "publisher",
        "url": "https://doi.org/10.1234/abc",
        "published": "2026-01-01",
        "authors": ["Ada Lovelace"],
        "version_type": "journal-article",
    }
    DoiClassification().enrich_metadata(
        fields,
        {},
        [],
        required=_DOI_REQUIRED,
        local_only=False,
    )


def test_doi_enrich_metadata_requires_doi(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(doi: str) -> None:
        raise AssertionError(f"unexpected Crossref call for {doi}")

    monkeypatch.setattr(metadata_extract, "fetch_crossref", fail)
    fields: dict[str, Any] = {"title": "No DOI yet"}
    DoiClassification().enrich_metadata(
        fields,
        {},
        [],
        required=_DOI_REQUIRED,
        local_only=False,
    )
    assert fields == {"title": "No DOI yet"}


def test_doi_enrich_metadata_warns_when_crossref_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake(doi: str) -> None:
        calls.append(doi)
        return None

    monkeypatch.setattr(metadata_extract, "fetch_crossref", fake)
    fields: dict[str, Any] = {"doi": "10.1234/abc", "title": "Incomplete"}
    warnings: list[str] = []
    DoiClassification().enrich_metadata(
        fields,
        {},
        warnings,
        required=("doi", "title", "source", "authors"),
        local_only=False,
    )
    assert calls == ["10.1234/abc"]
    assert warnings == ["Crossref lookup found no record for DOI 10.1234/abc"]
    assert fields == {"doi": "10.1234/abc", "title": "Incomplete"}


def test_doi_enrich_metadata_fills_absent_and_records_raw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = {"message": {"DOI": "10.1234/abc"}}
    seen: list[str] = []

    def fake(doi: str) -> dict[str, Any]:
        seen.append(doi)
        return {
            "title": "Crossref title",
            "authors": ["Grace Hopper"],
            "source": "Crossref",
            "url": "https://doi.org/10.1234/abc",
            "published": "2020-01-01",
            "version_type": "journal-article",
            "raw": raw,
        }

    monkeypatch.setattr(metadata_extract, "fetch_crossref", fake)
    fields: dict[str, Any] = {
        "doi": "10.1234/abc",
        "title": "Caller title",
        "authors": ["Caller Author"],
        "source": "",
        "published": None,
    }
    sources: dict[str, Any] = {}
    warnings: list[str] = []
    DoiClassification().enrich_metadata(
        fields,
        sources,
        warnings,
        required=("doi", "title", "source", "url", "published", "authors", "version_type"),
        local_only=False,
    )
    assert seen == ["10.1234/abc"]
    assert warnings == []
    assert fields["title"] == "Caller title"
    assert fields["authors"] == ["Caller Author"]
    assert fields["source"] == "Crossref"
    assert fields["url"] == "https://doi.org/10.1234/abc"
    assert fields["published"] == "2020-01-01"
    assert fields["version_type"] == "journal-article"
    assert "raw" not in fields
    assert sources["crossref"] == raw
    assert sources["crossref"] is not raw


def test_doi_enrich_metadata_fills_empty_authors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        metadata_extract,
        "fetch_crossref",
        lambda doi: {"authors": ["Ada Lovelace"]},
    )
    fields: dict[str, Any] = {"doi": "10.1234/abc", "title": "Title", "authors": []}
    DoiClassification().enrich_metadata(
        fields,
        {},
        [],
        required=("doi", "title", "authors"),
        local_only=False,
    )
    assert fields["authors"] == ["Ada Lovelace"]


# --------------------------------------------------------------------------- #
# ISBN handler
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("978-0-306-40615-7", "9780306406157"),
        ("0-306-40615-x", "030640615X"),
        (" 978 0 306 40615 7 ", "9780306406157"),
        ("0306406152", "0306406152"),
        ("", ""),
    ],
)
def test_isbn_digits(value: str, expected: str) -> None:
    assert isbn_digits(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0-306-40615-2", True),
        ("043942089X", True),
        ("043942089x", True),
        ("978-0-306-40615-7", True),
        ("9780306406157", True),
        ("0-306-40615-3", False),
        ("978-0-306-40615-8", False),
        ("123", False),
        ("978-0-306-40615-A", False),
        ("04394208X2", False),
    ],
)
def test_isbn_checksum_valid(value: str, expected: bool) -> None:
    assert isbn_checksum_valid(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" ISBN: 978-0-306-40615-7 ", "978-0-306-40615-7"),
        ("isbn-043942089x", "043942089X"),
        ("0306406152", "0306406152"),
        (None, None),
        (123, None),
        ("", None),
        ("978-0-306-40615-8", None),
        ("not an isbn", None),
        ("97803064061578", None),
    ],
)
def test_canonical_isbn(value: object, expected: str | None) -> None:
    assert canonical_isbn(value) == expected


@pytest.mark.parametrize(
    ("bundle_name", "expected"),
    [
        ("ISBN-978-0-306-40615-7", "978-0-306-40615-7"),
        ("isbn-0306406152", "0306406152"),
        ("ISBN-043942089x", "043942089X"),
        ("ISBN- 978-0-306-40615-7 ", "978-0-306-40615-7"),
        ("ISBN-978-0-306-40615-8", "978-0-306-40615-8"),
        ("ISBN-9780306406157-copy", "9780306406157-copy"),
        ("ISBN-", None),
        ("ISBN-   ", None),
        ("Book-9780306406157", None),
        ("", None),
    ],
)
def test_isbn_from_bundle(bundle_name: str, expected: str | None) -> None:
    assert isbn_from_bundle(bundle_name) == expected


def test_isbn_extract_bundle_hints_only_when_missing() -> None:
    handler = IsbnClassification()
    fields: dict[str, Any] = {}
    handler.extract_bundle_hints("ISBN-978-0-306-40615-7", fields)
    assert fields == {"isbn": "978-0-306-40615-7"}

    existing = {"isbn": "0306406152"}
    handler.extract_bundle_hints("ISBN-978-0-306-40615-7", existing)
    assert existing == {"isbn": "0306406152"}

    untouched: dict[str, Any] = {}
    handler.extract_bundle_hints("Book-978-0-306-40615-7", untouched)
    assert untouched == {}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ISBN 978-0-306-40615-7", "978-0-306-40615-7"),
        ("isbn: 043942089x", "043942089X"),
        ("9780306406157", "9780306406157"),
    ],
)
def test_isbn_normalize_save_fields(raw: str, expected: str) -> None:
    handler = IsbnClassification()
    fields = {"isbn": raw}
    handler.normalize_save_fields(fields, _col_spec("ISBN"))
    assert fields["isbn"] == expected


@pytest.mark.parametrize(
    "isbn",
    [
        None,
        "",
        "978-0-306-40615-8",
        "0-306-40615-3",
        "not an isbn",
        123,
        ["9780306406157"],
    ],
)
def test_isbn_normalize_save_fields_rejects_invalid(isbn: object) -> None:
    handler = IsbnClassification()
    fields = {} if isbn is None else {"isbn": isbn}
    with pytest.raises(ValueError) as caught:
        handler.normalize_save_fields(fields, _col_spec("ISBN"))
    assert str(caught.value) == "metadata.isbn must be a valid ISBN-10 or ISBN-13"


def test_isbn_resolve_bundle_reuses_existing_and_syncs_hyphenation(tmp_path: Path) -> None:
    handler = IsbnClassification()
    spec = _col_spec("ISBN")
    (tmp_path / "ISBN" / "ISBN-978-0-306-40615-7").mkdir(parents=True)
    fields = {"isbn": "9780306406157"}
    result, calls = _resolve(handler, tmp_path, spec, fields, title_slug="Title")
    assert result == "ISBN/ISBN-978-0-306-40615-7"
    assert fields["isbn"] == "978-0-306-40615-7"
    assert calls == [(tmp_path, "ISBN/placeholder")]


def test_isbn_resolve_bundle_returns_new_bundle(tmp_path: Path) -> None:
    handler = IsbnClassification()
    spec = _col_spec("ISBN")
    fields = {"isbn": "9780306406157"}
    result, calls = _resolve(handler, tmp_path, spec, fields, title_slug="Title")
    assert result == "ISBN/ISBN-9780306406157"
    assert calls == [(tmp_path, "ISBN/placeholder")]


def test_isbn_resolve_bundle_multiple_matches_conflict(tmp_path: Path) -> None:
    handler = IsbnClassification()
    spec = _col_spec("ISBN")
    (tmp_path / "ISBN" / "ISBN-978-0-306-40615-7").mkdir(parents=True)
    (tmp_path / "ISBN" / "ISBN-9780306406157").mkdir(parents=True)
    fields = {"isbn": "9780306406157"}
    with pytest.raises(ConflictError) as caught:
        _resolve(handler, tmp_path, spec, fields, title_slug="Title")
    assert str(caught.value) == (
        "Multiple archive directories hold this ISBN: "
        "ISBN-978-0-306-40615-7, ISBN-9780306406157"
    )
    assert caught.value.bundle is None


def test_isbn_resolve_bundle_unverified_suffix_conflict(tmp_path: Path) -> None:
    handler = IsbnClassification()
    spec = _col_spec("ISBN")
    (tmp_path / "ISBN" / "ISBN-9780306406157-copy").mkdir(parents=True)
    fields = {"isbn": "9780306406157"}
    with pytest.raises(ConflictError) as caught:
        _resolve(handler, tmp_path, spec, fields, title_slug="Title")
    assert str(caught.value) == (
        "An ISBN directory with an unverified suffix already exists: "
        "ISBN-9780306406157-copy"
    )
    assert caught.value.bundle is None


def test_isbn_resolve_bundle_uses_custom_collection_name(tmp_path: Path) -> None:
    handler = IsbnClassification()
    spec = _custom_spec("Books", _videos_render, bundle_depth=1)
    (tmp_path / "Books" / "ISBN-978-0-306-40615-7").mkdir(parents=True)
    fields = {"isbn": "9780306406157"}
    result, calls = _resolve(handler, tmp_path, spec, fields, title_slug="Title")
    assert result == "Books/ISBN-978-0-306-40615-7"
    assert fields["isbn"] == "978-0-306-40615-7"
    assert calls == [(tmp_path, "Books/placeholder")]


def test_isbn_validate_entry_checks_checksum() -> None:
    handler = IsbnClassification()
    spec = _col_spec("ISBN")
    meta_path = "ISBN/ISBN-9780306406157/metadata.json"
    assert handler.validate_entry(
        "ISBN/ISBN-9780306406157",
        {"isbn": "978-0-306-40615-7"},
        spec,
        metadata_path=meta_path,
    ) == []
    assert handler.validate_entry(
        "ISBN/ISBN-9780306406157",
        {"isbn": 9780306406157},
        spec,
        metadata_path=meta_path,
    ) == []
    assert handler.validate_entry(
        "ISBN/ISBN-9780306406157",
        {},
        spec,
        metadata_path=meta_path,
    ) == []

    problems = handler.validate_entry(
        "ISBN/ISBN-9780306406157",
        {"isbn": "978-0-306-40615-8"},
        spec,
        metadata_path=meta_path,
    )
    assert problems == [
        {
            "path": meta_path,
            "rule": "isbn.checksum",
            "severity": "error",
            "message": "Invalid ISBN-10 or ISBN-13 check digit: '978-0-306-40615-8'",
            "repair": "Verify the ISBN check digit and update metadata.json.",
        }
    ]


def test_isbn_check_collection_reports_collision_in_default_collection() -> None:
    handler = IsbnClassification()
    spec = _col_spec("ISBN")
    files = {
        "ISBN/ISBN-978-0-306-40615-7/metadata.json": "a",
        "ISBN/ISBN-978-0-306-40615-7/summary.md": "b",
        "ISBN/ISBN-9780306406157/metadata.json": "c",
        "DOI/other/metadata.json": "d",
    }
    problems = handler.check_collection(Path("."), files, spec)
    assert sorted(problems, key=lambda item: item["path"]) == [
        {
            "path": "ISBN/ISBN-978-0-306-40615-7",
            "rule": "isbn.collision",
            "severity": "error",
            "message": (
                "Multiple bundles for ISBN-9780306406157: "
                "ISBN/ISBN-978-0-306-40615-7, ISBN/ISBN-9780306406157"
            ),
            "repair": "Reconcile attachments into one verified ISBN-9780306406157 bundle.",
        },
        {
            "path": "ISBN/ISBN-9780306406157",
            "rule": "isbn.collision",
            "severity": "error",
            "message": (
                "Multiple bundles for ISBN-9780306406157: "
                "ISBN/ISBN-978-0-306-40615-7, ISBN/ISBN-9780306406157"
            ),
            "repair": "Reconcile attachments into one verified ISBN-9780306406157 bundle.",
        },
    ]


def test_isbn_check_collection_scoped_to_custom_collection_name() -> None:
    handler = IsbnClassification()
    spec = _custom_spec("Books", _videos_render, bundle_depth=1)
    files = {
        "Books/ISBN-978-0-306-40615-7/metadata.json": "a",
        "Books/ISBN-9780306406157/metadata.json": "b",
        "ISBN/ISBN-9780306406157/metadata.json": "c",
    }
    problems = handler.check_collection(Path("."), files, spec)
    assert {problem["path"] for problem in problems} == {
        "Books/ISBN-978-0-306-40615-7",
        "Books/ISBN-9780306406157",
    }
    assert {problem["rule"] for problem in problems} == {"isbn.collision"}
    assert all("Multiple bundles for ISBN-9780306406157" in problem["message"] for problem in problems)


def test_isbn_check_collection_no_collision_for_distinct_or_single_bundle() -> None:
    handler = IsbnClassification()
    spec = _col_spec("ISBN")
    files = {
        "ISBN/ISBN-978-0-306-40615-7/metadata.json": "a",
        "ISBN/ISBN-978-0-306-40615-7/summary.md": "b",
        "ISBN/ISBN-978-3-16-148410-0/metadata.json": "c",
        "ISBN/ISBN-0-306-40615-2/metadata.json": "d",
    }
    assert handler.check_collection(Path("."), files, spec) == []


_ISBN_REQUIRED = (
    "isbn",
    "title",
    "source",
    "published",
    "captured",
    "stage",
    "tags",
    "authors",
)


def test_isbn_enrich_metadata_local_only_skips_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(isbn: str) -> None:
        raise AssertionError(f"unexpected OpenLibrary call for {isbn}")

    monkeypatch.setattr(metadata_extract, "fetch_openlibrary", fail)
    fields: dict[str, Any] = {"isbn": "9780306406157", "title": "Incomplete"}
    sources: dict[str, Any] = {}
    warnings: list[str] = []
    IsbnClassification().enrich_metadata(
        fields,
        sources,
        warnings,
        required=_ISBN_REQUIRED,
        local_only=True,
    )
    assert fields == {"isbn": "9780306406157", "title": "Incomplete"}
    assert sources == {}
    assert warnings == []


def test_isbn_enrich_metadata_ignores_non_bibliography_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(isbn: str) -> None:
        raise AssertionError(f"unexpected OpenLibrary call for {isbn}")

    monkeypatch.setattr(metadata_extract, "fetch_openlibrary", fail)
    fields: dict[str, Any] = {
        "isbn": "9780306406157",
        "title": "Complete bibliography",
        "source": "OpenLibrary",
        "published": "2026-01-01",
        "authors": ["Ada Lovelace"],
    }
    IsbnClassification().enrich_metadata(
        fields,
        {},
        [],
        required=_ISBN_REQUIRED,
        local_only=False,
    )


def test_isbn_enrich_metadata_requires_isbn(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(isbn: str) -> None:
        raise AssertionError(f"unexpected OpenLibrary call for {isbn}")

    monkeypatch.setattr(metadata_extract, "fetch_openlibrary", fail)
    fields: dict[str, Any] = {"title": "No ISBN yet"}
    IsbnClassification().enrich_metadata(
        fields,
        {},
        [],
        required=_ISBN_REQUIRED,
        local_only=False,
    )
    assert fields == {"title": "No ISBN yet"}


def test_isbn_enrich_metadata_warns_when_openlibrary_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake(isbn: str) -> None:
        calls.append(isbn)
        return None

    monkeypatch.setattr(metadata_extract, "fetch_openlibrary", fake)
    fields: dict[str, Any] = {"isbn": "9780306406157", "title": "Incomplete"}
    warnings: list[str] = []
    IsbnClassification().enrich_metadata(
        fields,
        {},
        warnings,
        required=("isbn", "title", "authors"),
        local_only=False,
    )
    assert calls == ["9780306406157"]
    assert warnings == ["OpenLibrary lookup found no record for ISBN 9780306406157"]
    assert fields == {"isbn": "9780306406157", "title": "Incomplete"}


def test_isbn_enrich_metadata_fills_absent_and_records_raw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = {"key": "ISBN:9780306406157", "title": "Raw title"}
    seen: list[str] = []

    def fake(isbn: str) -> dict[str, Any]:
        seen.append(isbn)
        return {
            "title": "OpenLibrary title",
            "authors": ["Ada Lovelace"],
            "publisher": "OpenLibrary",
            "published": "1843",
            "url": "https://openlibrary.org/isbn/9780306406157",
            "source": "OpenLibrary",
            "raw": raw,
        }

    monkeypatch.setattr(metadata_extract, "fetch_openlibrary", fake)
    fields: dict[str, Any] = {
        "isbn": "9780306406157",
        "title": "Caller title",
        "authors": ["Caller Author"],
        "source": "",
    }
    sources: dict[str, Any] = {}
    warnings: list[str] = []
    IsbnClassification().enrich_metadata(
        fields,
        sources,
        warnings,
        required=("isbn", "title", "source", "url", "published", "authors"),
        local_only=False,
    )
    assert seen == ["9780306406157"]
    assert warnings == []
    assert fields["title"] == "Caller title"
    assert fields["authors"] == ["Caller Author"]
    assert fields["source"] == "OpenLibrary"
    assert fields["url"] == "https://openlibrary.org/isbn/9780306406157"
    assert fields["published"] == "1843"
    assert fields["publisher"] == "OpenLibrary"
    assert "raw" not in fields
    assert sources["openlibrary"] == raw
    assert sources["openlibrary"] is not raw


def test_isbn_enrich_metadata_fills_empty_authors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        metadata_extract,
        "fetch_openlibrary",
        lambda isbn: {"authors": ["Ada Lovelace"]},
    )
    fields: dict[str, Any] = {"isbn": "9780306406157", "title": "Title", "authors": []}
    IsbnClassification().enrich_metadata(
        fields,
        {},
        [],
        required=("isbn", "title", "authors"),
        local_only=False,
    )
    assert fields["authors"] == ["Ada Lovelace"]
