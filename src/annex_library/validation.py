"""Validation shared by archive checks and catalog writes."""

from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict
from pathlib import Path

from .catalog import MISC_ID_RE, VIDEO_COLLECTIONS, Scanner, catalog_snapshot, split_frontmatter
from .normalize import parse_iso_date
from .spec import DEFAULT_CONFIG, FORMATS, CatalogSpec, load_spec, parse_spec

DEFAULT_SPEC = parse_spec(DEFAULT_CONFIG, source="default")

# Kept for ``writes`` (save paths) until the write path is config-driven too.
DOI = re.compile(r"10\.\d{4,}/[^\s/]+(?:/[^\s/]+)*\Z", re.I)
ISBN_NAME = re.compile(r"ISBN-([0-9]+(?:-[0-9]+)*(?:-[Xx]|[Xx])?)\Z")
ISBN_PREFIX = re.compile(r"ISBN-([0-9]+(?:-[0-9]+)*[Xx]?)")
VIDEO_NAME = re.compile(r".+_(\d{4}-\d{2}-\d{2})_.+\Z")

#: Rule names for a bundle name that matches no configured pattern, or whose
#: captured identifier fails its format. The collection-specific names keep
#: diagnostics stable for the seven built-in collections.
_NAME_RULES = {
    "DOI": "doi.name",
    "ISBN": "isbn.name",
    "Misc": "misc.name",
    "SelfHosted": "selfhosted.name",
    **{collection: "video.bundle" for collection in VIDEO_COLLECTIONS},
}
_NAME_RULE_NAMES = frozenset(_NAME_RULES.values()) | {"bundle.name"}

#: Rule names for a frontmatter field that disagrees with the bundle.
_FIELD_RULES = {
    "DOI": "doi.bundle",
    "ISBN": "isbn.bundle",
    "Misc": "misc.id",
    "SelfHosted": "selfhosted.id",
    **{collection: "video.id" for collection in VIDEO_COLLECTIONS},
}

_FIELD_PROBLEMS = {
    "DOI": (
        "DOI differs from the bundle identifier or is invalid",
        "Use the DOI encoded in the bundle name.",
    ),
    "ISBN": (
        "isbn differs from the bundle identifier",
        "Use the ISBN encoded in the bundle name.",
    ),
    "Misc": (
        "Misc id must equal its UTC timestamp directory",
        "Preserve the timestamp directory and set id to its name.",
    ),
    "SelfHosted": (
        "SelfHosted id must equal its bundle directory",
        "Preserve the server-assigned timestamp directory.",
    ),
    **{
        collection: (
            "Video id differs from the platform directory",
            "Use the platform identifier encoded in the path.",
        )
        for collection in VIDEO_COLLECTIONS
    },
}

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


def isbn_digits(value: str) -> str:
    """Return the ISBN digits with hyphens removed and ``X`` upper-cased."""
    return re.sub(r"\s+", "", value.replace("-", "")).upper()


def isbn_checksum_valid(value: str) -> bool:
    """Verify an ISBN-10 or ISBN-13 check digit (hyphens allowed)."""
    digits = isbn_digits(value)
    if len(digits) == 10:
        if not digits[:9].isdigit() or digits[9] not in "0123456789X":
            return False
        total = sum((10 - position) * (10 if char == "X" else int(char))
                    for position, char in enumerate(digits))
        return total % 11 == 0
    if len(digits) == 13:
        if not digits.isdigit():
            return False
        total = sum((1 if position % 2 == 0 else 3) * int(char)
                    for position, char in enumerate(digits))
        return total % 10 == 0
    return False


def canonical_isbn(value: object) -> str | None:
    """Normalise a caller-supplied ISBN or return ``None`` when it is invalid.

    Whitespace is dropped, a trailing ``x`` becomes ``X`` and a redundant
    ``ISBN`` label is removed; the caller's hyphens are preserved.
    """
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


def _labels(collection: str, spec: CatalogSpec) -> list[str]:
    """Human-readable bundle patterns configured for one collection."""
    rules = spec.collection(collection)
    if rules is None:
        return ["<none>"]
    return [rule.label or rule.pattern.pattern for rule in rules.bundles]


