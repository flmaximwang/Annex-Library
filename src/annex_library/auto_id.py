"""Auto-ID templates: parsing, validation and generation.

A collection can let the library allocate entry IDs from a template such as
``YYYY-MM-DD``, ``{slug}``, ``{YYYY-MM-DD}-{seq:3}`` or a named preset such as
``uuid7``.  This module owns the template language and the pure renderer; it
depends only on the Python standard library and on no other package module.

Public surface:

* :class:`AutoIdSpec` -- frozen parsed representation of an ``auto_id`` setting.
* :func:`parse_auto_id` -- strict parser for the shorthand/object JSON forms.
* :func:`generate_auto_id` -- render one ID from a spec and metadata fields.
* :func:`has_sequence_token` -- whether rendering needs the existing-ID scan.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import secrets
import string
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

__all__ = ["AutoIdSpec", "parse_auto_id", "generate_auto_id", "has_sequence_token"]

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DIGITS_RE = re.compile(r"^[0-9]+$")
_BARE_ALLOWED_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SLUG_WORDS_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)
_ASCII_WORDS_RE = re.compile(r"[a-z0-9]+")

_ALNUM_CHARS = string.ascii_lowercase + string.digits
_ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)

# Bare presets: exact template names without braces.
_PRESET_NAMES = frozenset(
    {
        "utc_timestamp",
        "iso_timestamp",
        "uuid4",
        "uuid4_hex",
        "uuid7",
        "ulid",
        "unix_ms",
        "unix_s",
        "slug",
    }
)

# Presets whose output is defined in UTC regardless of ``spec.timezone``.
_UTC_ONLY_PRESETS = frozenset(
    {"utc_timestamp", "iso_timestamp", "unix_ms", "unix_s", "uuid7", "ulid"}
)

# Atomic date/time tokens, in the longest-first order used by the bare scanner.
_BARE_TOKEN_ORDER = ("ffffff", "YYYY", "SSS", "YY", "MM", "DD", "dd", "HH", "mm", "ss")
_DATE_ATOM_TOKENS = frozenset(_BARE_TOKEN_ORDER)

# Composite tokens accepted inside braces, expanded to atomic parts + literals.
_COMBINED_DATE_TOKENS: dict[str, tuple[str, ...]] = {
    "YYYY-MM-DD": ("YYYY", "-", "MM", "-", "DD"),
    "YYYY-MM-dd": ("YYYY", "-", "MM", "-", "dd"),
    "YYYYMMDD": ("YYYY", "MM", "DD"),
    "YYYY-MM": ("YYYY", "-", "MM"),
    "HHmmss": ("HH", "mm", "ss"),
}

# Simple (non-parameterised) tokens accepted inside braces.
_SIMPLE_BRACED_TOKENS = frozenset(
    {
        "utc_timestamp",
        "iso_timestamp",
        "unix_ms",
        "unix_s",
        "uuid4",
        "uuid7",
        "ulid",
        "slug",
        "seq",
    }
)

# Parameterised tokens accepted inside braces and their maximum widths.
_PARAM_TOKEN_MAX: dict[str, int] = {
    "uuid4": 32,
    "uuid7": 32,
    "hex": 64,
    "rand": 64,
    "alnum": 64,
    "slug": 120,
    "seq": 12,
}

_HASH_KEYS = frozenset({"template", "field", "allow_explicit", "timezone"})


@dataclass(frozen=True)
class AutoIdSpec:
    """Parsed ``auto_id`` rule for one catalog collection's entry IDs."""

    template: str
    field: str
    allow_explicit: bool = True
    timezone: Literal["utc", "local"] = "utc"

    def to_json(self, *, default_field: str | None = None) -> str | dict[str, object]:
        """Return the shorthand string when the defaults are in effect.

        ``default_field`` is the collection's primary id field.  With no
        ``default_field`` argument, the shorthand is emitted whenever the other
        defaults apply; with one, the object form is emitted when ``field``
        differs from it (the object form is needed to carry that difference).
        """
        if (
            self.allow_explicit is True
            and self.timezone == "utc"
            and (default_field is None or self.field == default_field)
        ):
            return self.template
        return {
            "template": self.template,
            "field": self.field,
            "allow_explicit": self.allow_explicit,
            "timezone": self.timezone,
        }


# --------------------------------------------------------------------------- #
# Template analysis
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Part:
    """One rendered piece of a template."""

    kind: str  # "lit" | "date" | "preset" | "param" | "field" | "seq"
    value: str = ""
    width: int | None = None


