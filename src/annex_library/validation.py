"""Validation shared by archive checks and catalog writes."""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from .catalog import (
    METADATA_NAME,
    SUMMARY_NAME,
    Scanner,
    catalog_snapshot,
)
from .classifications import get_classification
from .classifications.doi import DOI_RE as DOI
from .classifications.isbn import (
    ISBN_NAME,
    ISBN_PREFIX,
    canonical_isbn,
    isbn_checksum_valid,
    isbn_digits,
)
from .normalize import clean_tag, normalize_tag, validate_tag_syntax
from .spec import CatalogSpec, load_spec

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
_ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_QUOTE_REQUIRED_FIELDS = (
    ("currency", "a 3-letter uppercase ISO 4217 code such as 'CNY' or 'USD'"),
    ("unit_price", "a non-negative finite number"),
    ("spec", "a nonempty string"),
    ("tax_included", "a boolean (true or false)"),
    ("quoted_date", "a valid YYYY-MM-DD ISO date"),
    ("source", "a nonempty string"),
)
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


def issue(path: str, rule: str, message: str, repair: str, *, severity: str = "error") -> dict:
    return {"path": path, "rule": rule, "severity": severity, "message": message, "repair": repair}


def parse_strict_iso_date(value: object) -> date | None:
    """Return ``value`` as a calendar date only when it is exactly ``YYYY-MM-DD``."""
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def effective_as_of(as_of: date | str | None) -> date:
    """Resolve the reference date for date-based checks (today UTC by default)."""
    if as_of is None:
        return datetime.now(timezone.utc).date()
    if isinstance(as_of, datetime):
        return as_of.date()
    if isinstance(as_of, date):
        return as_of
    parsed = parse_strict_iso_date(as_of)
    if parsed is None:
        raise ValueError(f"as_of must be a valid YYYY-MM-DD ISO date, got {as_of!r}")
    return parsed