def validate_metadata(
    path: str,
    collection: str,
    fields: dict,
    *,
    writing: bool = False,
    spec: CatalogSpec | None = None,
) -> list[dict]:
    """Validate a record's own fields against the configured catalog rules.

    Legacy records may omit write-only fields; the same rules become errors
    when ``writing`` is set, so ``save`` and ``edit`` refuse what ``check``
    only warns about.
    """
    problems = []
    spec = spec or DEFAULT_SPEC

    def report(rule: str, message: str, fix: str) -> None:
        problems.append(issue(path, rule, message, fix, severity="error" if writing else "warning"))

    if not spec.enabled(collection):
        return problems

    parts = path.split("/")
    bundle = parts[1] if len(parts) > 1 else ""
    required = set(spec.required_for(collection, bundle))
    optional_url = "url" not in required
    rule = spec.match(collection, bundle)
    if rule is None:
        report(
            _NAME_RULES.get(collection, "bundle.name"),
            "Bundle name does not match any configured rule",
            "Use one of the configured bundle patterns: " + ", ".join(_labels(collection, spec)) + ".",
        )
    else:
        identifier = rule.identifier(bundle)
        reason = (
            FORMATS[rule.format].validate(identifier)
            if identifier is not None
            else "the pattern captures no identifier"
        )
        if reason is not None:
            report(
                _NAME_RULES.get(collection, "bundle.name"),
                f"Bundle identifier is invalid: {reason}",
                "Use one of the configured bundle patterns: " + ", ".join(_labels(collection, spec)) + ".",
            )
        elif collection in {"DOI", "ISBN"}:
            value = fields.get(rule.field) if rule.field else None
            if value is None and rule.field == "doi":
                value = fields.get("DOI")
            if value and not FORMATS[rule.format].matches(value, identifier):
                message, fix = _FIELD_PROBLEMS.get(
                    collection,
                    ("Identifier differs from the bundle", "Use the identifier encoded in the bundle name."),
                )
                report(_FIELD_RULES.get(collection, "bundle.identifier"), message, fix)
    if collection == "Misc":
        value = fields.get("id")
        if "id" in fields and (
            not isinstance(value, str)
            or not MISC_ID_RE.fullmatch(value)
            or value != bundle
        ):
            report("misc.id", "Misc id must equal its UTC timestamp directory", "Preserve the timestamp directory and set id to its name.")
    elif collection == "SelfHosted":
        if "id" in fields and fields["id"] != bundle:
            report("selfhosted.id", "SelfHosted id must equal its bundle directory", "Preserve the server-assigned timestamp directory.")
    elif collection in VIDEO_COLLECTIONS:
        if "video_id" in fields and fields["video_id"] != bundle:
            report("video.id", "Video id differs from the platform directory", "Use the platform identifier encoded in the path.")
    for key in sorted(required - fields.keys()):
        if not writing and (key in {"work_id", "version_type", "video_id", "authors", "title", "isbn"}):
            continue
        if key == "doi" and "DOI" in fields and not writing:
            continue
        report(f"frontmatter.required.{key}", f"Missing {key}", f"Set {key} in the YAML frontmatter.")

    scalar_fields = {"title", "source", "url", "stage", "doi", "DOI", "id", "video_id", "journal", "work_id", "version_type", "legacy_path", "pmid", "arxiv_id", "isbn"} | BOOK_OPTIONAL_STRINGS
    for key in sorted(scalar_fields & fields.keys()):
        value = fields[key]
        if optional_url and key == "url" and value == "":
            continue
        if not isinstance(value, str) or not value.strip():
            report(f"frontmatter.type.{key}", f"{key} must be a nonempty string", f"Specify {key} as a YAML string.")
    for key in ("tags", "authors"):
        if key not in fields:
            continue
        values = fields[key]
        if not isinstance(values, list) or not all(isinstance(item, str) and item.strip() for item in values) or (key == "authors" and not values):
            report(f"frontmatter.type.{key}", f"{key} must be a list of nonempty strings", f"Write {key} as a YAML list.")
    if "stage" in fields and fields["stage"] != "library":
        report("frontmatter.stage", "stage must be library", "Set stage to library.")
    if "captured" in fields:
        value = fields["captured"]
        parsed = parse_iso_date(value)
        if parsed is None or (writing and str(value) != parsed.isoformat()):
            report("frontmatter.captured", "captured must be a YYYY-MM-DD date", "Set captured to the actual capture date.")
    if "published" in fields and writing:
        value = fields["published"]
        partial = collection == "ISBN"
        if value != "unknown" and not _valid_publication(value, partial_dates=partial):
            report(
                "frontmatter.published",
                "published must be an ISO date or zoned timestamp, or unknown"
                if not partial
                else "published must be YYYY, YYYY-MM, an ISO date or zoned timestamp, or unknown",
                "Use the source publication date or the literal unknown.",
            )
    return problems


def _valid_publication(value: object, *, partial_dates: bool = False) -> bool:
    if isinstance(value, dt.datetime):
        return value.utcoffset() is not None
    if isinstance(value, dt.date):
        return True
    if isinstance(value, str):
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                dt.date.fromisoformat(value)
                return True
            if partial_dates and re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", value):
                dt.date.fromisoformat(f"{value}-01")
                return True
            if partial_dates and re.fullmatch(r"\d{4}", value):
                return True
            return "T" in value and dt.datetime.fromisoformat(value).utcoffset() is not None
        except ValueError:
            pass
    return False


