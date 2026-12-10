"""PDF metadata extraction with optional Crossref / OpenLibrary completion.

The extractor is deliberately conservative: it fills only fields it can read
from the PDF (or from an explicit network lookup) and never invents a title,
author list, URL, publication date or version type.  ``stage``, ``captured``
and ``tags`` are the only defaults this module supplies.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import re
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pypdf import PdfReader

from .spec import DEFAULT_CONFIG, CatalogSpec, parse_spec
from .validation import canonical_isbn, isbn_digits

__all__ = [
    "GIT_ANNEX_WARNING",
    "extract_metadata",
    "extract_pdf_local",
    "fetch_crossref",
    "fetch_openlibrary",
]

GIT_ANNEX_WARNING = "PDF content is not locally present (git-annex placeholder)"
_ANNEX_POINTER_PREFIX = b"/annex/objects/"
_POINTER_MAX_SIZE = 4096
_MAX_TEXT_PAGES = 3
_CROSSREF_URL = "https://api.crossref.org/works/{}"
_OPENLIBRARY_URL = "https://openlibrary.org/api/books?bibkeys=ISBN:{}&format=json&jscmd=data"
_USER_AGENT = "annex-library/0.4.0 (mailto:catalog@local)"

_DOI_RE = re.compile(r"10\.\d{4,}/[^\s<>,;\"']+")
_DOI_VALID_RE = re.compile(r"10\.\d{4,}/[^\s/]+(?:/[^\s/]+)*\Z", re.I)
_DOI_PREFIX_RE = re.compile(
    r"^(?:https?://(?:dx\.)?doi\.org/|(?:dx\.)?doi\.org/|doi\s*:\s*)", re.I
)
_ISBN_RE = re.compile(r"ISBN[-:\s]*(?:97[89][- ]?)?(?:\d[- ]?){9}[\dXx]", re.I)
_TRAILING_PUNCTUATION = ".,;:!?'\""
_SPACE_RE = re.compile(r"\s+")
_DATE_RE = re.compile(r"(?<!\d)(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?(?!\d)")

_DC_NS = "http://purl.org/dc/elements/1.1/"
_PRISM_NAMESPACES = (
    "http://prismstandard.org/namespaces/basic/2.0/",
    "http://prismstandard.org/namespaces/1.2/",
)
_XMP_NS = "http://ns.adobe.com/xap/1.0/"

_GENERIC_TITLES = {
    "untitled",
    "untitled document",
    "no title",
    "title",
    "document",
    "microsoft word",
}
_HEADER_RE = re.compile(
    r"^(?:"
    r"doi\s*:|https?://|www\.|"
    r"issn\b|isbn\b|arxiv\b|"
    r"received\b|accepted\b|published\b|revised\b|available online\b|"
    r"research article\b|review article\b|original article\b|article\b|"
    r"abstract\b|keywords?\b|introduction\b|"
    r"vol(?:ume)?\.?\s*\d|page\s+\d+|copyright\b|©|"
    r"journal of\b|proceedings of\b|transactions on\b"
    r")",
    re.I,
)
_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


# --------------------------------------------------------------------------- #
# Small text helpers
# --------------------------------------------------------------------------- #


def _text(value: object) -> str | None:
    """Return a stripped string, or ``None`` for a non-string/empty value."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _collapse(value: str) -> str:
    return _SPACE_RE.sub(" ", value).strip()


def _strip_html(value: str) -> str:
    return _collapse(html.unescape(re.sub(r"<[^>]+>", "", value)))


def _doi_from_text(value: object) -> str | None:
    """Extract and validate one DOI from free text, preserving suffix case."""
    if not isinstance(value, str):
        return None
    match = _DOI_RE.search(value)
    if match is None:
        return None
    doi = match.group(0)
    # The regex normally starts at "10." but strip a URL prefix if a caller
    # passes the whole string through a different path.
    doi = _DOI_PREFIX_RE.sub("", doi, count=1).strip()
    doi = doi.rstrip(_TRAILING_PUNCTUATION)
    for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
        while doi.endswith(closing) and doi.count(closing) > doi.count(opening):
            doi = doi[:-1]
    doi = doi.rstrip(_TRAILING_PUNCTUATION)
    return doi if _DOI_VALID_RE.fullmatch(doi) else None


