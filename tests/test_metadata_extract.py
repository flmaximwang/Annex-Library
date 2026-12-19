"""Tests for PDF metadata extraction and Crossref / OpenLibrary completion."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from annex_library.metadata_extract import (
    GIT_ANNEX_WARNING,
    extract_metadata,
    extract_pdf_local,
    fetch_crossref,
    fetch_openlibrary,
)

DOI = "10.1002/smll.202311661"
ISBN = "978-0-306-40615-7"
ISBN_DIGITS = "9780306406157"


# --------------------------------------------------------------------------- #
# PDF construction helpers
# --------------------------------------------------------------------------- #


def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _write_pdf(
    path: Path,
    *,
    lines: list[str] | None = None,
    title: str | None = None,
    author: str | None = None,
    subject: str | None = None,
    article_doi: str | None = None,
    xmp: bytes | None = None,
    encrypt: str | None = None,
) -> Path:
    """Build a minimal one-page PDF with real extractable text and /Info."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    content = DecodedStreamObject()
    body = lines or []
    operators = " ".join(
        f"({_escape_pdf_text(line)}) Tj 0 -16 Td" for line in body if line is not None
    )
    content.set_data(f"BT /F1 12 Tf 72 720 Td {operators} ET".encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(content)

    info: dict[str, str] = {}
    if title is not None:
        info["/Title"] = title
    if author is not None:
        info["/Author"] = author
    if subject is not None:
        info["/Subject"] = subject
    if article_doi is not None:
        info["/WPS-ARTICLEDOI"] = article_doi
    if info:
        writer.add_metadata(info)
    if xmp is not None:
        writer.xmp_metadata = xmp
    if encrypt is not None:
        writer.encrypt(encrypt)
    writer.write(str(path))
    return path


def _xmp_packet(
    *,
    title: str | None = None,
    creators: list[str] | None = None,
    doi: str | None = None,
    isbn: str | None = None,
    journal: str | None = None,
    published: str | None = None,
    created: str | None = None,
) -> bytes:
    pieces: list[str] = []
    if title is not None:
        pieces.append(
            "<dc:title><rdf:Alt>"
            f'<rdf:li xml:lang="x-default">{title}</rdf:li>'
            "</rdf:Alt></dc:title>"
        )
    if creators:
        items = "".join(f"<rdf:li>{name}</rdf:li>" for name in creators)
        pieces.append(f"<dc:creator><rdf:Seq>{items}</rdf:Seq></dc:creator>")
    if doi is not None:
        pieces.append(f"<dc:identifier>{doi}</dc:identifier>")
        pieces.append(f"<prism:doi>{doi}</prism:doi>")
    if isbn is not None:
        pieces.append(f"<prism:isbn>{isbn}</prism:isbn>")
    if journal is not None:
        pieces.append(f"<prism:publicationName>{journal}</prism:publicationName>")
    if published is not None:
        pieces.append(f"<prism:publicationDate>{published}</prism:publicationDate>")
    if created is not None:
        pieces.append(f'<xmp:CreateDate>{created}</xmp:CreateDate>')
    packet = (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about=""'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' xmlns:prism="http://prismstandard.org/namespaces/basic/2.0/"'
        ' xmlns:xmp="http://ns.adobe.com/xap/1.0/">'
        f"{''.join(pieces)}"
        "</rdf:Description></rdf:RDF></x:xmpmeta>"
        '<?xpacket end="w"?>'
    )
    return packet.encode("utf-8")


class _FakeResponse:
    def __init__(self, payload: object) -> None:
        self._payload = json.dumps(payload).encode("utf-8")
        self.closed = False

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        self.closed = True


def _install_urlopen(monkeypatch, payload: object, calls: list) -> None:
    def fake_urlopen(request, timeout=None):
        calls.append((request, timeout))
        return _FakeResponse(payload)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


# --------------------------------------------------------------------------- #
# git-annex placeholders and unreadable files
# --------------------------------------------------------------------------- #


def test_git_annex_pointer_file_is_not_present(tmp_path: Path) -> None:
    pointer = tmp_path / "placeholder.pdf"
    pointer.write_bytes(b"/annex/objects/ab/cd/hash.pdf\n")

    result = extract_pdf_local(pointer)

    assert result == {
        "pdf_present": False,
        "fields": {},
        "raw_pdf": {},
        "warnings": [GIT_ANNEX_WARNING],
    }


def test_dangling_symlink_is_not_present(tmp_path: Path) -> None:
    link = tmp_path / "dangling.pdf"
    try:
        link.symlink_to(tmp_path / "missing-target.pdf")
    except OSError as exc:
        pytest.skip(f"cannot create symlinks in this environment: {exc}")

    result = extract_pdf_local(link)

    assert result["pdf_present"] is False
    assert result["fields"] == {}
    assert result["raw_pdf"] == {}
    assert result["warnings"] == [GIT_ANNEX_WARNING]


def test_missing_file_returns_warning_without_raising(tmp_path: Path) -> None:
    result = extract_pdf_local(tmp_path / "nope.pdf")

    assert result == {
        "pdf_present": False,
        "fields": {},
        "raw_pdf": {},
        "warnings": [GIT_ANNEX_WARNING],
    }


def test_corrupt_pdf_returns_warning_without_raising(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"%PDF-1.4\nthis is not a valid pdf body")

    result = extract_pdf_local(corrupt)

    assert result["pdf_present"] is True
    assert result["fields"] == {}
    assert result["warnings"]


def test_encrypted_pdf_returns_warning_without_raising(tmp_path: Path) -> None:
    pdf = _write_pdf(tmp_path / "encrypted.pdf", lines=["Secret body"], encrypt="hunter2")

    result = extract_pdf_local(pdf)

    assert result["pdf_present"] is True
    assert result["fields"] == {}
    assert any("encrypted" in warning.casefold() for warning in result["warnings"])


# --------------------------------------------------------------------------- #
# Offline /Info, text and XMP extraction
# --------------------------------------------------------------------------- #


def test_reads_info_text_doi_isbn_title_and_authors(tmp_path: Path) -> None:
    pdf = _write_pdf(
        tmp_path / "paper.pdf",
        title="A Great Paper",
        author="Ada Lovelace; Alan Turing and Grace Hopper",
        subject=f"ISBN {ISBN}",
        article_doi=DOI,
        lines=["Small Molecules", f"DOI: https://doi.org/{DOI}.", f"ISBN {ISBN}"],
    )

    result = extract_pdf_local(pdf)

    assert result["pdf_present"] is True
    assert result["fields"]["doi"] == DOI
    assert result["fields"]["isbn"] == ISBN
    assert result["fields"]["title"] == "A Great Paper"
    assert result["fields"]["authors"] == ["Ada Lovelace", "Alan Turing", "Grace Hopper"]
    assert result["raw_pdf"]["info"]["Title"] == "A Great Paper"
    assert DOI in result["raw_pdf"]["text"]


def test_subject_prefix_is_stripped_and_suffix_case_preserved(tmp_path: Path) -> None:
    pdf = _write_pdf(
        tmp_path / "case.pdf",
        subject="https://doi.org/10.1234/arXiv.CBO-9.",
    )

    result = extract_pdf_local(pdf)

    assert result["fields"]["doi"] == "10.1234/arXiv.CBO-9"


def test_invalid_isbn_checksum_is_rejected(tmp_path: Path) -> None:
    pdf = _write_pdf(
        tmp_path / "bad-isbn.pdf",
        lines=["ISBN 978-0-306-40615-8"],
    )

    result = extract_pdf_local(pdf)

    assert "isbn" not in result["fields"]


def test_doi_from_first_page_text(tmp_path: Path) -> None:
    pdf = _write_pdf(
        tmp_path / "text-doi.pdf",
        lines=["Research Article", f"Available at https://doi.org/{DOI}"],
    )

    result = extract_pdf_local(pdf)

    assert result["fields"]["doi"] == DOI


def test_title_falls_back_to_first_clean_body_line(tmp_path: Path) -> None:
    pdf = _write_pdf(
        tmp_path / "fallback-title.pdf",
        lines=["Journal of Testing", "A Study of Widgets", f"DOI: {DOI}"],
    )

    result = extract_pdf_local(pdf)

    assert result["fields"]["title"] == "A Study of Widgets"


def test_generic_generator_title_is_ignored(tmp_path: Path) -> None:
    pdf = _write_pdf(
        tmp_path / "generic-title.pdf",
        title="Microsoft Word - manuscript.docx",
        lines=["The Real Title of the Paper", f"DOI: {DOI}"],
    )

    result = extract_pdf_local(pdf)

    assert result["fields"]["title"] == "The Real Title of the Paper"


def test_xmp_metadata_supplies_bibliographic_fields(tmp_path: Path) -> None:
    pdf = _write_pdf(
        tmp_path / "xmp.pdf",
        lines=["Body text without identifiers"],
        xmp=_xmp_packet(
            title="XMP Study of Widgets",
            creators=["Grace Hopper", "Ada Lovelace"],
            doi="10.5555/XMP.42",
            journal="Journal of Tests",
            published="2024-03-15",
            created="2024-03-01T10:00:00Z",
        ),
    )

    result = extract_pdf_local(pdf)

    assert result["fields"]["doi"] == "10.5555/XMP.42"
    assert result["fields"]["title"] == "XMP Study of Widgets"
    assert result["fields"]["authors"] == ["Grace Hopper", "Ada Lovelace"]
    assert result["fields"]["published"] == "2024-03-15"
    assert result["fields"]["journal"] == "Journal of Tests"
    assert result["raw_pdf"]["xmp"]["dc_identifier"] == "10.5555/XMP.42"


def test_xmp_create_date_is_used_when_publication_date_is_absent(tmp_path: Path) -> None:
    pdf = _write_pdf(
        tmp_path / "xmp-created.pdf",
        lines=["Body text"],
        xmp=_xmp_packet(title="Dated Title", created="2022-07-04T12:00:00Z"),
    )

    result = extract_pdf_local(pdf)

    assert result["fields"]["published"] == "2022-07-04"


# --------------------------------------------------------------------------- #
# Direct network helpers
# --------------------------------------------------------------------------- #


def _crossref_message(**overrides: object) -> dict:
    message: dict[str, object] = {
        "DOI": DOI,
        "type": "journal-article",
        "title": ["<i>A</i> Crossref Title"],
        "author": [
            {"given": "Ada", "family": "Lovelace"},
            {"name": "The Consortium"},
        ],
        "container-title": ["Small"],
        "published-print": {"date-parts": [[2023, 11, 1]]},
        "URL": f"https://doi.org/{DOI}",
    }
    message.update(overrides)
    return message


def test_fetch_crossref_parses_message(monkeypatch) -> None:
    calls: list = []
    _install_urlopen(monkeypatch, {"status": "ok", "message": _crossref_message()}, calls)

    result = fetch_crossref(DOI)

    assert result is not None
    assert result["doi"] == DOI
    assert result["title"] == "A Crossref Title"
    assert result["authors"] == ["Ada Lovelace", "The Consortium"]
    assert result["published"] == "2023-11-01"
    assert result["journal"] == "Small"
    assert result["url"] == f"https://doi.org/{DOI}"
    assert result["version_type"] == "journal-article"
    assert result["source"] == "Crossref"
    assert result["raw"]["DOI"] == DOI
    request, timeout = calls[0][0], calls[0][1]
    assert timeout == 15.0
    assert "10.1002%2Fsmll.202311661" in request.full_url
    assert request.get_header("User-agent") == "annex-library/0.4.0 (mailto:catalog@local)"


def test_fetch_crossref_marks_posted_content_preprint(monkeypatch) -> None:
    message = _crossref_message(type="posted-content", subtype="preprint")
    _install_urlopen(monkeypatch, {"message": message}, [])

    result = fetch_crossref(DOI)

    assert result is not None
    assert result["version_type"] == "preprint"


def test_fetch_crossref_returns_none_on_http_error(monkeypatch) -> None:
    def fail(*args, **kwargs):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(urllib.request, "urlopen", fail)

    assert fetch_crossref(DOI) is None


def test_fetch_crossref_returns_none_on_bad_json(monkeypatch) -> None:
    class BadResponse:
        def read(self) -> bytes:
            return b"not json"

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: BadResponse())

    assert fetch_crossref(DOI) is None


