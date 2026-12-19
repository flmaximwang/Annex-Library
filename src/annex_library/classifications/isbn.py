"""ISBN classification handler."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .base import ClassificationHandler, _absent, _fill_absent, _issue

if TYPE_CHECKING:
    from ..spec import CollectionSpec

ISBN_NAME = re.compile(r"ISBN-([0-9]+(?:-[0-9]+)*(?:-[Xx]|[Xx])?)\Z")
ISBN_PREFIX = re.compile(r"ISBN-([0-9]+(?:-[0-9]+)*[Xx]?)")


def isbn_digits(value: str) -> str:
    """Return the ISBN digits with hyphens removed and ``X`` upper-cased."""
    return re.sub(r"\s+", "", value.replace("-", "")).upper()


def isbn_checksum_valid(value: str) -> bool:
    """Verify an ISBN-10 or ISBN-13 check digit (hyphens allowed)."""
    digits = isbn_digits(value)
    if len(digits) == 10:
        if not digits[:9].isdigit() or digits[9] not in "0123456789X":
            return False
        total = sum(
            (10 - position) * (10 if char == "X" else int(char))
            for position, char in enumerate(digits)
        )
        return total % 11 == 0
    if len(digits) == 13:
        if not digits.isdigit():
            return False
        total = sum(
            (1 if position % 2 == 0 else 3) * int(char)
            for position, char in enumerate(digits)
        )
        return total % 10 == 0
    return False


def canonical_isbn(value: object) -> str | None:
    """Normalise a caller-supplied ISBN or return ``None`` when it is invalid."""
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", "", value)
    if text[:4].casefold() == "isbn":
        text = text[4:].lstrip(":-")
    text = text.upper()
    if not re.fullmatch(r"[0-9]+(?:-[0-9]+)*[X]?", text):
        return None
    return text if isbn_checksum_valid(text) else None


def isbn_from_bundle(bundle_name: str) -> str | None:
    """Recover an ISBN from a bundle directory name, matching the extractor."""
    name = bundle_name.strip()
    if name[:5].casefold() != "isbn-":
        return None
    stripped = name[5:].strip()
    if not stripped:
        return None
    # Bundle names are caller-supplied labels, so keep the stripped value when
    # the checksum is not valid instead of silently dropping the identifier.
    return canonical_isbn(stripped) or stripped


class IsbnClassification(ClassificationHandler):
    """ISBN archive bundles: canonical ISBNs, OpenLibrary completion, collisions."""

    name = "isbn"

    def extract_bundle_hints(self, bundle_name: str, fields: dict[str, Any]) -> None:
        if "isbn" not in fields:
            isbn = isbn_from_bundle(bundle_name)
            if isbn is not None:
                fields["isbn"] = isbn

    def normalize_save_fields(self, fields: dict[str, Any], col_spec: CollectionSpec) -> None:
        isbn = canonical_isbn(fields.get("isbn"))
        if isbn is None:
            raise ValueError("metadata.isbn must be a valid ISBN-10 or ISBN-13")
        fields["isbn"] = isbn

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
        if local_only or not fields.get("isbn"):
            return
        if not any(_absent(fields, name) for name in bibliography):
            return
        from ..metadata_extract import fetch_openlibrary

        isbn = str(fields["isbn"])
        result = fetch_openlibrary(isbn)
        if result is None:
            warnings.append(f"OpenLibrary lookup found no record for ISBN {isbn}")
            return
        _fill_absent(fields, result)
        raw = result.get("raw")
        if isinstance(raw, Mapping):
            sources["openlibrary"] = dict(raw)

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
        isbn = fields["isbn"]
        digits = isbn_digits(isbn)
        book_root = root / col_spec.name
        ensure_safe(root, f"{col_spec.name}/placeholder")
        if not book_root.is_dir():
            return f"{col_spec.name}/ISBN-{isbn}"
        matches: list[str] = []
        malformed: list[str] = []
        for name in sorted(entry.name for entry in book_root.iterdir() if entry.is_dir()):
            if not name.startswith("ISBN-"):
                continue
            candidate = name[5:]
            if isbn_digits(candidate) != digits and not isbn_digits(candidate).startswith(digits):
                continue
            if ISBN_NAME.fullmatch(name):
                matches.append(name)
            else:
                malformed.append(name)
        if len(matches) > 1:
            raise conflict_error(
                f"Multiple archive directories hold this ISBN: {', '.join(matches)}"
            )
        if matches:
            existing_isbn = matches[0].removeprefix("ISBN-")
            if existing_isbn != isbn and isbn_digits(existing_isbn) == isbn_digits(isbn):
                fields["isbn"] = existing_isbn
            return f"{col_spec.name}/{matches[0]}"
        if malformed:
            raise conflict_error(
                "An ISBN directory with an unverified suffix already exists: "
                + ", ".join(malformed)
            )
        return f"{col_spec.name}/ISBN-{isbn}"

    def validate_entry(
        self,
        bundle_rel: str,
        fields: dict[str, Any],
        col_spec: CollectionSpec,
        *,
        metadata_path: str,
    ) -> list[dict]:
        if isinstance(fields.get("isbn"), str) and not isbn_checksum_valid(fields["isbn"]):
            return [
                _issue(
                    metadata_path,
                    "isbn.checksum",
                    f"Invalid ISBN-10 or ISBN-13 check digit: {fields['isbn']!r}",
                    "Verify the ISBN check digit and update metadata.json.",
                )
            ]
        return []

    def check_collection(
        self,
        root: Path,
        files: Mapping[str, str],
        col_spec: CollectionSpec,
    ) -> list[dict]:
        prefix = f"{col_spec.name}/"
        isbn_groups: dict[str, set[str]] = defaultdict(set)
        for path in files:
            if not path.startswith(prefix):
                continue
            parts = path.split("/")
            if len(parts) < 2:
                continue
            bundle = f"{col_spec.name}/{parts[1]}"
            match = ISBN_PREFIX.match(parts[1])
            if match:
                isbn_groups[match[1].replace("-", "").upper()].add(bundle)
        problems: list[dict] = []
        for peers in isbn_groups.values():
            if len(peers) > 1:
                bundle_names = sorted(peers)
                canonical = min(
                    (ISBN_PREFIX.match(bundle.split("/")[1])[0] for bundle in bundle_names),
                    key=len,
                )
                for bundle in bundle_names:
                    problems.append(
                        _issue(
                            bundle,
                            "isbn.collision",
                            f"Multiple bundles for {canonical}: {', '.join(bundle_names)}",
                            f"Reconcile attachments into one verified {canonical} bundle.",
                            severity="error",
                        )
                    )
        return problems