def _isbn_from_text(value: object) -> str | None:
    """Extract the first checksum-valid ISBN from free text."""
    if not isinstance(value, str):
        return None
    for match in _ISBN_RE.finditer(value):
        canonical = canonical_isbn(match.group(0))
        if canonical is not None:
            return canonical
    return canonical_isbn(value)


def _clean_title(value: object) -> str | None:
    """Return a usable title or ``None`` for generic autocreated junk."""
    if isinstance(value, (list, tuple)):
        for item in value:
            cleaned = _clean_title(item)
            if cleaned is not None:
                return cleaned
        return None
    text = _text(value)
    if text is None:
        return None
    text = _collapse(_strip_html(text))
    if not text:
        return None
    lowered = text.casefold()
    if lowered in _GENERIC_TITLES:
        return None
    if lowered.startswith(("microsoft word -", "microsoft powerpoint -")):
        return None
    if lowered.startswith(("doi:", "doi ", "https://doi.org/", "http://doi.org/")):
        return None
    if _DOI_VALID_RE.fullmatch(text) or _DOI_RE.fullmatch(text):
        return None
    if re.fullmatch(r"[^/\\]+\.pdf", text, re.I):
        return None
    return text


def _split_authors(value: object) -> list[str]:
    """Split ``;`` / ``,`` / `` and `` separated names into a clean list."""
    if isinstance(value, (list, tuple)):
        chunks: list[str] = []
        for item in value:
            if isinstance(item, str):
                chunks.extend(_split_authors(item))
        return chunks
    text = _text(value)
    if text is None:
        return []
    authors: list[str] = []
    for part in re.split(r"\s*(?:;|,|\band\b)\s*", text):
        name = part.strip().strip("\"'“”‘’")
        if not name:
            continue
        if not any(char.isalnum() for char in name):
            continue
        if len(name) == 1 and not name.isalpha():
            continue
        if name not in authors:
            authors.append(name)
    return authors


def _normalise_date(value: object) -> str | None:
    """Return ``YYYY-MM-DD``, ``YYYY-MM`` or ``YYYY`` for a date value."""
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    text = _text(value)
    if text is None:
        return None
    match = _DATE_RE.search(text)
    if match is None:
        return None
    year = int(match.group(1))
    if not 1000 <= year <= 9999:
        return None
    if match.group(2) is None:
        return f"{year:04d}"
    month = int(match.group(2))
    if not 1 <= month <= 12:
        return None
    if match.group(3) is None:
        return f"{year:04d}-{month:02d}"
    day = int(match.group(3))
    try:
        dt.date(year, month, day)
    except ValueError:
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def _date_from_parts(parts: object) -> str | None:
    """Format a Crossref ``date-parts`` entry."""
    if not isinstance(parts, (list, tuple)) or not parts:
        return None
    values: list[int] = []
    for item in parts[:3]:
        try:
            values.append(int(item))
        except (TypeError, ValueError):
            return None
    if not values:
        return None
    year = values[0]
    if not 1000 <= year <= 9999:
        return None
    if len(values) == 1:
        return f"{year:04d}"
    month = values[1]
    if not 1 <= month <= 12:
        return f"{year:04d}"
    if len(values) == 2:
        return f"{year:04d}-{month:02d}"
    day = values[2]
    try:
        dt.date(year, month, day)
    except ValueError:
        return f"{year:04d}-{month:02d}"
    return f"{year:04d}-{month:02d}-{day:02d}"