def test_fetch_openlibrary_parses_entry(monkeypatch) -> None:
    calls: list = []
    payload = {
        f"ISBN:{ISBN_DIGITS}": {
            "title": "Open Library Title",
            "authors": [{"name": "Grace Hopper"}],
            "publishers": [{"name": "Academic Press"}],
            "publish_date": "November 2002",
            "url": "https://openlibrary.org/books/OL1M/Open_Library_Title",
        }
    }
    _install_urlopen(monkeypatch, payload, calls)

    result = fetch_openlibrary(ISBN)

    assert result is not None
    assert result["isbn"] == ISBN
    assert result["title"] == "Open Library Title"
    assert result["authors"] == ["Grace Hopper"]
    assert result["publisher"] == "Academic Press"
    assert result["published"] == "2002-11"
    assert result["source"] == "OpenLibrary"
    assert result["raw"]["title"] == "Open Library Title"
    request, timeout = calls[0][0], calls[0][1]
    assert timeout == 15.0
    assert f"ISBN:{ISBN_DIGITS}" in request.full_url
    assert "jscmd=data" in request.full_url


def test_fetch_openlibrary_returns_none_for_unknown_isbn(monkeypatch) -> None:
    _install_urlopen(monkeypatch, {}, [])

    assert fetch_openlibrary(ISBN) is None