def _validate_quotes(fields: dict, report, as_of: date) -> None:
    """Validate the optional standard ``quotes`` array and flag expired quotes."""
    if "quotes" in fields:
        quotes = fields["quotes"]
        if not isinstance(quotes, list):
            report(
                "metadata.quotes.invalid",
                "quotes must be a JSON list of quote objects",
                f"Write quotes as a JSON array of quote objects in {METADATA_NAME}.",
            )
        else:
            for index, quote in enumerate(quotes):
                if not isinstance(quote, dict):
                    report(
                        "metadata.quotes.invalid",
                        f"quotes[{index}] must be a JSON object",
                        f"Store quotes[{index}] as a quote object in {METADATA_NAME}.",
                    )
                    continue

                quote_valid = True

                def invalid_quote(field: str, expected: str) -> None:
                    nonlocal quote_valid
                    quote_valid = False
                    if field in quote:
                        detail = f"; got {quote[field]!r}"
                    else:
                        detail = " (missing)"
                    report(
                        "metadata.quotes.invalid",
                        f"quotes[{index}].{field} must be {expected}{detail}",
                        f"Set quotes[{index}].{field} to {expected} in {METADATA_NAME}.",
                    )

                for field, expected in _QUOTE_REQUIRED_FIELDS:
                    value = quote.get(field)
                    if field == "currency":
                        if not isinstance(value, str) or not _CURRENCY_RE.fullmatch(value):
                            invalid_quote(field, expected)
                    elif field == "unit_price":
                        if (
                            isinstance(value, bool)
                            or not isinstance(value, (int, float))
                            or not math.isfinite(value)
                            or value < 0
                        ):
                            invalid_quote(field, expected)
                    elif field == "spec" or field == "source":
                        if not isinstance(value, str) or not value.strip():
                            invalid_quote(field, expected)
                    elif field == "tax_included":
                        if not isinstance(value, bool):
                            invalid_quote(field, expected)
                    elif field == "quoted_date":
                        if parse_strict_iso_date(value) is None:
                            invalid_quote(field, expected)

                quoted_date = parse_strict_iso_date(quote.get("quoted_date"))
                valid_until: date | None = None
                if "valid_until" in quote and quote["valid_until"] is not None:
                    raw_valid_until = quote["valid_until"]
                    valid_until = parse_strict_iso_date(raw_valid_until)
                    if valid_until is None:
                        invalid_quote("valid_until", "a valid YYYY-MM-DD ISO date")
                    elif quoted_date is not None and valid_until < quoted_date:
                        quote_valid = False
                        report(
                            "metadata.quotes.invalid",
                            (
                                f"quotes[{index}].valid_until {raw_valid_until} is before "
                                f"quoted_date {quote['quoted_date']}"
                            ),
                            (
                                f"Set quotes[{index}].valid_until on or after "
                                f"quotes[{index}].quoted_date in {METADATA_NAME}."
                            ),
                        )

                if quote_valid and valid_until is not None and valid_until < as_of:
                    report(
                        "metadata.quotes.expired",
                        (
                            f"quotes[{index}] expired: {quote['spec']} at "
                            f"{quote['unit_price']} {quote['currency']} from {quote['source']} "
                            f"has valid_until {quote['valid_until']}, before as_of {as_of.isoformat()}"
                        ),
                        "Request an updated quote or update valid_until in metadata.json.",
                        severity="warning",
                    )

    if "valid_until" in fields and fields["valid_until"] is not None:
        raw_valid_until = fields["valid_until"]
        parsed_valid_until = parse_strict_iso_date(raw_valid_until)
        if parsed_valid_until is None:
            report(
                "metadata.quotes.invalid",
                f"valid_until must be a valid YYYY-MM-DD ISO date; got {raw_valid_until!r}",
                f"Set valid_until in {METADATA_NAME} to a valid YYYY-MM-DD ISO date.",
            )
        elif parsed_valid_until < as_of:
            report(
                "metadata.quotes.expired",
                (
                    f"Top-level valid_until {raw_valid_until} has expired as of "
                    f"{as_of.isoformat()}"
                ),
                "Request an updated quote or update valid_until in metadata.json.",
                severity="warning",
            )


def _is_finite_number(value: object) -> bool:
    """True for a JSON number (``int``/``float``, never ``bool``) that is finite."""
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def _validate_gps_object(obj: dict, prefix: str, report, *, check_date: bool) -> None:
    """Validate WGS-84 ``lat``/``lon`` (plus ``alt_m`` and optional ``date``) on one object."""

    def label(field: str) -> str:
        return f"{prefix}.{field}" if prefix else field

    has_lat = "lat" in obj and obj["lat"] is not None
    has_lon = "lon" in obj and obj["lon"] is not None
    if has_lat != has_lon:
        report(
            "metadata.gps.invalid",
            f"{label('lat')} and {label('lon')} must both be provided together",
            f"Provide both lat and lon (or neither) on {prefix or 'metadata'} in {METADATA_NAME}.",
        )
    if has_lat:
        lat = obj["lat"]
        if not _is_finite_number(lat) or not -90 <= lat <= 90:
            report(
                "metadata.gps.invalid",
                f"{label('lat')} must be a finite number in [-90, 90]; got {lat!r}",
                f"Set {label('lat')} to a finite number between -90 and 90 in {METADATA_NAME}.",
            )
    if has_lon:
        lon = obj["lon"]
        if not _is_finite_number(lon) or not -180 <= lon <= 180:
            report(
                "metadata.gps.invalid",
                f"{label('lon')} must be a finite number in [-180, 180]; got {lon!r}",
                f"Set {label('lon')} to a finite number between -180 and 180 in {METADATA_NAME}.",
            )
    if (
        (has_lat or has_lon)
        and "alt_m" in obj
        and obj["alt_m"] is not None
        and not _is_finite_number(obj["alt_m"])
    ):
        report(
            "metadata.gps.invalid",
            f"{label('alt_m')} must be a finite number; got {obj['alt_m']!r}",
            f"Set {label('alt_m')} to a finite number in {METADATA_NAME}.",
        )
    if check_date and "date" in obj and obj["date"] is not None:
        if parse_strict_iso_date(obj["date"]) is None:
            report(
                "metadata.date.invalid",
                f"{label('date')} must be a valid YYYY-MM-DD ISO date; got {obj['date']!r}",
                f"Set {label('date')} to a valid YYYY-MM-DD ISO date in {METADATA_NAME}.",
            )