_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def _openlibrary_date(value: object) -> str | None:
    """Parse OpenLibrary's varied ``publish_date`` spellings."""
    text = _text(value)
    if text is None:
        return None
    # ISO-like values ("2002", "2002-11", "2002-11-05") are unambiguous.
    if re.match(r"^\d{4}(?:-\d{1,2}(?:-\d{1,2})?)?\b", text):
        return _normalise_date(text)
    match = re.search(r"\b([A-Za-z]{3,9})\s+(\d{1,2})?,?\s*(\d{4})\b", text)
    if match is None:
        match = re.search(r"\b([A-Za-z]{3,9})\s+(\d{4})\b", text)
        if match is None:
            return None
        month_name, year_text = match.group(1), match.group(2)
        day_text = None
    else:
        month_name, day_text, year_text = match.group(1), match.group(2), match.group(3)
    month = _MONTHS.get(month_name[:3].casefold())
    if month is None:
        return None
    year = int(year_text)
    if day_text is None:
        return f"{year:04d}-{month:02d}"
    day = int(day_text)
    try:
        dt.date(year, month, day)
    except ValueError:
        return f"{year:04d}-{month:02d}"
    return f"{year:04d}-{month:02d}-{day:02d}"


# --------------------------------------------------------------------------- #
# PDF facts
# --------------------------------------------------------------------------- #


def _info_table(reader: PdfReader) -> dict[str, str]:
    try:
        metadata = reader.metadata
    except Exception:  # noqa: BLE001 - corrupt/encrypted metadata must not crash
        return {}
    if metadata is None:
        return {}
    table: dict[str, str] = {}
    for key, value in metadata.items():
        name = str(key).lstrip("/")
        if value is None:
            continue
        table[name] = str(value)
    return table


def _info_value(info: Mapping[str, str], *names: str) -> str | None:
    folded = {key.casefold(): value for key, value in info.items()}
    for name in names:
        value = folded.get(name.casefold())
        if value is not None and value.strip():
            return value
    return None


def _node_text(node: object) -> str:
    parts: list[str] = []
    for child in getattr(node, "childNodes", []):
        if child.nodeType == child.TEXT_NODE:
            parts.append(child.data)
        elif child.nodeType == child.ELEMENT_NODE:
            parts.append(_node_text(child))
    return "".join(parts)


def _xmp_values(xmp: object, namespaces: tuple[str, ...], name: str) -> list[str]:
    values: list[str] = []
    for namespace in namespaces:
        try:
            elements = xmp.get_element("", namespace, name)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - malformed XMP is best-effort
            continue
        for element in elements:
            if element.nodeType == element.ATTRIBUTE_NODE:
                value = element.nodeValue
            else:
                value = _node_text(element)
            cleaned = _text(value)
            if cleaned is not None and cleaned not in values:
                values.append(cleaned)
    return values


def _xmp_first(xmp: object, namespaces: tuple[str, ...], name: str) -> str | None:
    values = _xmp_values(xmp, namespaces, name)
    return values[0] if values else None


def _xmp_title(xmp: object) -> str | None:
    try:
        title = xmp.dc_title  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        title = None
    if isinstance(title, Mapping):
        for key in ("x-default", "en", "en-US"):
            value = title.get(key)
            cleaned = _clean_title(value)
            if cleaned is not None:
                return cleaned
        for value in title.values():
            cleaned = _clean_title(value)
            if cleaned is not None:
                return cleaned
    else:
        cleaned = _clean_title(title)
        if cleaned is not None:
            return cleaned
    return _clean_title(_xmp_first(xmp, (_DC_NS,), "title"))


def _xmp_identifiers(xmp: object) -> list[str]:
    values: list[str] = []
    try:
        identifier = xmp.dc_identifier  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        identifier = None
    if isinstance(identifier, str) and identifier.strip():
        values.append(identifier.strip())
    for name in ("doi", "isbn", "identifier"):
        values.extend(_xmp_values(xmp, _PRISM_NAMESPACES, name))
    try:
        custom = xmp.custom_properties  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        custom = {}
    if isinstance(custom, Mapping):
        for key, value in custom.items():
            folded = str(key).casefold()
            if "doi" in folded or "isbn" in folded or folded == "identifier":
                if isinstance(value, str):
                    values.append(value)
    return values


def _xmp_creators(xmp: object) -> list[str]:
    try:
        creators = xmp.dc_creator  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        creators = None
    if isinstance(creators, str):
        return _split_authors(creators)
    if isinstance(creators, (list, tuple)):
        return _split_authors(list(creators))
    return []