# --------------------------------------------------------------------------- #
# extract_metadata: precedence, local-only mode and honest missing fields
# --------------------------------------------------------------------------- #


def test_bundle_name_derives_doi(tmp_path: Path) -> None:
    result = extract_metadata(
        bundle_name="DOI-10.1002_smll.202311661",
        metadata={
            "title": "Bundle Title",
            "authors": ["Ada Lovelace"],
            "source": "Crossref",
            "url": f"https://doi.org/{DOI}",
            "published": "2023-11-01",
            "version_type": "journal-article",
        },
        local_only=True,
    )

    assert result["collection"] == "DOI"
    assert result["fields"]["doi"] == DOI
    assert result["missing"] == []
    assert result["ok"] is True
    assert result["fields"]["stage"] == "library"
    assert result["fields"]["tags"] == []


def test_bundle_name_derives_isbn(tmp_path: Path) -> None:
    result = extract_metadata(
        bundle_name=f"ISBN-{ISBN}",
        metadata={
            "title": "Bundle Book",
            "authors": ["Grace Hopper"],
            "source": "OpenLibrary",
            "published": "2002",
        },
        local_only=True,
    )

    assert result["collection"] == "ISBN"
    assert result["fields"]["isbn"] == ISBN
    assert result["missing"] == []
    assert result["ok"] is True


