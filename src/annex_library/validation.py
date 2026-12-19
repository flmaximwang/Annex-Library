"""Validation shared by archive checks and catalog writes."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

from .catalog import (
    COLLECTIONS,
    METADATA_NAME,
    NOTE_SUFFIX,
    SUMMARY_NAME,
    Scanner,
    bundle_depth_for,
    catalog_snapshot,
)
from .normalize import clean_tag, normalize_tag, validate_tag_syntax
from .spec import DEFAULT_CONFIG, CatalogSpec, load_spec, parse_spec

DEFAULT_SPEC = parse_spec(DEFAULT_CONFIG, source="default")

DOI = re.compile(r"10\.\d{4,}/[^\s/]+(?:/[^\s/]+)*\Z", re.I)
ISBN_NAME = re.compile(r"ISBN-([0-9]+(?:-[0-9]+)*(?:-[Xx]|[Xx])?)\Z")
ISBN_PREFIX = re.compile(r"ISBN-([0-9]+(?:-[0-9]+)*[Xx]?)")

BOOK_OPTIONAL_STRINGS = {
    "publisher",
    "edition",
    "language",
    "series",
    "series_number",
    "volume",
    "number_of_volumes",
    "place",
    "pages",
    "short_title",
}

_LIST_FIELDS = frozenset({"tags", "authors"})
_OBJECT_FIELDS = frozenset({"sources"})
_SCALAR_FIELDS = (
    frozenset(
        {
            "title",
            "source",
            "url",
            "stage",
            "doi",
            "isbn",
            "id",
            "video_id",
            "journal",
            "work_id",
            "version_type",
            "legacy_path",
            "pmid",
            "pmcid",
            "arxiv_id",
            "published",
            "captured",
            "author",
        }
    )
    | BOOK_OPTIONAL_STRINGS
)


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


def issue(path: str, rule: str, message: str, repair: str, *, severity: str = "error") -> dict:
    return {"path": path, "rule": rule, "severity": severity, "message": message, "repair": repair}


def validate_metadata(
    bundle_rel: str,
    collection: str,
    fields: dict,
    *,
    spec: CatalogSpec | None = None,
    metadata_path: str | None = None,
) -> list[dict]:
    """Validate one bundle's ``metadata.json`` object against ``spec``."""
    problems: list[dict] = []
    spec = spec or DEFAULT_SPEC
    target = metadata_path or f"{bundle_rel}/{METADATA_NAME}"

    def report(rule: str, message: str, fix: str, *, severity: str = "error") -> None:
        problems.append(issue(target, rule, message, fix, severity=severity))

    col_spec = spec.collection(collection)
    if col_spec is None:
        return problems

    required = set(col_spec.required)
    optional_url = "url" not in required

    parts = bundle_rel.split("/", 1)
    actual_sub = parts[1] if len(parts) > 1 else ""
    if not col_spec.bundle_matches(actual_sub, fields):
        report(
            "bundle.name",
            f"Bundle path {bundle_rel!r} does not match template '{collection}/{col_spec.bundle.raw}'",
            f"Align the bundle directory with {collection}/{col_spec.bundle.raw}.",
        )

    for key in sorted(required - fields.keys()):
        report(
            f"metadata.required.{key}",
            f"Missing {key}",
            f"Set {key} in {METADATA_NAME}.",
        )

    scalar_keys = (_SCALAR_FIELDS | set(col_spec.formats) | (required - _LIST_FIELDS - _OBJECT_FIELDS)) & fields.keys()
    for key in sorted(scalar_keys):
        if key in _LIST_FIELDS or key in _OBJECT_FIELDS:
            continue
        value = fields[key]
        if optional_url and key == "url" and value == "":
            continue
        if not isinstance(value, str) or not value.strip():
            report(
                f"metadata.type.{key}",
                f"{key} must be a nonempty string",
                f"Specify {key} as a JSON string in {METADATA_NAME}.",
            )

    for key in ("tags", "authors"):
        if key not in fields:
            continue
        values = fields[key]
        if (
            not isinstance(values, list)
            or not all(isinstance(item, str) and item.strip() for item in values)
            or (key == "authors" and not values)
        ):
            report(
                f"metadata.type.{key}",
                f"{key} must be a list of nonempty strings",
                f"Write {key} as a JSON array of strings in {METADATA_NAME}.",
            )

    if "tags" in fields and isinstance(fields["tags"], list):
        seen_tags: set[str] = set()
        for item in fields["tags"]:
            # Blank and non-string items are already reported as metadata.type.tags.
            if not isinstance(item, str) or not item.strip():
                continue
            reason = validate_tag_syntax(item)
            if reason is not None:
                report(
                    "metadata.tags.invalid",
                    f"Invalid tag {item!r}: {reason}",
                    f"Use hierarchical tags like 'Projects/4N课题' in {METADATA_NAME}.",
                )
                continue
            canonical = clean_tag(item)
            if item != canonical:
                report(
                    "metadata.tags.noncanonical",
                    f"Tag {item!r} is not canonical; use {canonical!r}",
                    f"Remove extra whitespace around or inside tag segments in {METADATA_NAME}.",
                    severity="warning",
                )
            key = normalize_tag(item)
            if key in seen_tags:
                report(
                    "metadata.tags.duplicate",
                    f"Duplicate tag {item!r} (normalised {key!r})",
                    f"Keep one copy of each tag in {METADATA_NAME}.",
                    severity="warning",
                )
            else:
                seen_tags.add(key)

    if "sources" in fields and not isinstance(fields["sources"], dict):
        report(
            "metadata.type.sources",
            "sources must be a JSON object",
            f"Write sources as a JSON object in {METADATA_NAME}.",
        )

    for field_name, rule in sorted(col_spec.formats.items()):
        if field_name not in fields:
            continue
        reason = rule.validate(fields[field_name])
        if reason is not None:
            report(
                f"metadata.format.{field_name}",
                reason,
                f"Set {field_name} in {METADATA_NAME} to match {rule.to_json()!r}.",
            )

    if collection == "ISBN" and isinstance(fields.get("isbn"), str):
        if not isbn_checksum_valid(fields["isbn"]):
            report(
                "isbn.checksum",
                f"Invalid ISBN-10 or ISBN-13 check digit: {fields['isbn']!r}",
                "Verify the ISBN check digit and update metadata.json.",
            )

    return problems