def _analyze_template(template: object, key: str) -> tuple[_Part, ...]:
    """Validate ``template`` and return its ordered parts."""
    if not isinstance(template, str) or not template.strip():
        raise ValueError(f"{key}: template must be a nonempty string")
    if "/" in template or "\\" in template or "\x00" in template:
        raise ValueError(f"{key}: template must not contain '/', '\\\\' or NUL: {template!r}")
    if template in {".", ".."}:
        raise ValueError(f"{key}: template must not be '.' or '..'")
    if any(ch.isspace() for ch in template):
        raise ValueError(f"{key}: template must not contain whitespace: {template!r}")

    if "{" in template or "}" in template:
        return _analyze_braced(template, key)
    if template in _PRESET_NAMES:
        return (_Part("preset", template),)
    return _analyze_bare(template, key)


def _analyze_braced(template: str, key: str) -> tuple[_Part, ...]:
    parts: list[_Part] = []
    literal: list[str] = []
    seq_count = 0

    def flush_literal() -> None:
        if literal:
            parts.append(_Part("lit", "".join(literal)))
            literal.clear()

    index = 0
    while index < len(template):
        char = template[index]
        if char == "}":
            raise ValueError(f"{key}: unmatched '}}' in template {template!r}")
        if char == "{":
            flush_literal()
            close = template.find("}", index + 1)
            if close == -1:
                raise ValueError(f"{key}: unmatched '{{' in template {template!r}")
            content = template[index + 1 : close]
            if not content:
                raise ValueError(f"{key}: empty '{{}}' token in template {template!r}")
            if "{" in content:
                raise ValueError(f"{key}: nested braces in template {template!r}")
            token_parts, is_seq = _parse_braced_token(content, key, template)
            if is_seq:
                seq_count += 1
                if seq_count > 1:
                    raise ValueError(
                        f"{key}: at most one '{{seq}}' token is allowed in template {template!r}"
                    )
            parts.extend(token_parts)
            index = close + 1
            continue
        literal.append(char)
        index += 1
    flush_literal()
    if not parts:
        raise ValueError(f"{key}: template must not be empty")
    return tuple(parts)


def _parse_braced_token(content: str, key: str, template: str) -> tuple[list[_Part], bool]:
    if content in _COMBINED_DATE_TOKENS:
        parts: list[_Part] = []
        for piece in _COMBINED_DATE_TOKENS[content]:
            if piece in _DATE_ATOM_TOKENS:
                parts.append(_Part("date", piece))
            else:
                parts.append(_Part("lit", piece))
        return parts, False

    if ":" in content:
        name, _, param = content.partition(":")
        max_width = _PARAM_TOKEN_MAX.get(name)
        if max_width is None or ":" in param:
            raise ValueError(f"{key}: invalid token {{{content}}} in template {template!r}")
        if not _DIGITS_RE.fullmatch(param):
            raise ValueError(
                f"{key}: token {{{content}}} must use a positive integer width in template {template!r}"
            )
        width = int(param)
        if width < 1 or width > max_width:
            raise ValueError(
                f"{key}: token {{{content}}} width must be between 1 and {max_width} "
                f"in template {template!r}"
            )
        if name == "seq":
            return [_Part("seq", name, width)], True
        return [_Part("param", name, width)], False

    if content in _DATE_ATOM_TOKENS:
        return [_Part("date", content)], False
    if content in _SIMPLE_BRACED_TOKENS:
        if content == "seq":
            return [_Part("seq", content, None)], True
        return [_Part("preset", content)], False
    if _IDENT_RE.fullmatch(content):
        return [_Part("field", content)], False
    raise ValueError(f"{key}: invalid token {{{content}}} in template {template!r}")


def _analyze_bare(template: str, key: str) -> tuple[_Part, ...]:
    if not _BARE_ALLOWED_RE.fullmatch(template):
        raise ValueError(
            f"{key}: bare date/time template {template!r} may only use letters, digits, "
            "'-', '_' and '.'"
        )

    parts: list[_Part] = []
    literal: list[str] = []
    token_count = 0

    def flush_literal() -> None:
        if literal:
            parts.append(_Part("lit", "".join(literal)))
            literal.clear()

    index = 0
    while index < len(template):
        matched: str | None = None
        for token in _BARE_TOKEN_ORDER:
            if template.startswith(token, index):
                matched = token
                break
        if matched is not None:
            flush_literal()
            parts.append(_Part("date", matched))
            token_count += 1
            index += len(matched)
            continue
        char = template[index]
        if char in "-_." or char.isdigit() or char in "TZtz":
            literal.append(char)
            index += 1
            continue
        raise ValueError(
            f"{key}: unrecognised token in bare date/time template {template!r} "
            f"near {template[index:]!r}"
        )
    flush_literal()
    if token_count == 0:
        raise ValueError(
            f"{key}: bare template {template!r} must contain at least one date/time token"
        )
    return tuple(parts)