def test_bundle_name_keeps_stripped_isbn_even_with_x_check_digit() -> None:
    result = extract_metadata(
        bundle_name="ISBN-978-0-12-457551-X",
        metadata={
            "title": "Bundle Book",
            "authors": ["Grace Hopper"],
            "source": "OpenLibrary",
            "published": "2002",
            "url": "https://openlibrary.org/isbn/978012457551X",
        },
        local_only=True,
    )

    assert result["collection"] == "ISBN"
    assert result["fields"]["isbn"] == "978-0-12-457551-X"
    assert result["missing"] == []
    assert result["ok"] is True


def test_caller_metadata_wins_and_complete_fields_skip_network(monkeypatch, tmp_path: Path) -> None:
    pdf = _write_pdf(
        tmp_path / "precedence.pdf",
        title="PDF Title",
        author="PDF Author",
        article_doi=DOI,
    )

    def fail(*args, **kwargs):
        raise AssertionError("network must not be called when metadata is complete")

    monkeypatch.setattr(urllib.request, "urlopen", fail)

    result = extract_metadata(
        pdf_path=pdf,
        metadata={
            "doi": DOI,
            "title": "Caller Title",
            "authors": ["Caller Author"],
            "source": "Caller Source",
            "url": "https://example.test/paper",
            "published": "2023-11-01",
            "version_type": "journal-article",
        },
    )

    assert result["fields"]["title"] == "Caller Title"
    assert result["fields"]["authors"] == ["Caller Author"]
    assert result["fields"]["source"] == "Caller Source"
    assert result["fields"]["stage"] == "library"
    assert result["fields"]["captured"]
    assert result["fields"]["tags"] == []
    assert result["missing"] == []
    assert result["ok"] is True
    assert "crossref" not in result["sources"]
    assert "pdf" in result["sources"]


def test_local_only_never_calls_network(monkeypatch, tmp_path: Path) -> None:
    pdf = _write_pdf(tmp_path / "local.pdf", article_doi=DOI, lines=[f"DOI: {DOI}"])

    def fail(*args, **kwargs):
        raise AssertionError("local_only=True must never touch the network")

    monkeypatch.setattr(urllib.request, "urlopen", fail)

    result = extract_metadata(pdf_path=pdf, local_only=True)

    assert result["local_only"] is True
    assert result["fields"]["doi"] == DOI
    assert "crossref" not in result["sources"]
    assert result["warnings"] == []
    assert set(result["missing"]) == {
        "title",
        "source",
        "url",
        "published",
        "authors",
        "version_type",
    }
    assert result["ok"] is False


def test_crossref_completes_missing_fields(monkeypatch, tmp_path: Path) -> None:
    pdf = _write_pdf(tmp_path / "crossref.pdf", article_doi=DOI, lines=[f"DOI: {DOI}"])
    calls: list = []
    message = _crossref_message()
    _install_urlopen(monkeypatch, {"status": "ok", "message": message}, calls)

    result = extract_metadata(pdf_path=pdf, local_only=False)

    assert result["collection"] == "DOI"
    assert result["fields"]["title"] == "A Crossref Title"
    assert result["fields"]["authors"] == ["Ada Lovelace", "The Consortium"]
    assert result["fields"]["published"] == "2023-11-01"
    assert result["fields"]["journal"] == "Small"
    assert result["fields"]["url"] == f"https://doi.org/{DOI}"
    assert result["fields"]["version_type"] == "journal-article"
    assert result["fields"]["source"] == "Crossref"
    assert result["sources"]["crossref"] == message
    assert "pdf" in result["sources"]
    assert result["missing"] == []
    assert result["ok"] is True
    assert result["warnings"] == []