def _xmp_raw(xmp: object) -> dict[str, Any]:
    """Collect the XMP values this module understands into a JSON-safe dict."""
    raw: dict[str, Any] = {}
    try:
        title = xmp.dc_title  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        title = None
    if title:
        raw["dc_title"] = title
    creators = _xmp_creators(xmp)
    if creators:
        raw["dc_creator"] = creators
    try:
        identifier = xmp.dc_identifier  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        identifier = None
    if identifier:
        raw["dc_identifier"] = identifier
    prism: dict[str, str] = {}
    for field, name in (
        ("doi", "doi"),
        ("isbn", "isbn"),
        ("publication_name", "publicationName"),
        ("publication_date", "publicationDate"),
    ):
        value = _xmp_first(xmp, _PRISM_NAMESPACES, name)
        if value is not None:
            prism[field] = value
    if prism:
        raw["prism"] = prism
    try:
        created = xmp.xmp_create_date  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        created = None
    normalized = _normalise_date(created)
    if normalized is not None:
        raw["xmp_create_date"] = normalized
    try:
        custom = xmp.custom_properties  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        custom = {}
    if isinstance(custom, Mapping) and custom:
        raw["custom_properties"] = {str(key): value for key, value in custom.items()}
    return raw


def _page_texts(reader: PdfReader, warnings: list[str]) -> list[str]:
    texts: list[str] = []
    try:
        pages = reader.pages
        count = min(len(pages), _MAX_TEXT_PAGES)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"could not read PDF pages: {exc}")
        return []
    for index in range(count):
        try:
            text = pages[index].extract_text() or ""
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"could not extract text from page {index + 1}: {exc}")
            continue
        if text.strip():
            texts.append(text)
    return texts


def _title_from_text(text: str) -> str | None:
    for raw_line in text.splitlines():
        line = _collapse(_strip_html(raw_line))
        if len(line) < 8 or len(line) > 300:
            continue
        if not re.search(r"[A-Za-z\u3400-\u9fff\uac00-\ud7af]", line):
            continue
        if _HEADER_RE.match(line) or _EMAIL_RE.match(line):
            continue
        if _DOI_RE.search(line) or _ISBN_RE.search(line):
            continue
        digits = sum(char.isdigit() for char in line)
        if digits > len(line) * 0.5:
            continue
        cleaned = _clean_title(line)
        if cleaned is not None:
            return cleaned
    return None


# --------------------------------------------------------------------------- #
# Offline PDF extraction
# --------------------------------------------------------------------------- #


def _placeholder_result(warning: str) -> dict[str, Any]:
    return {
        "pdf_present": False,
        "fields": {},
        "raw_pdf": {},
        "warnings": [warning],
    }