def has_sequence_token(spec: AutoIdSpec) -> bool:
    """Return whether ``spec`` contains a ``{seq}`` / ``{seq:N}`` token."""
    parts = _analyze_template(spec.template, "auto_id")
    return any(part.kind == "seq" for part in parts)


# --------------------------------------------------------------------------- #
# Parsing the config value
# --------------------------------------------------------------------------- #


def _require_identifier(value: object, *, key: str, label: str) -> str:
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value):
        raise ValueError(
            f"{key}: {label} must be a valid identifier matching ^[A-Za-z_][A-Za-z0-9_]*$"
        )
    return value


def parse_auto_id(
    raw: object,
    *,
    default_field: str | None,
    key: str = "auto_id",
    path: Path | None = None,
) -> AutoIdSpec | None:
    """Parse an ``auto_id`` value (string shorthand, object, or ``None``).

    ``path`` is accepted for consistency with ``spec.py`` parsing helpers; the
    caller attaches it to the raised :class:`SpecError`.  Errors raised here are
    plain :class:`ValueError` messages prefixed with ``key``.
    """
    if raw is None:
        return None

    if isinstance(raw, str):
        if not raw.strip():
            raise ValueError(f"{key}: template must be a nonempty string")
        field = _require_identifier(default_field, key=key, label="default field")
        _analyze_template(raw, key)
        return AutoIdSpec(template=raw, field=field, allow_explicit=True, timezone="utc")

    if isinstance(raw, dict):
        for extra in raw:
            if extra not in _HASH_KEYS:
                raise ValueError(f"{key}: unknown key {extra!r}")
        if "template" not in raw:
            raise ValueError(f"{key}: missing required key 'template'")
        template = raw["template"]
        if not isinstance(template, str) or not template.strip():
            raise ValueError(f"{key}: template must be a nonempty string")

        if "field" in raw:
            field = _require_identifier(raw["field"], key=key, label="field")
        else:
            field = _require_identifier(default_field, key=key, label="default field")

        allow_explicit = raw.get("allow_explicit", True)
        if not isinstance(allow_explicit, bool):
            raise ValueError(f"{key}: allow_explicit must be a boolean")

        timezone = raw.get("timezone", "utc")
        if not isinstance(timezone, str) or timezone not in {"utc", "local"}:
            raise ValueError(f"{key}: timezone must be 'utc' or 'local'")

        _analyze_template(template, key)
        return AutoIdSpec(
            template=template,
            field=field,
            allow_explicit=allow_explicit,
            timezone=timezone,  # type: ignore[arg-type]
        )

    raise ValueError(f"{key}: must be a template string or an object")


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _RenderContext:
    fields: Mapping[str, object]
    encode_fn: Callable[[str, str], str] | None
    local_now: dt.datetime
    utc_now: dt.datetime
    now_ms: int
    now_s: int


