"""Catalog configuration: built-in rules, parsing and identifier formats.

A Library checkout may carry a ``config.toml`` at its root that declares which
catalog collections it accepts and what a valid bundle directory name looks
like. ``docs/CATALOG-CONFIG.md`` is the user-facing contract; this module is
its single implementation:

* :data:`DEFAULT_CONFIG` holds the built-in rules used when the file is absent.
  It describes exactly the same layout as ``config.example.toml``.
* :func:`parse_spec` validates one TOML document strictly. A file that exists
  but is malformed never falls back to the defaults.
* :func:`load_spec` reads ``<root>/config.toml`` when it is present.
* :data:`FORMATS` maps an identifier format name (``doi``, ``isbn``, ...) to
  its validator and its frontmatter comparison rule.

Bundle patterns are matched with :func:`re.fullmatch` against the directory
name inside a collection (``DOI-10.1017_CBO9780511811166``), never the path.
Every pattern must capture a named ``identifier`` group; ``decode`` rewrites
that captured string, replacing the first occurrence of each mapping key,
before format validation.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .catalog import COLLECTIONS
from .normalize import normalize_doi

CONFIG_NAME = "config.toml"

#: The built-in catalog rules, used when a checkout has no ``config.toml``.
#: ``tests/test_spec.py`` asserts that this text and ``config.example.toml``
#: parse to the same collection rules.
DEFAULT_CONFIG = r'''
# Built-in catalog rules for an Annex Library checkout.
#
# These are the defaults the service applies when no config.toml is present.
# config.example.toml is a copy of this file for adoption; keep the two in
# sync. See docs/CATALOG-CONFIG.md for the format reference.

schema = 1

# ---------------------------------------------------------------------------
# Papers
# ---------------------------------------------------------------------------

[collections.DOI]
required = ["title", "source", "url", "published", "captured", "stage", "tags", "authors", "version_type"]

[[collections.DOI.bundles]]
pattern = '^DOI-(?P<identifier>10\.\d{4,}_.+)$'
format = "doi"
decode = { "_" = "/" }
field = "doi"
required = ["doi"]
label = "DOI-<DOI with / encoded as _>"

[[collections.DOI.bundles]]
pattern = '^PMID-(?P<identifier>\d+)$'
format = "pmid"
field = "pmid"
required = ["pmid"]
label = "PMID-<digits>"

[[collections.DOI.bundles]]
pattern = '^arXiv-(?P<identifier>[^/\s]+)$'
format = "arxiv"
field = "arxiv_id"
required = ["arxiv_id"]
label = "arXiv-<identifier>"

# ---------------------------------------------------------------------------
# Books
# ---------------------------------------------------------------------------

[collections.ISBN]
required = ["title", "source", "published", "captured", "stage", "tags", "authors"]

[[collections.ISBN.bundles]]
pattern = '^ISBN-(?P<identifier>[0-9]+(?:-[0-9]+)*(?:-[Xx]|[Xx])?)$'
format = "isbn"
field = "isbn"
required = ["isbn"]
label = "ISBN-<10- or 13-digit ISBN>"

# ---------------------------------------------------------------------------
# Misc notes
# ---------------------------------------------------------------------------

[collections.Misc]
required = ["title", "source", "url", "published", "captured", "stage", "tags"]

[[collections.Misc.bundles]]
pattern = '^(?P<identifier>\d{8}T\d{6}\.\d{6}Z)$'
format = "timestamp"
field = "id"
required = ["id"]
label = "YYYYMMDDTHHMMSS.ffffffZ"

# ---------------------------------------------------------------------------
# Self-hosted documents
# ---------------------------------------------------------------------------

[collections.SelfHosted]
required = ["title", "source", "url", "published", "captured", "stage", "tags"]

[[collections.SelfHosted.bundles]]
pattern = '^(?P<identifier>[^/\s]+)$'
format = "segment"
field = "id"
label = "<server-assigned bundle id>"

# ---------------------------------------------------------------------------
# Videos
# ---------------------------------------------------------------------------

[collections.Bilibili]
required = ["title", "source", "url", "published", "captured", "stage", "tags"]

[[collections.Bilibili.bundles]]
pattern = '^(?P<identifier>[^/\s]+)$'
format = "video_id"
field = "video_id"
required = ["video_id"]
label = "<platform video id>"

[collections.YouTube]
required = ["title", "source", "url", "published", "captured", "stage", "tags"]

[[collections.YouTube.bundles]]
pattern = '^(?P<identifier>[^/\s]+)$'
format = "video_id"
field = "video_id"
required = ["video_id"]
label = "<platform video id>"

[collections.Vimeo]
required = ["title", "source", "url", "published", "captured", "stage", "tags"]

[[collections.Vimeo.bundles]]
pattern = '^(?P<identifier>[^/\s]+)$'
format = "video_id"
field = "video_id"
required = ["video_id"]
label = "<platform video id>"
'''


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class SpecError(ValueError):
    """A ``config.toml`` document is unreadable, malformed, or invalid.

    ``message`` carries the key path for semantic errors (for example
    ``collections.DOI.bundles[0].format: unknown format 'nope'``); ``path`` and
    ``line`` are filled in when the caller knows them, so ``str(exc)`` reads
    ``config.toml:12: ...`` or ``config.toml: ...``.
    """

    def __init__(
        self,
        message: str,
        *,
        path: Path | None = None,
        line: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.path = path
        self.line = line

    def __str__(self) -> str:
        if self.path is None:
            return self.message
        if self.line is None:
            return f"{self.path}: {self.message}"
        return f"{self.path}:{self.line}: {self.message}"


# --------------------------------------------------------------------------- #
# Identifier formats
# --------------------------------------------------------------------------- #

# Kept in sync with ``validation.DOI``; duplicated here because validation.py
# imports this module (config-driven checks) and a module-level import would
# be circular.
_DOI_RE = re.compile(r"10\.\d{4,}/[^\s/]+(?:/[^\s/]+)*\Z", re.I)
_PMID_RE = re.compile(r"[0-9]+")
_ARXIV_RE = re.compile(r"[^/\s]+")
# Same shape as catalog.MISC_ID_RE; local so this module stays dependency-free
# of the scanner.
_TIMESTAMP_RE = re.compile(r"^\d{8}T\d{6}\.\d{6}Z$")
_SEGMENT_RE = re.compile(r"[^/\\\x00\s]+")


def _text(value: object) -> str:
    """Coerce a frontmatter value for comparison, treating ``None`` as empty."""
    return "" if value is None else str(value)


def _doi_problem(identifier: str) -> str | None:
    if not _DOI_RE.fullmatch(normalize_doi(identifier)):
        return "not a DOI (expected 10.<4 or more digits>/<suffix>)"
    return None


def _doi_matches(field_value: object, identifier: str) -> bool:
    return (
        normalize_doi(_text(field_value)).replace("/", "_").casefold()
        == identifier.replace("/", "_").casefold()
    )


def _pmid_problem(identifier: str) -> str | None:
    if not _PMID_RE.fullmatch(identifier):
        return "not a PMID (digits only)"
    return None


def _arxiv_problem(identifier: str) -> str | None:
    if not _ARXIV_RE.fullmatch(identifier):
        return "not an arXiv id (no '/' or whitespace)"
    return None


def _isbn_problem(identifier: str) -> str | None:
    # Function-local import: validation.py will import spec.py, and a
    # module-level import here would close the cycle.
    from .validation import canonical_isbn

    if canonical_isbn(identifier) is None:
        return "not a valid ISBN-10 or ISBN-13 (check digit included)"
    return None


def _isbn_matches(field_value: object, identifier: str) -> bool:
    from .validation import isbn_digits

    return isbn_digits(_text(field_value)) == isbn_digits(identifier)


def _timestamp_problem(identifier: str) -> str | None:
    if not _TIMESTAMP_RE.fullmatch(identifier):
        return "not a UTC timestamp (YYYYMMDDTHHMMSS.ffffffZ)"
    return None


def _segment_problem(identifier: str) -> str | None:
    if not _SEGMENT_RE.fullmatch(identifier):
        return "must be a single path segment without '/', '\\', NUL or whitespace"
    return None


def _video_id_problem(identifier: str) -> str | None:
    if not _SEGMENT_RE.fullmatch(identifier):
        return "not a platform video id (no '/', '\\', NUL or whitespace)"
    return None


def _exact_matches(field_value: object, identifier: str) -> bool:
    return _text(field_value) == identifier


def _casefold_matches(field_value: object, identifier: str) -> bool:
    return _text(field_value).casefold() == identifier.casefold()


@dataclass(frozen=True)
class Format:
    """One registered identifier format.

    ``validate`` returns a human-readable reason why an identifier is invalid
    (``None`` means it is well-formed); ``matches`` answers whether a
    frontmatter value agrees with an identifier as documented.
    """

    name: str
    check: Callable[[str], str | None]
    compare: Callable[[object, str], bool]

    def validate(self, identifier: str) -> str | None:
        """Return why ``identifier`` is invalid, or ``None`` when it is valid."""
        if not isinstance(identifier, str):
            return "identifier must be a string"
        return self.check(identifier)

    def matches(self, field_value: object, identifier: str) -> bool:
        """Return whether ``field_value`` agrees with ``identifier``."""
        return self.compare(field_value, identifier)


#: Every format a bundle rule may name, keyed by its TOML ``format`` value.
FORMATS: dict[str, Format] = {
    "doi": Format("doi", _doi_problem, _doi_matches),
    "pmid": Format("pmid", _pmid_problem, _exact_matches),
    "arxiv": Format("arxiv", _arxiv_problem, _casefold_matches),
    "isbn": Format("isbn", _isbn_problem, _isbn_matches),
    "timestamp": Format("timestamp", _timestamp_problem, _exact_matches),
    "video_id": Format("video_id", _video_id_problem, _exact_matches),
    "segment": Format("segment", _segment_problem, _exact_matches),
}


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


def _unique(fields: tuple[str, ...]) -> tuple[str, ...]:
    """Return ``fields`` without duplicate names, preserving first-seen order."""
    return tuple(dict.fromkeys(fields))


def _decode(identifier: str, mappings: tuple[tuple[str, str], ...]) -> str:
    """Apply each decode mapping to its first occurrence in the identifier."""
    for old, new in mappings:
        identifier = identifier.replace(old, new, 1)
    return identifier


@dataclass(frozen=True)
class BundleRule:
    """One accepted bundle-directory name pattern and its identifier rules."""

    pattern: re.Pattern[str]
    format: str
    field: str | None = None
    required: tuple[str, ...] = ()
    decode: tuple[tuple[str, str], ...] = ()
    label: str | None = None

    def identifier(self, name: str) -> str | None:
        """Return the decoded identifier for ``name`` or ``None`` when unmatched."""
        match = self.pattern.fullmatch(name)
        if match is None:
            return None
        captured = match.group("identifier")
        if captured is None:
            return None
        return _decode(captured, self.decode)


@dataclass(frozen=True)
class CollectionSpec:
    """The rules of one enabled collection."""

    name: str
    bundles: tuple[BundleRule, ...]
    required: tuple[str, ...] = ()

    def match(self, bundle_name: str) -> BundleRule | None:
        """Return the first bundle rule whose pattern fullmatches ``bundle_name``."""
        for rule in self.bundles:
            if rule.pattern.fullmatch(bundle_name):
                return rule
        return None

    def required_for(self, bundle_name: str) -> tuple[str, ...]:
        """Return collection- and bundle-required fields for ``bundle_name``."""
        rule = self.match(bundle_name)
        fields = self.required if rule is None else (*self.required, *rule.required)
        return _unique(fields)


@dataclass(frozen=True)
class CatalogSpec:
    """A validated catalog configuration.

    ``source`` is ``"default"`` for the built-in rules and ``"file"`` for a
    parsed ``config.toml``; ``path`` names that file (``None`` for defaults).
    """

    schema: int
    collections: dict[str, CollectionSpec]
    source: str
    path: Path | None = None

    def enabled(self, name: str) -> bool:
        """Return whether the collection is configured (and therefore enabled)."""
        return name in self.collections

    def collection(self, name: str) -> CollectionSpec | None:
        """Return the collection's rules, or ``None`` when it is disabled."""
        return self.collections.get(name)

    def match(self, collection: str, bundle_name: str) -> BundleRule | None:
        """Return the first matching bundle rule in ``collection``, if enabled."""
        rules = self.collections.get(collection)
        return rules.match(bundle_name) if rules is not None else None

    def required_for(self, collection: str, bundle_name: str) -> tuple[str, ...]:
        """Return the required fields for a record, empty if it is disabled."""
        rules = self.collections.get(collection)
        return rules.required_for(bundle_name) if rules is not None else ()

    def describe(self) -> dict:
        """Return a JSON-serialisable description for diagnostics and tools."""
        return {
            "source": self.source,
            "path": str(self.path) if self.path is not None else None,
            "schema": self.schema,
            "collections": {
                name: {
                    "required": list(collection.required),
                    "bundles": [
                        {
                            "pattern": rule.pattern.pattern,
                            "format": rule.format,
                            "field": rule.field,
                            "required": list(rule.required),
                            "label": rule.label,
                        }
                        for rule in collection.bundles
                    ],
                }
                for name, collection in self.collections.items()
            },
        }


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #

_TOP_LEVEL_KEYS = frozenset({"schema", "collections"})
_COLLECTION_KEYS = frozenset({"required", "bundles"})
_BUNDLE_KEYS = frozenset({"pattern", "format", "field", "required", "decode", "label"})


def _toml_error_line(exc: tomllib.TOMLDecodeError) -> int | None:
    line = getattr(exc, "lineno", None)
    if isinstance(line, int) and line > 0:
        return line
    match = re.search(r"\bline (\d+)", str(exc))
    return int(match.group(1)) if match else None


def _toml_error_message(exc: tomllib.TOMLDecodeError) -> str:
    message = getattr(exc, "msg", None)
    text = str(message if message else exc).strip()
    # Python < 3.13 appends "(at line N, column M)" to the message; the line
    # already appears in the SpecError prefix.
    text = re.sub(r"\s*\(at (?:line \d+, column \d+|end of document)\)\s*$", "", text)
    return text or "invalid TOML"


def _load_toml(text: str, path: Path | None) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SpecError(
            f"invalid TOML: {_toml_error_message(exc)}",
            path=path,
            line=_toml_error_line(exc),
        ) from exc


def _unknown_keys(table: dict, allowed: frozenset[str], key: str, path: Path | None) -> None:
    for extra in sorted(set(table) - allowed):
        raise SpecError(f"{key}.{extra}: unknown key", path=path)