def extract_pdf_local(pdf_path: Path) -> dict[str, Any]:
    """Extract metadata from a local PDF without any network access.

    A git-annex placeholder (dangling symlink or a small pointer file) is not
    an error: it reports ``pdf_present=False`` and a warning.  Encrypted and
    corrupt PDFs likewise return warnings instead of raising.
    """
    path = Path(pdf_path)
    warnings: list[str] = []

    if path.is_symlink() and not path.exists():
        return _placeholder_result(GIT_ANNEX_WARNING)
    if not path.exists():
        return _placeholder_result(GIT_ANNEX_WARNING)
    if not path.is_file():
        return _placeholder_result(f"PDF path is not a file: {path}")

    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            prefix = handle.read(_POINTER_MAX_SIZE)
    except OSError as exc:
        return _placeholder_result(f"PDF file is not readable: {exc}")

    stripped = prefix.lstrip()
    if size < _POINTER_MAX_SIZE and (
        prefix.startswith(_ANNEX_POINTER_PREFIX) or stripped.startswith(_ANNEX_POINTER_PREFIX)
    ):
        return _placeholder_result(GIT_ANNEX_WARNING)

    try:
        reader = PdfReader(str(path))
    except Exception as exc:  # noqa: BLE001 - any corrupt input must not crash
        return {
            "pdf_present": True,
            "fields": {},
            "raw_pdf": {},
            "warnings": [f"could not read PDF: {exc}"],
        }

    try:
        encrypted = reader.is_encrypted
    except Exception:  # noqa: BLE001
        encrypted = False
    if encrypted:
        unlocked = False
        try:
            unlocked = reader.decrypt("") != 0
        except Exception:  # noqa: BLE001
            unlocked = False
        if not unlocked:
            return {
                "pdf_present": True,
                "fields": {},
                "raw_pdf": {},
                "warnings": ["PDF is encrypted; metadata could not be read"],
            }
        warnings.append("PDF is encrypted; extracted with an empty password")

    info = _info_table(reader)
    try:
        xmp = reader.xmp_metadata
    except Exception as exc:  # noqa: BLE001
        xmp = None
        warnings.append(f"could not read PDF XMP metadata: {exc}")

    page_texts = _page_texts(reader, warnings)
    text = "\n".join(page_texts)
    first_page_text = page_texts[0] if page_texts else ""
    fields: dict[str, Any] = {}

    # DOI: /WPS-ARTICLEDOI, /doi, /Subject, XMP identifiers, then page text.
    doi_candidates = [
        _info_value(info, "WPS-ARTICLEDOI", "WPS-ARTICLE-DOI", "doi"),
    ]
    subject = _info_value(info, "Subject")
    if subject is not None:
        doi_candidates.append(subject)
    if xmp is not None:
        doi_candidates.extend(_xmp_identifiers(xmp))
    doi_candidates.append(text)
    for candidate in doi_candidates:
        doi = _doi_from_text(candidate)
        if doi is not None:
            fields["doi"] = doi
            break

    # ISBN: /Subject, XMP identifiers, then the first three pages.
    isbn_candidates = [subject, _info_value(info, "ISBN", "isbn")]
    if xmp is not None:
        isbn_candidates.extend(_xmp_identifiers(xmp))
    isbn_candidates.append(text)
    for candidate in isbn_candidates:
        isbn = _isbn_from_text(candidate)
        if isbn is not None:
            fields["isbn"] = isbn
            break

    # Title: /Title, XMP dc:title, then a clean first substantial line.
    for candidate in (
        _info_value(info, "Title"),
        _xmp_title(xmp) if xmp is not None else None,
        _title_from_text(first_page_text),
    ):
        title = _clean_title(candidate)
        if title is not None:
            fields["title"] = title
            break

    # Authors: /Author, then XMP dc:creator.
    for candidate in (
        _info_value(info, "Author"),
        _xmp_creators(xmp) if xmp is not None else None,
    ):
        authors = _split_authors(candidate)
        if authors:
            fields["authors"] = authors
            break

    if xmp is not None:
        published = _normalise_date(_xmp_first(xmp, _PRISM_NAMESPACES, "publicationDate"))
        if published is None:
            try:
                published = _normalise_date(xmp.xmp_create_date)  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                published = None
        if published is not None:
            fields["published"] = published

        journal = _xmp_first(xmp, _PRISM_NAMESPACES, "publicationName")
        if journal is not None:
            fields["journal"] = journal

    raw_pdf: dict[str, Any] = {}
    if info:
        raw_pdf["info"] = info
    if xmp is not None:
        xmp_table = _xmp_raw(xmp)
        if xmp_table:
            raw_pdf["xmp"] = xmp_table
    if text:
        raw_pdf["text"] = text

    return {
        "pdf_present": True,
        "fields": fields,
        "raw_pdf": raw_pdf,
        "warnings": warnings,
    }


# --------------------------------------------------------------------------- #
# Network lookups
# --------------------------------------------------------------------------- #


def _request_json(url: str, *, timeout: float) -> Any:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read()
    return json.loads(payload.decode("utf-8"))


def _first_string(value: object) -> str | None:
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, (list, tuple)):
        for item in value:
            cleaned = _first_string(item)
            if cleaned is not None:
                return cleaned
    return None


