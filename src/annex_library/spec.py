"""Catalog configuration: built-in rules, ``config.json`` parsing, formats and templates.

A Library checkout may carry a ``config.json`` at its root that declares
project-level field format rules, enabled catalog collections, and each
collection's ``bundle`` / ``entry_id`` templates, ``encode`` mappings,
``required`` metadata fields, and per-collection ``format`` overrides.

``docs/CATALOG-CONFIG.md`` is the user-facing contract; this module is its
single implementation:

* :data:`DEFAULT_CONFIG` holds the built-in JSON rules used when
  ``config.json`` is absent. It matches ``config.example.json``.
* :func:`parse_spec` validates one JSON document strictly. A file that exists
  but is malformed never falls back to the defaults.
* :func:`load_spec` reads ``<root>/config.json`` when it is present.
* :class:`FormatRule` checks scalar field values against regexes or the
  calendar-aware ``YYYY-MM-dd`` token.
* :class:`Template` renders and verifies ``bundle`` and ``entry_id`` patterns.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .catalog import COLLECTIONS

CONFIG_NAME = "config.json"
METADATA_NAME = "metadata.json"
SUMMARY_NAME = "summary.md"

_DATE_TOKEN = "YYYY-MM-dd"
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_BRACE_CHECK_RE = re.compile(r"\{[^}]*\}")

DEFAULT_CONFIG = json.dumps(
    {
        "schema": 1,
        "format": {
            "doi": r"^10\.\d{4,}/[^\s/]+(?:/[^\s/]+)*$",
            "isbn": r"^(?:97[89][- ]?)?(?:\d[- ]?){9}[\dXx]$",
            "video_id": r"^[^/\\\s]+$",
            "stage": r"^library$",
            "published": _DATE_TOKEN,
            "captured": _DATE_TOKEN,
        },
        "collections": {
            "DOI": {
                "bundle": "DOI-{doi}",
                "entry_id": "DOI-{doi}",
                "encode": {"doi": [["/", "_"], [":", "_"], ["<", "_"], [">", "_"]]},
                "required": [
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
                ],
                "format": {
                    "published": [_DATE_TOKEN, r"^\d{4}-(?:0[1-9]|1[0-2])$", r"^\d{4}$", r"^unknown$"],
                },
            },
            "ISBN": {
                "bundle": "ISBN-{isbn}",
                "entry_id": "ISBN-{isbn}",
                "required": [
                    "isbn",
                    "title",
                    "source",
                    "published",
                    "captured",
                    "stage",
                    "tags",
                    "authors",
                ],
                "format": {
                    "published": [_DATE_TOKEN, r"^\d{4}-(?:0[1-9]|1[0-2])$", r"^\d{4}$", r"^unknown$"],
                },
            },
            "Misc": {
                "bundle": "{id}",
                "entry_id": "{id}",
                "required": [
                    "id",
                    "title",
                    "source",
                    "url",
                    "captured",
                    "stage",
                    "tags",
                ],
                "format": {
                    "id": r"^\d{8}T\d{6}\.\d{6}Z$",
                    "published": [
                        _DATE_TOKEN,
                        r"^\d{4}-(?:0[1-9]|1[0-2])(?:\s*~\s*\d{4}-(?:0[1-9]|1[0-2]))?$",
                        r"^\d{4}$",
                        r"^unknown$",
                    ],
                },
            },
            "SelfHosted": {
                "bundle": "{id}",
                "entry_id": "{id}",
                "required": [
                    "id",
                    "title",
                    "source",
                    "url",
                    "published",
                    "captured",
                    "stage",
                    "tags",
                ],
                "format": {
                    "id": r"^[^/\\\s]+$",
                    "published": [_DATE_TOKEN, r"^\d{4}-(?:0[1-9]|1[0-2])$", r"^\d{4}$", r"^unknown$"],
                },
            },
            "Bilibili": {
                "bundle": "{video_id}/{author}_{published}_*",
                "entry_id": "{video_id}",
                "required": [
                    "video_id",
                    "title",
                    "source",
                    "url",
                    "published",
                    "captured",
                    "stage",
                    "tags",
                    "authors",
                ],
                "format": {
                    "published": [
                        _DATE_TOKEN,
                        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})$",
                    ],
                    "captured": [
                        _DATE_TOKEN,
                        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})$",
                    ],
                },
            },
            "YouTube": {
                "bundle": "{video_id}/{author}_{published}_*",
                "entry_id": "{video_id}",
                "required": [
                    "video_id",
                    "title",
                    "source",
                    "url",
                    "published",
                    "captured",
                    "stage",
                    "tags",
                    "authors",
                ],
                "format": {
                    "published": [
                        _DATE_TOKEN,
                        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})$",
                    ],
                    "captured": [
                        _DATE_TOKEN,
                        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})$",
                    ],
                },
            },
            "Vimeo": {
                "bundle": "{video_id}/{author}_{published}_*",
                "entry_id": "{video_id}",
                "encode": {"published": ["unknown", "NA"]},
                "required": [
                    "video_id",
                    "title",
                    "source",
                    "url",
                    "published",
                    "captured",
                    "stage",
                    "tags",
                    "authors",
                ],
                "format": {
                    "published": [
                        _DATE_TOKEN,
                        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})$",
                        r"^unknown$",
                    ],
                },
            },
        },
    },
    ensure_ascii=False,
    indent=2,
) + "\n"


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class SpecError(ValueError):
    """A ``config.json`` document is unreadable, malformed, or invalid."""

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
# Format rules
# --------------------------------------------------------------------------- #


def _valid_iso_date(value: str) -> bool:
    if not _DATE_RE.fullmatch(value):
        return False
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class FormatRule:
    """One field validation rule: regex(es) and/or ``YYYY-MM-dd`` date check."""

    name: str
    patterns: tuple[str, ...]
    compiled: tuple[re.Pattern[str] | None, ...]

    def validate(self, value: object) -> str | None:
        """Return why ``value`` fails this format rule, or ``None`` if valid."""
        if not isinstance(value, str):
            return f"{self.name} must be a string"
        for pattern, regex in zip(self.patterns, self.compiled, strict=True):
            if pattern == _DATE_TOKEN:
                if _valid_iso_date(value):
                    return None
            elif regex is not None and regex.fullmatch(value):
                return None
        if self.patterns == (_DATE_TOKEN,):
            return f"{self.name} must be a valid YYYY-MM-dd date"
        return f"{self.name} does not match configured format ({' | '.join(self.patterns)})"

    def to_json(self) -> str | list[str]:
        if len(self.patterns) == 1:
            return self.patterns[0]
        return list(self.patterns)


def _compile_format_rule(name: str, spec_value: object, key: str, path: Path | None) -> FormatRule:
    if isinstance(spec_value, str):
        raw_patterns = [spec_value]
    elif isinstance(spec_value, list) and spec_value and all(isinstance(p, str) for p in spec_value):
        raw_patterns = list(spec_value)
    else:
        raise SpecError(
            f"{key}: must be a nonempty format string or a nonempty array of format strings",
            path=path,
        )
    patterns: list[str] = []
    compiled: list[re.Pattern[str] | None] = []
    for index, pattern in enumerate(raw_patterns):
        if not pattern:
            item_key = key if isinstance(spec_value, str) else f"{key}[{index}]"
            raise SpecError(f"{item_key}: format pattern must be nonempty", path=path)
        patterns.append(pattern)
        if pattern == _DATE_TOKEN:
            compiled.append(None)
            continue
        try:
            compiled.append(re.compile(pattern))
        except re.error as exc:
            item_key = key if isinstance(spec_value, str) else f"{key}[{index}]"
            raise SpecError(f"{item_key}: invalid regular expression: {exc}", path=path) from exc
    return FormatRule(name=name, patterns=tuple(patterns), compiled=tuple(compiled))


# --------------------------------------------------------------------------- #
# Path / ID templates
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Template:
    """A ``bundle`` or ``entry_id`` template such as ``DOI-{doi}``."""

    raw: str
    segments: tuple[str, ...]
    placeholders: tuple[str, ...]

    @property
    def has_wildcard(self) -> bool:
        return any("*" in seg for seg in self.segments)

    def render(self, values: Mapping[str, str], *, wildcard: str | None = None) -> str:
        """Render the template using pre-encoded placeholder ``values``."""
        rendered_segments: list[str] = []
        for segment in self.segments:
            out = _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], segment)
            if "*" in out:
                if not wildcard:
                    raise ValueError(f"Template {self.raw!r} requires a non-empty wildcard value")
                out = out.replace("*", wildcard, 1)
            if not out or out in {".", ".."} or "/" in out or "\\" in out or "\x00" in out:
                raise ValueError(f"Rendered template segment {out!r} from {self.raw!r} is unsafe")
            rendered_segments.append(out)
        return "/".join(rendered_segments)

    def matches(
        self,
        actual: str,
        values: Mapping[str, str],
        *,
        case_insensitive: bool = False,
    ) -> bool:
        """Return whether ``actual`` conforms to this template for ``values``."""
        if not actual:
            return False
        actual_segments = actual.split("/")
        if len(actual_segments) != len(self.segments):
            return False
        for tmpl_seg, actual_seg in zip(self.segments, actual_segments, strict=True):
            if not actual_seg or actual_seg in {".", ".."}:
                return False
            substituted = _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], tmpl_seg)
            if "*" in substituted:
                prefix, suffix = substituted.split("*", 1)
                if case_insensitive:
                    ok = (
                        actual_seg.casefold().startswith(prefix.casefold())
                        and actual_seg.casefold().endswith(suffix.casefold())
                        and len(actual_seg) > len(prefix) + len(suffix)
                    )
                else:
                    ok = (
                        actual_seg.startswith(prefix)
                        and actual_seg.endswith(suffix)
                        and len(actual_seg) > len(prefix) + len(suffix)
                    )
                if not ok:
                    return False
            else:
                if case_insensitive:
                    if actual_seg.casefold() != substituted.casefold():
                        return False
                elif actual_seg != substituted:
                    return False
        return True


def _parse_template(
    raw: object,
    key: str,
    path: Path | None,
    *,
    allow_slash: bool,
    allow_wildcard: bool,
) -> Template:
    if not isinstance(raw, str) or not raw.strip():
        raise SpecError(f"{key}: must be a nonempty string", path=path)
    if "\\" in raw or "\x00" in raw or raw.startswith("/") or raw.endswith("/"):
        raise SpecError(f"{key}: invalid template path {raw!r}", path=path)
    if not allow_slash and "/" in raw:
        raise SpecError(f"{key}: entry_id must be a single segment without '/'", path=path)
    segments = tuple(raw.split("/"))
    if any(not seg or seg in {".", ".."} for seg in segments):
        raise SpecError(f"{key}: empty or relative path segment in {raw!r}", path=path)
    # Verify balanced braces and valid placeholder identifiers.
    scrubbed = _BRACE_CHECK_RE.sub("", raw)
    if "{" in scrubbed or "}" in scrubbed:
        raise SpecError(f"{key}: unmatched '{{' or '}}' in {raw!r}", path=path)
    for token in _BRACE_CHECK_RE.findall(raw):
        if not _PLACEHOLDER_RE.fullmatch(token):
            raise SpecError(f"{key}: invalid placeholder {token!r} in {raw!r}", path=path)
    for seg in segments:
        if "*" in seg:
            if not allow_wildcard:
                raise SpecError(f"{key}: '*' wildcard is not allowed in {raw!r}", path=path)
            if seg.count("*") > 1:
                raise SpecError(f"{key}: at most one '*' wildcard per segment in {raw!r}", path=path)
    placeholders = tuple(dict.fromkeys(_PLACEHOLDER_RE.findall(raw)))
    return Template(raw=raw, segments=segments, placeholders=placeholders)


# --------------------------------------------------------------------------- #
# Collection & catalog models
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CollectionSpec:
    """Rules for one enabled catalog collection."""

    name: str
    bundle: Template
    entry_id: Template
    encode: dict[str, tuple[tuple[str, str], ...]]
    required: tuple[str, ...]
    formats: dict[str, FormatRule]
    own_formats: dict[str, FormatRule]

    @property
    def id_field(self) -> str | None:
        """Primary metadata identifier field referenced by ``entry_id``."""
        return self.entry_id.placeholders[0] if self.entry_id.placeholders else None

    @property
    def bundle_depth(self) -> int:
        """Number of path segments under ``<Collection>/`` for one bundle."""
        return len(self.bundle.segments)

    def encode_value(self, field: str, value: str) -> str:
        for old, new in self.encode.get(field, ()):
            value = value.replace(old, new)
        return value

    def template_values(self, fields: Mapping[str, object]) -> dict[str, str] | None:
        """Resolve placeholder values for ``bundle`` / ``entry_id`` or return ``None``."""
        needed = set(self.bundle.placeholders) | set(self.entry_id.placeholders)
        values: dict[str, str] = {}
        for field in needed:
            raw: object | None = None
            if field == "author":
                if isinstance(fields.get("author"), str) and str(fields["author"]).strip():
                    raw = str(fields["author"]).strip()
                elif isinstance(fields.get("authors"), list) and fields["authors"]:
                    first = fields["authors"][0]
                    if isinstance(first, str) and first.strip():
                        raw = first.strip()
                if isinstance(raw, str):
                    raw = raw.replace("/", "_")
            elif field == "published":
                val = fields.get("published")
                if isinstance(val, str) and val.strip():
                    text = val.strip()
                    raw = text[:10] if len(text) >= 10 and _DATE_RE.fullmatch(text[:10]) else text
            else:
                val = fields.get(field)
                if isinstance(val, str) and val.strip():
                    raw = val.strip()
            if not isinstance(raw, str) or not raw:
                return None
            values[field] = self.encode_value(field, raw)
        return values

    def render_bundle(self, fields: Mapping[str, object], *, wildcard: str | None = None) -> str:
        values = self.template_values(fields)
        if values is None:
            raise ValueError(f"Missing placeholder metadata for {self.name} bundle template")
        return self.bundle.render(values, wildcard=wildcard)

    def render_entry_id(self, fields: Mapping[str, object]) -> str:
        values = self.template_values(fields)
        if values is None:
            raise ValueError(f"Missing placeholder metadata for {self.name} entry_id template")
        return self.entry_id.render(values)

    def bundle_matches(self, actual_bundle: str, fields: Mapping[str, object]) -> bool:
        """Check whether ``actual_bundle`` (without collection prefix) matches template."""
        values = self.template_values(fields)
        if values is None:
            return False
        case_insensitive = self.name == "DOI"
        return self.bundle.matches(actual_bundle, values, case_insensitive=case_insensitive)

    def validate_field(self, field: str, value: object) -> str | None:
        rule = self.formats.get(field)
        if rule is None:
            return None
        return rule.validate(value)

    def to_json(self) -> dict:
        data: dict[str, object] = {
            "bundle": self.bundle.raw,
            "entry_id": self.entry_id.raw,
        }
        if self.encode:
            data["encode"] = {
                field: list(pairs[0]) if len(pairs) == 1 else [list(pair) for pair in pairs]
                for field, pairs in self.encode.items()
            }
        data["required"] = list(self.required)
        if self.own_formats:
            data["format"] = {name: rule.to_json() for name, rule in self.own_formats.items()}
        return data


@dataclass(frozen=True)
class CatalogSpec:
    """A validated ``config.json`` catalog configuration."""

    schema: int
    formats: dict[str, FormatRule]
    collections: dict[str, CollectionSpec]
    source: str
    path: Path | None = None

    def enabled(self, name: str) -> bool:
        return name in self.collections

    def collection(self, name: str) -> CollectionSpec | None:
        return self.collections.get(name)

    def required_for(self, collection: str) -> tuple[str, ...]:
        spec = self.collections.get(collection)
        return spec.required if spec is not None else ()

    def describe(self) -> dict:
        return {
            "source": self.source,
            "path": str(self.path) if self.path is not None else None,
            "schema": self.schema,
            "format": {name: rule.to_json() for name, rule in self.formats.items()},
            "collections": {name: col.to_json() for name, col in self.collections.items()},
        }


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #

_TOP_LEVEL_KEYS = frozenset({"schema", "format", "collections"})
_COLLECTION_KEYS = frozenset({"bundle", "entry_id", "encode", "required", "format"})


def _unknown_keys(table: dict, allowed: frozenset[str], key: str, path: Path | None) -> None:
    for extra in sorted(set(table) - allowed):
        full = f"{key}.{extra}" if key else extra
        raise SpecError(f"{full}: unknown key", path=path)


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
    return tuple(dict.fromkeys(result))


def _parse_formats(raw: object, key: str, path: Path | None) -> dict[str, FormatRule]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SpecError(f"{key}: must be an object mapping field names to format patterns", path=path)
    rules: dict[str, FormatRule] = {}
    for field_name, spec_value in raw.items():
        if not isinstance(field_name, str) or not field_name.strip():
            raise SpecError(f"{key}: format keys must be nonempty strings", path=path)
        rules[field_name] = _compile_format_rule(field_name, spec_value, f"{key}.{field_name}", path)
    return rules


def _parse_encode(
    raw: object, key: str, path: Path | None
) -> dict[str, tuple[tuple[str, str], ...]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SpecError(f"{key}: must be an object mapping field names to [old, new] pairs", path=path)
    result: dict[str, tuple[tuple[str, str], ...]] = {}
    for field_name, spec_value in raw.items():
        if not isinstance(field_name, str) or not field_name.strip():
            raise SpecError(f"{key}: encode keys must be nonempty strings", path=path)
        f_key = f"{key}.{field_name}"
        if (
            isinstance(spec_value, list)
            and len(spec_value) == 2
            and all(isinstance(part, str) for part in spec_value)
        ):
            pairs = [(spec_value[0], spec_value[1])]
        elif isinstance(spec_value, list) and spec_value and all(
            isinstance(pair, list) and len(pair) == 2 and all(isinstance(part, str) for part in pair)
            for pair in spec_value
        ):
            pairs = [(pair[0], pair[1]) for pair in spec_value]
        else:
            raise SpecError(
                f"{f_key}: must be [old, new] or a nonempty list of [old, new] string pairs",
                path=path,
            )
        for old, _new in pairs:
            if not old:
                raise SpecError(f"{f_key}: replacement source string must be nonempty", path=path)
        result[field_name] = tuple(pairs)
    return result


def _parse_collection(
    name: str,
    table: object,
    global_formats: dict[str, FormatRule],
    path: Path | None,
) -> CollectionSpec:
    key = f"collections.{name}"
    if not isinstance(table, dict):
        raise SpecError(f"{key}: must be an object", path=path)
    _unknown_keys(table, _COLLECTION_KEYS, key, path)

    if "bundle" not in table:
        raise SpecError(f"{key}.bundle: missing required key", path=path)
    bundle = _parse_template(
        table["bundle"], f"{key}.bundle", path, allow_slash=True, allow_wildcard=True
    )

    if "entry_id" not in table:
        raise SpecError(f"{key}.entry_id: missing required key", path=path)
    entry_id = _parse_template(
        table["entry_id"], f"{key}.entry_id", path, allow_slash=False, allow_wildcard=False
    )

    encode = _parse_encode(table.get("encode"), f"{key}.encode", path)
    required = _string_list(table.get("required"), f"{key}.required", path)
    own_formats = _parse_formats(table.get("format"), f"{key}.format", path)
    effective_formats = {**global_formats, **own_formats}
    return CollectionSpec(
        name=name,
        bundle=bundle,
        entry_id=entry_id,
        encode=encode,
        required=required,
        formats=effective_formats,
        own_formats=own_formats,
    )


def parse_spec(
    text: str, *, source: str = "file", path: Path | None = None
) -> CatalogSpec:
    """Parse and strictly validate one ``config.json`` document."""
    path = Path(path) if path is not None else None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SpecError(f"invalid JSON: {exc.msg}", path=path, line=exc.lineno) from exc

    if not isinstance(data, dict):
        raise SpecError("top-level JSON value must be an object", path=path)
    _unknown_keys(data, _TOP_LEVEL_KEYS, "", path)

    if "schema" not in data:
        raise SpecError("schema: missing required key", path=path)
    schema = data["schema"]
    if isinstance(schema, bool) or not isinstance(schema, int):
        raise SpecError("schema: must be the integer 1", path=path)
    if schema != 1:
        raise SpecError(f"schema: unsupported schema {schema}; expected 1", path=path)

    formats = _parse_formats(data.get("format"), "format", path)

    collections_value = data.get("collections", {})
    if not isinstance(collections_value, dict):
        raise SpecError("collections: must be an object", path=path)

    collections: dict[str, CollectionSpec] = {}
    for name, table in collections_value.items():
        if name not in COLLECTIONS:
            raise SpecError(
                f"collections.{name}: unknown collection; expected one of "
                + ", ".join(COLLECTIONS),
                path=path,
            )
        collections[name] = _parse_collection(name, table, formats, path)

    return CatalogSpec(
        schema=schema,
        formats=formats,
        collections=collections,
        source=source,
        path=path,
    )


def load_spec(root: Path) -> CatalogSpec:
    """Load ``<root>/config.json``, or the built-in defaults when it is absent.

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