def check_catalog(root: Path, spec: CatalogSpec | None = None) -> tuple[set[str], list[dict]]:
    spec = spec or load_spec(root)
    files, _ = catalog_snapshot(root)
    scanner = Scanner(root)
    scan = scanner.scan(files)
    problems = []
    disabled: set[tuple[str, str]] = set()
    isbn_groups = defaultdict(set)
    isbn_bundles = {"/".join(path.split("/")[:2]) for path in files if path.startswith("ISBN/")}
    records = {entry.bundle for entry in scan.entries if entry.record_path}
    if spec.enabled("ISBN"):
        for bundle in sorted(isbn_bundles):
            name = bundle.split("/")[1]
            # Legacy book bundles predate ISBN validation: their directory
            # names stay readable and only warn, so an old checkout is never
            # un-checkable. A glance makes the bundle adopted, hence an error.
            severity = "error" if bundle in records else "warning"
            prefix = ISBN_PREFIX.match(name)
            if prefix:
                isbn_groups[prefix[1].replace("-", "").upper()].add(bundle)
            if bundle in records:
                # validate_metadata reports the record's bundle name; those
                # diagnostics are upgraded to errors below.
                continue
            rule = spec.match("ISBN", name)
            identifier = rule.identifier(name) if rule is not None else None
            reason = (
                FORMATS[rule.format].validate(identifier)
                if rule is not None and identifier is not None
                else "does not match any configured ISBN bundle pattern"
            )
            if reason is not None:
                suggestion = prefix[0] if prefix else "ISBN-<10- or 13-digit ISBN>"
                problems.append(
                    issue(
                        bundle,
                        "isbn.name",
                        "Invalid ISBN directory name, check digit, or suffix",
                        f"Verify the ISBN and reconcile the bundle under {suggestion}.",
                        severity=severity,
                    )
                )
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
                        severity="error" if bundle in records else "warning",
                    )
                )

    by_identifier = defaultdict(list)
    for entry in scan.entries:
        path = entry.record_path
        if not path:
            continue
        if not spec.enabled(entry.collection):
            key = (entry.collection, entry.bundle)
            if key not in disabled:
                disabled.add(key)
                problems.append(
                    issue(
                        entry.bundle,
                        "collection.disabled",
                        f"Collection {entry.collection} is not enabled by config.toml",
                        f"Add [collections.{entry.collection}] to config.toml, or move the entry out of the checkout.",
                        severity="warning",
                    )
                )
            continue
        text, read_error = scanner._read(path)
        fields, _, yaml_error = split_frontmatter(text)
        error = read_error or yaml_error
        if error:
            problems.append(issue(path, "frontmatter.yaml", error, "Repair the delimited YAML mapping."))
        else:
            entry_problems = validate_metadata(path, entry.collection, fields or {}, spec=spec)
            if entry.kind == "misc-legacy":
                entry_problems = [p for p in entry_problems if p["rule"] != "misc.name"]
            for problem in entry_problems:
                if problem["rule"] in _NAME_RULE_NAMES:
                    problem["severity"] = "error"
            problems.extend(entry_problems)
        if entry.collection == "DOI":
            identifier = entry.doi_norm or entry.bundle.split("/")[1].casefold()
        elif entry.collection == "Misc":
            if entry.kind == "misc-legacy":
                problems.append(issue(path, "misc.layout", "Legacy flat Misc record", "Use a timestamp bundle for new entries.", severity="warning"))
            identifier = entry.identifiers.get("id")
        elif entry.collection in VIDEO_COLLECTIONS:
            name = entry.bundle.split("/")[-1]
            match = VIDEO_NAME.fullmatch(name)
            if not match or parse_iso_date(match[1]) is None:
                problems.append(issue(path, "video.name", "Video directory lacks author, date or title", "Use <author>_<YYYY-MM-DD>_<title>/summary.md."))
            identifier = entry.identifiers.get("video_id")
        elif entry.collection == "ISBN":
            identifier = entry.identifiers.get("isbn")
        else:
            identifier = entry.identifiers.get("id")
        if identifier:
            by_identifier[entry.collection, identifier].append(path)
    for (collection, identifier), records in by_identifier.items():
        if len(records) > 1:
            for path in records:
                problems.append(issue(path, "identifier.collision", f"{collection} identifier {identifier} is shared by {', '.join(records)}", "Verify which records represent distinct versions and reconcile the identifier."))

    for diagnostic in scan.diagnostics:
        if not spec.enabled(diagnostic["path"].split("/")[0]):
            continue
        if "ambiguous Misc id" in diagnostic["message"] or "glances in one bundle" in diagnostic["message"]:
            continue
        problems.append(issue(diagnostic["path"], "bundle.layout", diagnostic["message"], "Review the archive directory against its collection layout.", severity=diagnostic["severity"]))
    problems.sort(key=lambda item: (item["path"], item["rule"], item["message"]))
    return set(files), problems