def fetch_crossref(doi: str, *, timeout: float = 15.0) -> dict[str, Any] | None:
    """Look one DOI up in Crossref, returning ``None`` on any failure."""
    doi = str(doi).strip()
    if not doi:
        return None
    url = _CROSSREF_URL.format(urllib.parse.quote(doi, safe=""))
    try:
        payload = _request_json(url, timeout=timeout)
    except Exception:  # noqa: BLE001 - network/HTTP/JSON errors are all "no result"
        return None
    if not isinstance(payload, Mapping):
        return None
    message = payload.get("message")
    if not isinstance(message, Mapping):
        return None

    title = _first_string(message.get("title"))
    if title is not None:
        title = _strip_html(title) or None

    authors: list[str] = []
    raw_authors = message.get("author")
    if isinstance(raw_authors, list):
        for entry in raw_authors:
            if not isinstance(entry, Mapping):
                continue
            name = _text(entry.get("name"))
            if name is None:
                given = _text(entry.get("given")) or ""
                family = _text(entry.get("family")) or ""
                name = " ".join(part for part in (given, family) if part).strip() or None
            if name is not None and name not in authors:
                authors.append(name)

    published = None
    for key in ("published-print", "published-online", "issued", "created"):
        table = message.get(key)
        if not isinstance(table, Mapping):
            continue
        parts = table.get("date-parts")
        if isinstance(parts, list) and parts:
            published = _date_from_parts(parts[0])
            if published is not None:
                break

    journal = _first_string(message.get("container-title"))
    entry_type = _text(message.get("type"))
    subtype = _text(message.get("subtype"))
    if entry_type == "posted-content" and subtype == "preprint":
        version_type = "preprint"
    else:
        version_type = entry_type or "journal-article"

    result_url = _text(message.get("URL")) or f"https://doi.org/{doi}"
    result: dict[str, Any] = {
        "doi": _text(message.get("DOI")) or doi,
        "title": title,
        "authors": authors,
        "published": published,
        "journal": journal,
        "url": result_url,
        "version_type": version_type,
        "source": "Crossref",
        "raw": dict(message),
    }
    return result


def fetch_openlibrary(isbn: str, *, timeout: float = 15.0) -> dict[str, Any] | None:
    """Look one ISBN up in OpenLibrary, returning ``None`` on any failure."""
    digits = isbn_digits(str(isbn))
    if not digits:
        return None
    url = _OPENLIBRARY_URL.format(urllib.parse.quote(digits, safe=""))
    try:
        payload = _request_json(url, timeout=timeout)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(payload, Mapping):
        return None
    entry = payload.get(f"ISBN:{digits}")
    if not isinstance(entry, Mapping):
        return None

    authors: list[str] = []
    raw_authors = entry.get("authors")
    if isinstance(raw_authors, list):
        for author in raw_authors:
            if isinstance(author, Mapping):
                name = _text(author.get("name"))
                if name is not None and name not in authors:
                    authors.append(name)
    if not authors:
        authors = _split_authors(entry.get("by_statement"))

    publisher = None
    publishers = entry.get("publishers")
    if isinstance(publishers, list):
        for item in publishers:
            if isinstance(item, Mapping):
                publisher = _text(item.get("name"))
            elif isinstance(item, str):
                publisher = _text(item)
            if publisher is not None:
                break
    if publisher is None:
        publisher = _text(entry.get("publisher"))

    published = _openlibrary_date(entry.get("publish_date"))
    result_url = _text(entry.get("url")) or f"https://openlibrary.org/isbn/{digits}"
    return {
        "isbn": canonical_isbn(isbn) or str(isbn).strip(),
        "title": _clean_title(entry.get("title")),
        "authors": authors,
        "publisher": publisher,
        "published": published,
        "url": result_url,
        "source": "OpenLibrary",
        "raw": dict(entry),
    }


# --------------------------------------------------------------------------- #
# Bundle-name fallbacks
# --------------------------------------------------------------------------- #


def _doi_from_bundle(bundle_name: str) -> str | None:
    name = bundle_name.strip()
    if name[:4].casefold() != "doi-":
        return None
    rest = name[4:]
    if "/" not in rest:
        match = re.match(r"^(10\.\d{4,})_(.+)$", rest)
        if match is not None:
            rest = f"{match.group(1)}/{match.group(2)}"
    return _doi_from_text(rest)