def _string_list(value: object, key: str, path: Path | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise SpecError(f"{key}: must be an array of nonempty strings", path=path)
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise SpecError(f"{key}[{index}]: must be a nonempty string", path=path)
        result.append(item)
    return tuple(result)


def _optional_name(value: object, key: str, path: Path | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{key}: must be a nonempty string", path=path)
    return value


def _decode_table(
    value: object, key: str, path: Path | None
) -> tuple[tuple[str, str], ...]:
    if value is None:
        return ()
    if not isinstance(value, dict):
        raise SpecError(f"{key}: must be a table of string keys and string values", path=path)
    pairs: list[tuple[str, str]] = []
    for old, new in value.items():
        if not isinstance(old, str) or not old:
            raise SpecError(f"{key}: mapping keys must be nonempty strings", path=path)
        if not isinstance(new, str):
            raise SpecError(f"{key}.{old}: value must be a string", path=path)
        pairs.append((old, new))
    return tuple(pairs)


def _parse_bundle(entry: object, key: str, path: Path | None) -> BundleRule:
    if not isinstance(entry, dict):
        raise SpecError(f"{key}: must be a table", path=path)
    _unknown_keys(entry, _BUNDLE_KEYS, key, path)

    pattern_text = entry.get("pattern")
    if pattern_text is None:
        raise SpecError(f"{key}.pattern: missing required key", path=path)
    if not isinstance(pattern_text, str):
        raise SpecError(f"{key}.pattern: must be a string", path=path)
    try:
        pattern = re.compile(pattern_text)
    except re.error as exc:
        raise SpecError(f"{key}.pattern: invalid regular expression: {exc}", path=path) from exc
    if "identifier" not in pattern.groupindex:
        raise SpecError(
            f"{key}.pattern: must contain a named group (?P<identifier>...)", path=path
        )

    format_name = entry.get("format")
    if format_name is None:
        raise SpecError(f"{key}.format: missing required key", path=path)
    if not isinstance(format_name, str):
        raise SpecError(f"{key}.format: must be a string", path=path)
    if format_name not in FORMATS:
        raise SpecError(
            f"{key}.format: unknown format {format_name!r}; expected one of "
            + ", ".join(FORMATS),
            path=path,
        )

    return BundleRule(
        pattern=pattern,
        format=format_name,
        field=_optional_name(entry.get("field"), f"{key}.field", path),
        required=_string_list(entry.get("required"), f"{key}.required", path),
        decode=_decode_table(entry.get("decode"), f"{key}.decode", path),
        label=_optional_name(entry.get("label"), f"{key}.label", path),
    )


def _parse_collection(name: str, table: object, path: Path | None) -> CollectionSpec:
    key = f"collections.{name}"
    if not isinstance(table, dict):
        raise SpecError(f"{key}: must be a table", path=path)
    _unknown_keys(table, _COLLECTION_KEYS, key, path)

    required = _string_list(table.get("required"), f"{key}.required", path)
    bundles_value = table.get("bundles")
    if bundles_value is None or (isinstance(bundles_value, list) and not bundles_value):
        raise SpecError(
            f"{key}.bundles: at least one [[collections.{name}.bundles]] table is required",
            path=path,
        )
    if not isinstance(bundles_value, list):
        raise SpecError(f"{key}.bundles: must be an array of tables", path=path)
    bundles = tuple(
        _parse_bundle(entry, f"{key}.bundles[{index}]", path)
        for index, entry in enumerate(bundles_value)
    )
    return CollectionSpec(name=name, bundles=bundles, required=required)


def parse_spec(
    text: str, *, source: str = "file", path: Path | None = None
) -> CatalogSpec:
    """Parse and strictly validate one ``config.toml`` document.

    ``source`` is stored on the result (``"file"`` for a real file,
    ``"default"`` for the built-in text); ``path`` is used for error locations
    and is exposed by :meth:`CatalogSpec.describe`. Raises :class:`SpecError`
    for malformed TOML and for any rule this module does not understand.
    """
    path = Path(path) if path is not None else None
    data = _load_toml(text, path)

    for extra in sorted(set(data) - _TOP_LEVEL_KEYS):
        raise SpecError(f"{extra}: unknown top-level key", path=path)

    if "schema" not in data:
        raise SpecError("schema: missing required key", path=path)
    schema = data["schema"]
    if isinstance(schema, bool) or not isinstance(schema, int):
        raise SpecError("schema: must be the integer 1", path=path)
    if schema != 1:
        raise SpecError(f"schema: unsupported schema {schema}; expected 1", path=path)

    collections_value = data.get("collections", {})
    if not isinstance(collections_value, dict):
        raise SpecError("collections: must be a table", path=path)

    collections: dict[str, CollectionSpec] = {}
    for name, table in collections_value.items():
        if name not in COLLECTIONS:
            raise SpecError(
                f"collections.{name}: unknown collection; expected one of "
                + ", ".join(COLLECTIONS),
                path=path,
            )
        collections[name] = _parse_collection(name, table, path)

    return CatalogSpec(schema=schema, collections=collections, source=source, path=path)


def load_spec(root: Path) -> CatalogSpec:
    """Load ``<root>/config.toml``, or the built-in defaults when it is absent.

    A file that exists but cannot be read, decoded as UTF-8, or parsed raises
    :class:`SpecError`; the defaults are never substituted for a broken file.
    """
    path = Path(root) / CONFIG_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return parse_spec(DEFAULT_CONFIG, source="default", path=None)
    except UnicodeDecodeError as exc:
        raise SpecError(f"invalid UTF-8: {exc}", path=path) from exc
    except OSError as exc:
        raise SpecError(f"cannot read {CONFIG_NAME}: {exc}", path=path) from exc
    return parse_spec(text, source="file", path=path)
