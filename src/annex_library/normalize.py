"""Text normalisation helpers shared by indexing and querying.

Matching rules (documented because they define search behaviour):

* All comparisons are NFKC-normalised and case-insensitive.
* Diacritics are stripped, so ``Höllrigl`` matches ``Hollrigl``.
* Punctuation, hyphens and underscores become spaces for *title* and *name*
   matching, so ``Protein-Heme`` matches ``protein heme``.
* CJK text is left intact: Chinese has no word separators, so title matching
  is substring based rather than token based.
"""

from __future__ import annotations

import datetime as _dt
import re
import unicodedata
from collections.abc import Sequence

_WS_RE = re.compile(r"\s+")
_CJK_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]"
)
_DATE_IN_TEXT_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")

DOI_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "doi.org/",
    "doi:",
)


def strip_diacritics(text: str) -> str:
    """Remove combining marks while preserving the base character."""
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_text(text: str, *, keep_cjk: bool = True) -> str:
    """Return the normalised form used for title / name matching."""
    if text is None:
        return ""
    value = unicodedata.normalize("NFKC", str(text)).casefold()
    value = strip_diacritics(value)
    value = re.sub(r"[^\w\s]+", " ", value, flags=re.UNICODE)
    value = value.replace("_", " ")
    value = _WS_RE.sub(" ", value).strip()
    if keep_cjk:
        return value
    return value


def validate_tag_syntax(tag: object) -> str | None:
    """Return an error message when ``tag`` is not a valid hierarchical tag.

    Valid tags are nonempty strings whose ``/``-separated segments are all
    nonempty, with no backslashes or ASCII control characters. Surrounding or
    internal whitespace is allowed (it is normalised by :func:`clean_tag`).
    """
    if not isinstance(tag, str):
        return "tag must be a string"
    if not tag.strip():
        return "tag must not be empty"
    if "\\" in tag:
        return "tag must not contain a backslash"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in tag):
        return "tag must not contain control characters"
    if tag.startswith("/") or tag.endswith("/"):
        return "tag must not start or end with '/'"
    if any(not segment.strip() for segment in tag.split("/")):
        return "tag must not contain empty segments"
    return None


def clean_tag(tag: str) -> str:
    """Validate a tag and return its display form with canonical spacing."""
    reason = validate_tag_syntax(tag)
    if reason is not None:
        raise ValueError(f"invalid tag {tag!r}: {reason}")
    segments = [_WS_RE.sub(" ", segment).strip() for segment in tag.split("/")]
    return "/".join(segments)


def normalize_tag(tag: str) -> str:
    """Normalise a hierarchical tag for comparison.

    Every ``/``-separated segment is NFKC-normalised, case-folded and stripped
    of extra whitespace; segments are re-joined with ``/``.
    """
    if tag is None:
        return ""
    value = unicodedata.normalize("NFKC", str(tag)).casefold()
    segments = [_WS_RE.sub(" ", segment).strip() for segment in value.split("/")]
    return "/".join(segments)


def clean_tags(values: Sequence[str]) -> list[str]:
    """Clean and deduplicate tags by normalised form, keeping first-seen casing."""
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = clean_tag(value)
        key = normalize_tag(cleaned)
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
    return result


def normalize_doi(value: str | None) -> str:
    """Normalise a DOI for exact comparison (DOIs are case-insensitive)."""
    if not value:
        return ""
    text = unicodedata.normalize("NFKC", str(value)).strip()
    lowered = text.casefold()
    for prefix in DOI_PREFIXES:
        if lowered.startswith(prefix):
            text = text[len(prefix) :]
            lowered = text.casefold()
            break
    text = text.strip().strip(".,;，。；")
    text = _WS_RE.sub("", text)
    return text.casefold()


def parse_iso_date(value: object) -> _dt.date | None:
    """Parse the several date shapes found in Library frontmatter.

    Accepts ``date``/``datetime`` objects produced by YAML for unquoted values,
    ISO strings with or without time and timezone, and takes the leading
    ``YYYY-MM-DD`` of looser values such as ``2026-11-07 1``.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"unknown", "n/a", "none"}:
        return None
    match = _DATE_IN_TEXT_RE.match(text)
    if not match:
        return None
    try:
        return _dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def date_to_iso(value: _dt.date | None) -> str | None:
    return value.isoformat() if value else None


def contains_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def split_query_terms(query: str) -> list[str]:
    """Split a keyword query into AND-ed terms after normalisation.

    CJK runs stay together (they have no separators); Latin text splits on
    whitespace and punctuation.
    """
    normalised = normalize_text(query)
    if not normalised:
        return []
    if contains_cjk(normalised):
        # Keep CJK runs whole, split Latin words, and let each CJK run be a term.
        parts = [
            part
            for part in re.split(r"\s+", normalised)
            if part
        ]
        return parts
    return [part for part in normalised.split(" ") if part]