def _resolve_now(spec: AutoIdSpec, now: dt.datetime | None, now_ns: int | None) -> dt.datetime:
    local = spec.timezone == "local" and spec.template not in _UTC_ONLY_PRESETS
    if now is None:
        assert now_ns is not None
        instant_utc = _EPOCH + dt.timedelta(microseconds=now_ns // 1_000)
    elif now.tzinfo is None:
        instant_utc = now.replace(tzinfo=dt.timezone.utc)
    else:
        instant_utc = now.astimezone(dt.timezone.utc)
    if local:
        return instant_utc.astimezone()
    return instant_utc


def _to_unix_ms(when: dt.datetime) -> int:
    delta = when.astimezone(dt.timezone.utc) - _EPOCH
    return delta.days * 86_400_000 + delta.seconds * 1_000 + delta.microseconds // 1_000


def _to_unix_s(when: dt.datetime) -> int:
    delta = when.astimezone(dt.timezone.utc) - _EPOCH
    return delta.days * 86_400 + delta.seconds


def _uuid7_int(ms: int) -> int:
    rand = secrets.token_bytes(10)
    rand_a = int.from_bytes(rand[:2], "big") & 0xFFF
    rand_b = int.from_bytes(rand[2:], "big") & ((1 << 62) - 1)
    timestamp = ms & ((1 << 48) - 1)
    return (
        (timestamp << 80)
        | (0x7 << 76)
        | (rand_a << 64)
        | (0x2 << 62)
        | rand_b
    )


def _encode_ulid(ms: int) -> str:
    rand = secrets.token_bytes(10)
    value = ((ms & ((1 << 48) - 1)) << 80) | int.from_bytes(rand, "big")
    return "".join(
        _ULID_ALPHABET[(value >> shift) & 0x1F] for shift in range(125, -1, -5)
    )


def _slugify(title: object, max_length: int) -> str:
    if not isinstance(title, str):
        return "untitled"[:max_length]

    nfkc_title = unicodedata.normalize("NFKC", title)
    stripped = "".join(
        ch
        for ch in unicodedata.normalize("NFKD", nfkc_title)
        if not unicodedata.combining(ch)
    )
    ascii_tokens = _ASCII_WORDS_RE.findall(stripped.lower())
    dropped_non_ascii = any(
        not ch.isascii()
        for word in _SLUG_WORDS_RE.findall(stripped)
        for ch in word
    )

    if not dropped_non_ascii:
        slug = "-".join(ascii_tokens)[:max_length].rstrip("-")
        return slug or "untitled"[:max_length]

    canonical_title = " ".join(nfkc_title.split()).casefold()
    hash8 = hashlib.sha256(canonical_title.encode("utf-8")).hexdigest()[:8]
    if ascii_tokens:
        if max_length <= len(hash8) + 1:
            return hash8[:max_length]
        prefix = "-".join(ascii_tokens)[: max_length - 1 - len(hash8)].rstrip("-")
        return f"{prefix}-{hash8}"
    if max_length >= len("item-") + len(hash8):
        return f"item-{hash8}"
    return hash8[:max_length]


def _format_date_token(token: str, when: dt.datetime) -> str:
    if token == "YYYY":
        return f"{when.year:04d}"
    if token == "YY":
        return f"{when.year % 100:02d}"
    if token == "MM":
        return f"{when.month:02d}"
    if token in {"DD", "dd"}:
        return f"{when.day:02d}"
    if token == "HH":
        return f"{when.hour:02d}"
    if token == "mm":
        return f"{when.minute:02d}"
    if token == "ss":
        return f"{when.second:02d}"
    if token == "SSS":
        return f"{when.microsecond // 1000:03d}"
    if token == "ffffff":
        return f"{when.microsecond:06d}"
    raise ValueError(f"auto_id: unknown date/time token {token!r}")


def _format_utc_timestamp(when: dt.datetime) -> str:
    utc = when.astimezone(dt.timezone.utc)
    return (
        f"{utc.year:04d}{utc.month:02d}{utc.day:02d}"
        f"T{utc.hour:02d}{utc.minute:02d}{utc.second:02d}.{utc.microsecond:06d}Z"
    )


def _format_iso_timestamp(when: dt.datetime) -> str:
    utc = when.astimezone(dt.timezone.utc)
    return (
        f"{utc.year:04d}-{utc.month:02d}-{utc.day:02d}"
        f"T{utc.hour:02d}-{utc.minute:02d}-{utc.second:02d}Z"
    )


def _render_field(name: str, ctx: _RenderContext) -> str:
    if name not in ctx.fields:
        raise ValueError(f"auto_id: missing metadata field {name!r}")
    raw = ctx.fields[name]
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"auto_id: field {name!r} must be a non-empty scalar value")
    if isinstance(raw, str):
        text = raw.strip()
    elif isinstance(raw, (int, float)):
        text = str(raw)
    else:
        raise ValueError(f"auto_id: field {name!r} must be a non-empty scalar value")
    if not text:
        raise ValueError(f"auto_id: field {name!r} is blank")
    if ctx.encode_fn is not None:
        text = ctx.encode_fn(name, text)
        if not isinstance(text, str):
            raise ValueError(f"auto_id: encode_fn for {name!r} must return a string")
        if not text.strip():
            raise ValueError(f"auto_id: field {name!r} encoded to a blank value")
    return text


