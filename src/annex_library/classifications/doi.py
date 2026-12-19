"""DOI classification handler."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..normalize import normalize_doi
from .base import ClassificationHandler, _absent, _fill_absent

if TYPE_CHECKING:
    from ..spec import CollectionSpec

NOTE_SUFFIX = "-notes.md"
DOI_RE = re.compile(r"10\.\d{4,}/[^\s/]+(?:/[^\s/]+)*\Z", re.I)

_DOI_SEARCH_RE = re.compile(r"10\.\d{4,}/[^\s<>,;\"']+")
_DOI_PREFIX_RE = re.compile(
    r"^(?:https?://(?:dx\.)?doi\.org/|(?:dx\.)?doi\.org/|doi\s*:\s*)", re.I
)
_TRAILING_PUNCTUATION = ".,;:!?'\""
_BUNDLE_DOI_RE = re.compile(r"^(10\.\d{4,})_(.+)$")


def _doi_from_text(value: object) -> str | None:
    """Extract and validate one DOI from free text, preserving suffix case."""
    if not isinstance(value, str):
        return None
    match = _DOI_SEARCH_RE.search(value)
    if match is None:
        return None
    doi = match.group(0)
    doi = _DOI_PREFIX_RE.sub("", doi, count=1).strip()
    doi = doi.rstrip(_TRAILING_PUNCTUATION)
    for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
        while doi.endswith(closing) and doi.count(closing) > doi.count(opening):
            doi = doi[:-1]
    doi = doi.rstrip(_TRAILING_PUNCTUATION)
    return doi if DOI_RE.fullmatch(doi) else None


def doi_from_bundle(bundle_name: str) -> str | None:
    """Recover a DOI from a bundle directory name, matching the extractor."""
    name = bundle_name.strip()
    if name[:4].casefold() != "doi-":
        return None
    rest = name[4:]
    if "/" not in rest:
        match = _BUNDLE_DOI_RE.match(rest)
        if match is not None:
            rest = f"{match.group(1)}/{match.group(2)}"
    return _doi_from_text(rest)


class DoiClassification(ClassificationHandler):
    """DOI archive bundles: notes skip, Crossref completion, case-insensitive reuse."""

    name = "doi"

    def skip_path(self, rel_path: str, col_spec: CollectionSpec) -> bool:
        return rel_path.endswith(NOTE_SUFFIX)

    def extract_bundle_hints(self, bundle_name: str, fields: dict[str, Any]) -> None:
        if "doi" not in fields:
            doi = doi_from_bundle(bundle_name)
            if doi is not None:
                fields["doi"] = doi

    def normalize_save_fields(self, fields: dict[str, Any], col_spec: CollectionSpec) -> None:
        doi = fields.get("doi")
        normalized = normalize_doi(doi) if isinstance(doi, str) else ""
        if not DOI_RE.fullmatch(normalized) or "\\" in normalized or "\x00" in normalized:
            raise ValueError("metadata.doi must be a valid archive DOI")
        fields["doi"] = normalized

    def enrich_metadata(
        self,
        fields: dict[str, Any],
        sources: dict[str, Any],
        warnings: list[str],
        *,
        required: tuple[str, ...],
        local_only: bool,
    ) -> None:
        bibliography = [name for name in required if name not in {"stage", "captured", "tags"}]
        if local_only or not fields.get("doi"):
            return
        if not any(_absent(fields, name) for name in bibliography):
            return
        from ..metadata_extract import fetch_crossref

        doi = str(fields["doi"])
        result = fetch_crossref(doi)
        if result is None:
            warnings.append(f"Crossref lookup found no record for DOI {doi}")
            return
        _fill_absent(fields, result)
        raw = result.get("raw")
        if isinstance(raw, Mapping):
            sources["crossref"] = dict(raw)

    def resolve_bundle(
        self,
        root: Path,
        col_spec: CollectionSpec,
        fields: dict[str, Any],
        *,
        title_slug: str,
        ensure_safe: Callable[[Path, str], Path],
        conflict_error: Callable[..., Exception],
    ) -> str:
        rel_bundle = col_spec.render_bundle(fields, wildcard=title_slug)
        collection_root = root / col_spec.name
        ensure_safe(root, f"{col_spec.name}/placeholder")
        candidates = (
            sorted(
                entry.name
                for entry in collection_root.iterdir()
                if entry.is_dir() and entry.name.casefold() == rel_bundle.casefold()
            )
            if collection_root.is_dir()
            else []
        )
        if len(candidates) > 1:
            raise conflict_error("Multiple archive directories have this DOI")
        if candidates:
            return f"{col_spec.name}/{candidates[0]}"
        # Preserve canonical arXiv casing on first creation.
        if rel_bundle.lower().startswith("doi-10.48550_arxiv."):
            rel_bundle = "DOI-10.48550_arXiv." + rel_bundle[len("doi-10.48550_arxiv.") :]
        return f"{col_spec.name}/{rel_bundle}"