def _isbn_from_bundle(bundle_name: str) -> str | None:
    name = bundle_name.strip()
    if name[:5].casefold() != "isbn-":
        return None
    stripped = name[5:].strip()
    if not stripped:
        return None
    # Bundle names are caller-supplied labels, so keep the stripped value when
    # the checksum is not valid instead of silently dropping the identifier.
    return canonical_isbn(stripped) or stripped


# --------------------------------------------------------------------------- #
# Main entry point
# --------------------------------------------------------------------------- #


def _absent(fields: Mapping[str, object], name: str) -> bool:
    if name not in fields:
        return True
    value = fields[name]
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if name == "authors":
        return not isinstance(value, (list, tuple)) or not value
    return False


def _fill_absent(fields: dict[str, Any], candidate: Mapping[str, object]) -> None:
    for key, value in candidate.items():
        if value is None:
            continue
        if key == "raw":
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, (list, tuple)) and key == "authors" and not value:
            continue
        if key not in fields:
            fields[key] = value


def extract_metadata(
    *,
    collection: str | None = None,
    pdf_path: Path | None = None,
    metadata: Mapping[str, object] | None = None,
    bundle_name: str | None = None,
    local_only: bool = False,
    spec: CatalogSpec | None = None,
) -> dict[str, Any]:
    """Assemble catalog metadata from caller values, a PDF and network lookups.

    Caller-supplied ``metadata`` always wins.  The PDF contributes any field
    it can extract, and Crossref / OpenLibrary are consulted only when a
    required bibliography field is still missing and ``local_only`` is false.
    """
    spec = spec or parse_spec(DEFAULT_CONFIG, source="default")
    fields: dict[str, Any] = {}
    sources: dict[str, Any] = {}
    warnings: list[str] = []

    if metadata is not None:
        for key, value in metadata.items():
            if key == "sources" and isinstance(value, Mapping):
                sources.update(value)
                continue
            if value is not None:
                fields[key] = value

    if bundle_name:
        if "doi" not in fields:
            doi = _doi_from_bundle(bundle_name)
            if doi is not None:
                fields["doi"] = doi
        if "isbn" not in fields:
            isbn = _isbn_from_bundle(bundle_name)
            if isbn is not None:
                fields["isbn"] = isbn

    if pdf_path is not None:
        pdf = extract_pdf_local(Path(pdf_path))
        warnings.extend(pdf.get("warnings", []))
        for key, value in pdf.get("fields", {}).items():
            if key not in fields:
                fields[key] = value
        raw_pdf = pdf.get("raw_pdf") or {}
        if raw_pdf:
            sources["pdf"] = raw_pdf

    if collection is None:
        if fields.get("doi"):
            collection = "DOI"
        elif fields.get("isbn"):
            collection = "ISBN"
        else:
            collection = "SelfHosted"

    required = spec.required_for(collection)
    bibliography = [name for name in required if name not in {"stage", "captured", "tags"}]

    needs_lookup = any(_absent(fields, name) for name in bibliography)
    if needs_lookup and not local_only:
        if collection == "DOI" and fields.get("doi"):
            doi = str(fields["doi"])
            result = fetch_crossref(doi)
            if result is None:
                warnings.append(f"Crossref lookup found no record for DOI {doi}")
            else:
                _fill_absent(fields, result)
                raw = result.get("raw")
                if isinstance(raw, Mapping):
                    sources["crossref"] = dict(raw)
        elif collection == "ISBN" and fields.get("isbn"):
            isbn = str(fields["isbn"])
            result = fetch_openlibrary(isbn)
            if result is None:
                warnings.append(f"OpenLibrary lookup found no record for ISBN {isbn}")
            else:
                _fill_absent(fields, result)
                raw = result.get("raw")
                if isinstance(raw, Mapping):
                    sources["openlibrary"] = dict(raw)

    if "stage" not in fields:
        fields["stage"] = "library"
    if "captured" not in fields:
        fields["captured"] = dt.datetime.now(dt.timezone.utc).date().isoformat()
    if "tags" not in fields:
        fields["tags"] = []

    missing = [name for name in required if _absent(fields, name)]
    return {
        "collection": collection,
        "fields": fields,
        "sources": sources,
        "missing": missing,
        "ok": not missing,
        "local_only": local_only,
        "warnings": warnings,
    }