def _render_parameterized(name: str, width: int, ctx: _RenderContext) -> str:
    if name == "uuid4":
        return uuid.uuid4().hex[:width]
    if name == "uuid7":
        return f"{_uuid7_int(ctx.now_ms):032x}"[:width]
    if name in {"hex", "rand"}:
        return secrets.token_hex((width + 1) // 2)[:width]
    if name == "alnum":
        return "".join(secrets.choice(_ALNUM_CHARS) for _ in range(width))
    if name == "slug":
        return _slugify(ctx.fields.get("title"), width)
    raise ValueError(f"auto_id: unknown token {name!r}")


def _render_preset(name: str, ctx: _RenderContext) -> str:
    if name == "utc_timestamp":
        return _format_utc_timestamp(ctx.utc_now)
    if name == "iso_timestamp":
        return _format_iso_timestamp(ctx.utc_now)
    if name == "unix_ms":
        return str(ctx.now_ms)
    if name == "unix_s":
        return str(ctx.now_s)
    if name == "uuid4":
        return str(uuid.uuid4())
    if name == "uuid4_hex":
        return uuid.uuid4().hex
    if name == "uuid7":
        return str(uuid.UUID(int=_uuid7_int(ctx.now_ms)))
    if name == "ulid":
        return _encode_ulid(ctx.now_ms)
    if name == "slug":
        return _slugify(ctx.fields.get("title"), 60)
    raise ValueError(f"auto_id: unknown preset {name!r}")


def _render_part(part: _Part, ctx: _RenderContext) -> str:
    if part.kind == "lit":
        return part.value
    if part.kind == "date":
        return _format_date_token(part.value, ctx.local_now)
    if part.kind == "preset":
        return _render_preset(part.value, ctx)
    if part.kind == "param":
        if part.width is None:
            raise ValueError(f"auto_id: token {part.value!r} requires a width")
        return _render_parameterized(part.value, part.width, ctx)
    if part.kind == "field":
        return _render_field(part.value, ctx)
    raise ValueError(f"auto_id: unexpected template part {part.kind!r}")


def generate_auto_id(
    spec: AutoIdSpec,
    fields: Mapping[str, object],
    *,
    existing_ids: Iterable[str] = (),
    encode_fn: Callable[[str, str], str] | None = None,
    now: dt.datetime | None = None,
) -> str:
    """Render one entry ID from ``spec`` and metadata ``fields``.

    ``existing_ids`` is consulted only when the template contains a sequence
    token; the next number is one more than the highest matching numeric
    suffix.  ``now`` makes date/time tokens (and UUIDv7/ULID timestamps)
    deterministic.  A naive ``now`` is treated as UTC.
    """
    if spec.timezone not in {"utc", "local"}:
        raise ValueError(f"auto_id: timezone must be 'utc' or 'local', got {spec.timezone!r}")
    parts = _analyze_template(spec.template, "auto_id")

    now_ns = None if now is not None else time.time_ns()
    local_now = _resolve_now(spec, now, now_ns)
    utc_now = local_now.astimezone(dt.timezone.utc)
    ctx = _RenderContext(
        fields=fields,
        encode_fn=encode_fn,
        local_now=local_now,
        utc_now=utc_now,
        now_ms=_to_unix_ms(utc_now),
        now_s=_to_unix_s(utc_now),
    )

    seq_parts = [part for part in parts if part.kind == "seq"]
    if seq_parts:
        if len(seq_parts) > 1:
            raise ValueError("auto_id: at most one sequence token is allowed")
        seq_width = seq_parts[0].width
        prefix_parts: list[_Part] = []
        suffix_parts: list[_Part] = []
        seen_seq = False
        for part in parts:
            if part.kind == "seq":
                seen_seq = True
            elif seen_seq:
                suffix_parts.append(part)
            else:
                prefix_parts.append(part)
        prefix = "".join(_render_part(part, ctx) for part in prefix_parts)
        suffix = "".join(_render_part(part, ctx) for part in suffix_parts)
        pattern = re.compile(re.escape(prefix) + r"([0-9]+)" + re.escape(suffix))
        highest = 0
        for existing in existing_ids:
            if not isinstance(existing, str):
                continue
            match = pattern.fullmatch(existing)
            if match is not None:
                highest = max(highest, int(match.group(1)))
        next_num = highest + 1
        seq_text = str(next_num) if seq_width is None else f"{next_num:0{seq_width}d}"
        rendered = prefix + seq_text + suffix
    else:
        rendered = "".join(_render_part(part, ctx) for part in parts)

    if (
        not rendered
        or rendered in {".", ".."}
        or "/" in rendered
        or "\\" in rendered
        or "\x00" in rendered
    ):
        raise ValueError(f"auto_id: rendered id {rendered!r} is unsafe")
    return rendered