def check_catalog(root: Path, spec: CatalogSpec | None = None) -> tuple[set[str], list[dict]]:
    spec = spec or load_spec(root)
    files, _ = catalog_snapshot(root, spec=spec)
    scanner = Scanner(root, spec=spec)
    scan = scanner.scan(files)
    problems: list[dict] = []

    disabled: set[tuple[str, str]] = set()
    for path in sorted(files):
        collection = path.split("/", 1)[0]
        if collection not in COLLECTIONS or spec.enabled(collection):
            continue
        if collection == "DOI" and path.endswith(NOTE_SUFFIX):
            continue
        depth = bundle_depth_for(collection, spec) or 1
        parts = path.split("/")
        bundle = "/".join(parts[: 1 + depth]) if len(parts) >= 1 + depth else path
        key = (collection, bundle)
        if key not in disabled:
            disabled.add(key)
            problems.append(
                issue(
                    bundle,
                    "collection.disabled",
                    f"Collection {collection} is not enabled by config.json",
                    f"Add collections.{collection} to config.json, or move the entry out of the checkout.",
                    severity="warning",
                )
            )

    if spec.enabled("ISBN"):
        isbn_groups: dict[str, set[str]] = defaultdict(set)
        for path in files:
            if not path.startswith("ISBN/"):
                continue
            parts = path.split("/")
            if len(parts) < 2:
                continue
            bundle = f"ISBN/{parts[1]}"
            prefix = ISBN_PREFIX.match(parts[1])
            if prefix:
                isbn_groups[prefix[1].replace("-", "").upper()].add(bundle)
        for peers in isbn_groups.values():
            if len(peers) > 1:
                bundle_names = sorted(peers)
                canonical = min((ISBN_PREFIX.match(p.split("/")[1])[0] for p in bundle_names), key=len)
                for bundle in bundle_names:
                    problems.append(
                        issue(
                            bundle,
                            "isbn.collision",
                            f"Multiple bundles for {canonical}: {', '.join(bundle_names)}",
                            f"Reconcile attachments into one verified {canonical} bundle.",
                            severity="error",
                        )
                    )

    by_identifier: dict[tuple[str, str], list[str]] = defaultdict(list)
    for entry in scan.entries:
        if not spec.enabled(entry.collection):
            continue
        meta_path = f"{entry.bundle}/{METADATA_NAME}"
        raw_text, read_error = scanner._read(meta_path)
        if read_error:
            problems.append(
                issue(
                    meta_path,
                    "metadata.json",
                    read_error,
                    f"Ensure {meta_path} is a readable UTF-8 file.",
                    severity="error",
                )
            )
            continue
        try:
            loaded = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            problems.append(
                issue(
                    meta_path,
                    "metadata.json",
                    f"invalid JSON: {exc.msg}",
                    f"Repair the JSON syntax in {meta_path}.",
                    severity="error",
                )
            )
            continue
        if not isinstance(loaded, dict):
            problems.append(
                issue(
                    meta_path,
                    "metadata.json",
                    f"{METADATA_NAME} must be a JSON object",
                    f"Store a JSON object in {meta_path}.",
                    severity="error",
                )
            )
            continue

        problems.extend(
            validate_metadata(
                entry.bundle,
                entry.collection,
                loaded,
                spec=spec,
                metadata_path=meta_path,
            )
        )

        if entry.record_path:
            _, summary_err = scanner._read(entry.record_path)
            if summary_err:
                problems.append(
                    issue(
                        entry.record_path,
                        "summary.md",
                        summary_err,
                        f"Ensure {SUMMARY_NAME} is a readable UTF-8 Markdown file.",
                        severity="error",
                    )
                )

        col_spec = spec.collection(entry.collection)
        try:
            canonical_id = col_spec.render_entry_id(loaded) if col_spec is not None else entry.entry_id
        except ValueError:
            canonical_id = entry.entry_id
        if canonical_id:
            by_identifier[entry.collection, canonical_id.casefold() if entry.collection == "DOI" else canonical_id].append(
                entry.bundle
            )

    for (collection, identifier), bundles in by_identifier.items():
        if len(bundles) > 1:
            for bundle in bundles:
                problems.append(
                    issue(
                        f"{bundle}/{METADATA_NAME}",
                        "identifier.collision",
                        f"{collection} identifier {identifier} is shared by {', '.join(bundles)}",
                        "Verify which bundles belong together and reconcile the identifier.",
                        severity="error",
                    )
                )

    for diagnostic in scan.diagnostics:
        collection = diagnostic["path"].split("/")[0]
        if not spec.enabled(collection):
            continue
        problems.append(
            issue(
                diagnostic["path"],
                "bundle.layout",
                diagnostic["message"],
                "Ensure every bundle contains a valid metadata.json and summary.md matching config.json.",
                severity=diagnostic["severity"],
            )
        )

    problems.sort(key=lambda item: (item["path"], item["rule"], item["message"]))
    return set(files), problems