def _validate_gps(fields: dict, col_spec, report) -> None:
    """Validate GPS coordinates and ISO dates generically at any nesting depth."""
    top_level_date = "date" not in col_spec.formats
    if "lat" in fields or "lon" in fields:
        _validate_gps_object(fields, "", report, check_date=top_level_date)

    for key, value in sorted(fields.items()):
        if key == "sources":
            continue
        if isinstance(value, dict):
            if "lat" in value or "lon" in value:
                _validate_gps_object(value, key, report, check_date=True)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if not isinstance(item, dict):
                    continue
                item_prefix = f"{key}[{index}]"
                if "lat" in item or "lon" in item:
                    _validate_gps_object(item, item_prefix, report, check_date=True)
                elif "date" in item and item["date"] is not None:
                    if parse_strict_iso_date(item["date"]) is None:
                        report(
                            "metadata.date.invalid",
                            (
                                f"{item_prefix}.date must be a valid YYYY-MM-DD ISO date; "
                                f"got {item['date']!r}"
                            ),
                            f"Set {item_prefix}.date to a valid YYYY-MM-DD ISO date in {METADATA_NAME}.",
                        )


def validate_metadata(
    bundle_rel: str,
    collection: str,
    fields: dict,
    *,
    spec: CatalogSpec | None = None,
    metadata_path: str | None = None,
    as_of: date | str | None = None,
) -> list[dict]:
    """Validate one bundle's ``metadata.json`` object against ``spec``."""
    problems: list[dict] = []
    if spec is None:
        raise ValueError("spec is required")
    target = metadata_path or f"{bundle_rel}/{METADATA_NAME}"
    effective_date = effective_as_of(as_of)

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

    scalar_keys = (_SCALAR_FIELDS | set(col_spec.formats)) & fields.keys()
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

    custom_required = required - _SCALAR_FIELDS - set(col_spec.formats) - _LIST_FIELDS - _OBJECT_FIELDS
    for key in sorted(custom_required & fields.keys()):
        value = fields[key]
        if value is None or (isinstance(value, str) and not value.strip()):
            report(
                f"metadata.type.{key}",
                f"{key} must be a nonempty value",
                f"Set {key} to a nonempty JSON value in {METADATA_NAME}.",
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

    _validate_quotes(fields, report, effective_date)
    _validate_gps(fields, col_spec, report)

    problems.extend(
        get_classification(col_spec.classification).validate_entry(
            bundle_rel, fields, col_spec, metadata_path=target
        )
    )

    return problems


def check_catalog(
    root: Path,
    spec: CatalogSpec | None = None,
    *,
    as_of: date | str | None = None,
) -> tuple[set[str], list[dict]]:
    spec = spec or load_spec(root)
    effective_date = effective_as_of(as_of)
    files, _ = catalog_snapshot(root, spec=spec)
    scanner = Scanner(root, spec=spec)
    scan = scanner.scan(files)
    problems: list[dict] = []

    for col_spec in spec.collections.values():
        problems.extend(
            get_classification(col_spec.classification).check_collection(root, files, col_spec)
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
                as_of=effective_date,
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
            key = (
                canonical_id.casefold()
                if col_spec is not None and col_spec.case_insensitive
                else canonical_id
            )
            by_identifier[entry.collection, key].append(entry.bundle)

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