def test_crossref_failure_reports_missing_without_fabricating(monkeypatch, tmp_path: Path) -> None:
    pdf = _write_pdf(tmp_path / "offline.pdf", article_doi=DOI, lines=[f"DOI: {DOI}"])

    def fail(*args, **kwargs):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(urllib.request, "urlopen", fail)

    result = extract_metadata(pdf_path=pdf, local_only=False)

    assert result["fields"]["doi"] == DOI
    assert any("Crossref" in warning for warning in result["warnings"])
    assert "crossref" not in result["sources"]
    for absent in ("title", "authors", "url", "published", "version_type"):
        assert absent not in result["fields"]
        assert absent in result["missing"]
    assert result["ok"] is False


def test_openlibrary_completes_isbn_fields(monkeypatch, tmp_path: Path) -> None:
    pdf = _write_pdf(tmp_path / "book.pdf", lines=[f"ISBN {ISBN}"])
    calls: list = []
    entry = {
        "title": "Open Library Title",
        "authors": [{"name": "Grace Hopper"}],
        "publishers": [{"name": "Academic Press"}],
        "publish_date": "November 2002",
        "url": "https://openlibrary.org/books/OL1M/Open_Library_Title",
    }
    _install_urlopen(monkeypatch, {f"ISBN:{ISBN_DIGITS}": entry}, calls)

    result = extract_metadata(pdf_path=pdf, local_only=False)

    assert result["collection"] == "ISBN"
    assert result["fields"]["isbn"] == ISBN
    assert result["fields"]["title"] == "Open Library Title"
    assert result["fields"]["authors"] == ["Grace Hopper"]
    assert result["fields"]["publisher"] == "Academic Press"
    assert result["fields"]["published"] == "2002-11"
    assert result["fields"]["source"] == "OpenLibrary"
    assert result["sources"]["openlibrary"] == entry
    assert result["missing"] == []
    assert result["ok"] is True


def test_openlibrary_failure_reports_missing(monkeypatch, tmp_path: Path) -> None:
    pdf = _write_pdf(tmp_path / "book-offline.pdf", lines=[f"ISBN {ISBN}"])

    def fail(*args, **kwargs):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(urllib.request, "urlopen", fail)

    result = extract_metadata(pdf_path=pdf, local_only=False)

    assert result["fields"]["isbn"] == ISBN
    assert any("OpenLibrary" in warning for warning in result["warnings"])
    assert "openlibrary" not in result["sources"]
    assert "title" in result["missing"]
    assert result["ok"] is False


def test_empty_authors_list_is_reported_missing_and_not_overwritten(tmp_path: Path) -> None:
    result = extract_metadata(
        metadata={
            "doi": DOI,
            "title": "Title",
            "authors": [],
            "source": "Crossref",
            "url": f"https://doi.org/{DOI}",
            "published": "2023-11-01",
            "version_type": "journal-article",
        },
        local_only=True,
    )

    assert result["fields"]["authors"] == []
    assert "authors" in result["missing"]
    assert result["ok"] is False


def test_parenthesized_doi_preserved_while_outer_delimiters_strip(tmp_path: Path) -> None:
    from annex_library.metadata_extract import _doi_from_text

    assert _doi_from_text("10.1016/S0022-0728(99)00346-0") == "10.1016/S0022-0728(99)00346-0"
    assert _doi_from_text("(doi:10.1016/S0022-0728(99)00346-0).") == "10.1016/S0022-0728(99)00346-0"
    assert _doi_from_text("[https://doi.org/10.1016/S0022-0728(99)00346-0]") == "10.1016/S0022-0728(99)00346-0"
    result = extract_metadata(
        bundle_name="DOI-10.1016_S0022-0728(99)00346-0",
        metadata={
            "title": "Bisquert Paper",
            "authors": ["J. Bisquert"],
            "source": "Crossref",
            "url": "https://doi.org/10.1016/S0022-0728(99)00346-0",
            "published": "1999",
            "version_type": "journal-article",
        },
        local_only=True,
    )
    assert result["fields"]["doi"] == "10.1016/S0022-0728(99)00346-0"
    assert result["ok"] is True
