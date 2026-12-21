"""Tests for the auto-ID template engine (``annex_library.auto_id``)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import os
import re
import time
import unicodedata
import uuid
from pathlib import Path

import pytest

from annex_library.auto_id import (
    AutoIdSpec,
    generate_auto_id,
    has_sequence_token,
    parse_auto_id,
)

UTC = dt.timezone.utc
NOW = dt.datetime(2024, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
NOW_MS = 1704164645678
NOW_S = 1704164645
ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
HEX_RE = re.compile(r"^[0-9a-f]+$")
HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
UUID4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
UUID7_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def expected_slug_hash(title: str) -> str:
    nfkc = unicodedata.normalize("NFKC", title)
    canonical = " ".join(nfkc.split()).casefold()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]


def ulid_timestamp(value: str) -> int:
    timestamp = 0
    for char in value[:10]:
        timestamp = timestamp * 32 + ULID_ALPHABET.index(char)
    return timestamp


def make(template: str, **kwargs: object) -> AutoIdSpec:
    return AutoIdSpec(template=template, field="id", **kwargs)


@pytest.fixture
def shanghai_timezone():
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset() is not available on this platform")
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Shanghai"
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


# --------------------------------------------------------------------------- #
# AutoIdSpec basics and to_json
# --------------------------------------------------------------------------- #


def test_auto_id_spec_is_frozen() -> None:
    spec = AutoIdSpec("YYYY-MM-DD", "id")
    with pytest.raises(dataclasses.FrozenInstanceError):
        spec.template = "YYYY"  # type: ignore[misc]
    assert spec.allow_explicit is True
    assert spec.timezone == "utc"


def test_to_json_shorthand_and_object_forms() -> None:
    default = AutoIdSpec("YYYY-MM-DD", "id")
    assert default.to_json() == "YYYY-MM-DD"
    assert default.to_json(default_field=None) == "YYYY-MM-DD"
    assert default.to_json(default_field="id") == "YYYY-MM-DD"

    other_field = AutoIdSpec("YYYY-MM-DD", "custom")
    # With no default_field provided, a spec carrying only default flags is shorthand.
    assert other_field.to_json() == "YYYY-MM-DD"
    assert other_field.to_json(default_field="id") == {
        "template": "YYYY-MM-DD",
        "field": "custom",
        "allow_explicit": True,
        "timezone": "utc",
    }
    assert other_field.to_json(default_field="custom") == "YYYY-MM-DD"

    no_explicit = AutoIdSpec("YYYY-MM-DD", "id", allow_explicit=False)
    expected = {
        "template": "YYYY-MM-DD",
        "field": "id",
        "allow_explicit": False,
        "timezone": "utc",
    }
    assert no_explicit.to_json() == expected
    assert no_explicit.to_json(default_field="id") == expected

    local = AutoIdSpec("YYYY-MM-DD", "id", timezone="local")
    expected_local = {
        "template": "YYYY-MM-DD",
        "field": "id",
        "allow_explicit": True,
        "timezone": "local",
    }
    assert local.to_json() == expected_local
    assert local.to_json(default_field="id") == expected_local


@pytest.mark.parametrize(
    ("spec", "default_field"),
    [
        (AutoIdSpec("YYYY-MM-DD", "id"), "id"),
        (AutoIdSpec("utc_timestamp", "id"), "id"),
        (AutoIdSpec("{slug:20}", "title", False, "local"), "id"),
        (AutoIdSpec("{YYYY}-{seq:2}", "id", True, "utc"), "other"),
        (AutoIdSpec("{uuid4:8}", "custom", True, "utc"), "id"),
    ],
)
def test_to_json_roundtrip_through_parse(spec: AutoIdSpec, default_field: str) -> None:
    payload = spec.to_json(default_field=default_field)
    assert isinstance(payload, (str, dict))
    assert parse_auto_id(payload, default_field=default_field) == spec


# --------------------------------------------------------------------------- #
# Named presets
# --------------------------------------------------------------------------- #


def test_utc_and_iso_timestamp_presets() -> None:
    utc_spec = make("utc_timestamp")
    value = generate_auto_id(utc_spec, {}, now=NOW)
    assert value == "20240102T030405.678901Z"
    assert re.fullmatch(r"\d{8}T\d{6}\.\d{6}Z", value)

    iso_spec = make("iso_timestamp")
    assert generate_auto_id(iso_spec, {}, now=NOW) == "2024-01-02T03-04-05Z"


def test_unix_timestamp_presets() -> None:
    assert generate_auto_id(make("unix_ms"), {}, now=NOW) == str(NOW_MS)
    assert generate_auto_id(make("unix_s"), {}, now=NOW) == str(NOW_S)


def test_uuid4_presets() -> None:
    value = generate_auto_id(make("uuid4"), {}, now=NOW)
    assert len(value) == 36
    assert value == value.lower()
    assert UUID4_RE.fullmatch(value)
    parsed = uuid.UUID(value)
    assert parsed.version == 4
    assert parsed.variant == uuid.RFC_4122

    hex_value = generate_auto_id(make("uuid4_hex"), {}, now=NOW)
    assert len(hex_value) == 32
    assert HEX32_RE.fullmatch(hex_value)
    assert uuid.UUID(hex=hex_value).version == 4


def test_uuid7_preset_version_variant_and_timestamp() -> None:
    value = generate_auto_id(make("uuid7"), {}, now=NOW)
    assert len(value) == 36
    assert value == value.lower()
    assert UUID7_RE.fullmatch(value)
    parsed = uuid.UUID(value)
    assert parsed.version == 7
    assert parsed.variant == uuid.RFC_4122
    assert int(value.replace("-", "")[:12], 16) == NOW_MS


def test_uuid7_preset_time_ordering() -> None:
    earlier = generate_auto_id(make("uuid7"), {}, now=NOW)
    later = generate_auto_id(
        make("uuid7"), {}, now=NOW + dt.timedelta(milliseconds=5)
    )
    assert earlier < later
    assert int(earlier.replace("-", "")[:12], 16) == NOW_MS
    assert int(later.replace("-", "")[:12], 16) == NOW_MS + 5


def test_ulid_preset_shape_alphabet_and_timestamp() -> None:
    value = generate_auto_id(make("ulid"), {}, now=NOW)
    assert len(value) == 26
    assert ULID_RE.fullmatch(value)
    assert set(value) <= set(ULID_ALPHABET)
    assert ulid_timestamp(value) == NOW_MS


def test_ulid_preset_time_ordering() -> None:
    earlier = generate_auto_id(make("ulid"), {}, now=NOW)
    later = generate_auto_id(make("ulid"), {}, now=NOW + dt.timedelta(seconds=1))
    assert earlier < later
    assert ulid_timestamp(earlier) == NOW_MS
    assert ulid_timestamp(later) == NOW_MS + 1000


def test_uuid7_and_ulid_default_time_use_time_ns(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed_ns = 1_704_164_645_678_901_000
    monkeypatch.setattr("annex_library.auto_id.time.time_ns", lambda: fixed_ns)
    expected_ms = fixed_ns // 1_000_000

    uuid7_value = generate_auto_id(make("uuid7"), {})
    assert int(uuid7_value.replace("-", "")[:12], 16) == expected_ms

    ulid_value = generate_auto_id(make("ulid"), {})
    assert ulid_timestamp(ulid_value) == expected_ms

    assert generate_auto_id(make("unix_ms"), {}) == str(expected_ms)
    assert generate_auto_id(make("unix_s"), {}) == str(fixed_ns // 1_000_000_000)


def test_slug_preset() -> None:
    fields = {"title": "Docker Compose Guide"}
    assert generate_auto_id(make("slug"), fields, now=NOW) == "docker-compose-guide"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Docker Compose Guide", "docker-compose-guide"),
        ("  Leading   and   trailing  ", "leading-and-trailing"),
        ("Café", "cafe"),
        ("Café Test!!", "cafe-test"),
        ("ＡＢＣ１２３", "abc123"),
        ("Café 日本語_Test!!", "cafe-test-9b2be097"),
        ("葡萄糖脱氢酶", "item-6e79aef4"),
        ("FAD-GDH 葡萄糖脱氢酶", "fad-gdh-eaed3a7a"),
        ("ELISA 试剂盒", "elisa-29aa8969"),
        ("MiXeD CASE 123", "mixed-case-123"),
        ("snake_case-under_score", "snake-case-under-score"),
        ("", "untitled"),
        ("   ", "untitled"),
        ("___---!!!", "untitled"),
        (None, "untitled"),
        (12345, "untitled"),
        (["a"], "untitled"),
    ],
)
def test_slug_preset_unicode_and_fallback(title: object, expected: str) -> None:
    fields: dict[str, object] = {}
    if title is not None:
        fields["title"] = title
    value = generate_auto_id(make("slug"), fields, now=NOW)
    assert value == expected
    assert SLUG_RE.fullmatch(value)


def test_slug_hash_suffix_matches_canonical_title() -> None:
    for title in (
        "葡萄糖脱氢酶",
        "FAD-GDH 葡萄糖脱氢酶",
        "ELISA 试剂盒",
        "Café 日本語_Test!!",
    ):
        value = generate_auto_id(make("slug"), {"title": title}, now=NOW)
        assert value.endswith(expected_slug_hash(title))
        assert SLUG_RE.fullmatch(value)

    # NFKC, whitespace collapsing and casefolding make equivalent titles hash alike.
    base = generate_auto_id(make("slug"), {"title": "ELISA 试剂盒"}, now=NOW)
    assert generate_auto_id(make("slug"), {"title": "  ELISA   试剂盒  "}, now=NOW) == base
    assert generate_auto_id(make("slug"), {"title": "elisa 试剂盒"}, now=NOW) == base

    # Different CJK titles that share an ASCII prefix stay distinct.
    other = generate_auto_id(make("slug"), {"title": "ELISA 缓冲液"}, now=NOW)
    assert other != base
    assert base.startswith("elisa-") and other.startswith("elisa-")


def test_slug_preset_is_deterministic_for_non_ascii_titles() -> None:
    spec = make("slug")
    for title in (
        "葡萄糖脱氢酶",
        "FAD-GDH 葡萄糖脱氢酶",
        "ELISA 试剂盒",
        "ELISA 缓冲液",
        "Café 日本語_Test!!",
    ):
        first = generate_auto_id(spec, {"title": title}, now=NOW)
        assert generate_auto_id(spec, {"title": title}, now=NOW) == first


def test_slug_width_truncates_ascii_prefix_before_hash() -> None:
    pure_hash = expected_slug_hash("葡萄糖脱氢酶")
    pure_fields = {"title": "葡萄糖脱氢酶"}
    assert generate_auto_id(make("{slug:4}"), pure_fields, now=NOW) == pure_hash[:4]
    assert generate_auto_id(make("{slug:8}"), pure_fields, now=NOW) == pure_hash[:8]
    assert generate_auto_id(make("{slug:12}"), pure_fields, now=NOW) == pure_hash[:8]
    assert generate_auto_id(make("{slug:13}"), pure_fields, now=NOW) == f"item-{pure_hash}"
    assert generate_auto_id(make("{slug:20}"), pure_fields, now=NOW) == f"item-{pure_hash}"

    mixed = "FAD-GDH 葡萄糖脱氢酶"
    mixed_fields = {"title": mixed}
    mixed_hash = expected_slug_hash(mixed)
    assert generate_auto_id(make("{slug:4}"), mixed_fields, now=NOW) == mixed_hash[:4]
    assert generate_auto_id(make("{slug:8}"), mixed_fields, now=NOW) == mixed_hash[:8]
    assert generate_auto_id(make("{slug:10}"), mixed_fields, now=NOW) == f"f-{mixed_hash}"
    assert generate_auto_id(make("{slug:12}"), mixed_fields, now=NOW) == f"fad-{mixed_hash}"
    assert (
        generate_auto_id(make("{slug:20}"), mixed_fields, now=NOW)
        == f"fad-gdh-{mixed_hash}"
    )


@pytest.mark.parametrize(
    "title",
    [
        None,
        123,
        "",
        "___---!!!",
        "Docker Compose Guide",
        "Café Test!!",
        "ＡＢＣ１２３",
        "葡萄糖脱氢酶",
        "FAD-GDH 葡萄糖脱氢酶",
        "ELISA 试剂盒",
        "Café 日本語_Test!!",
        "Привет мир",
        "日本語",
        "🔥",
        "x" * 200,
    ],
)
def test_slug_width_bounds_are_valid_ascii_kebab_case(title: object) -> None:
    fields = {} if title is None else {"title": title}
    for width in range(1, 121):
        value = generate_auto_id(make(f"{{slug:{width}}}"), fields, now=NOW)
        assert value
        assert len(value) <= width
        assert SLUG_RE.fullmatch(value), (title, width, value)

    preset = generate_auto_id(make("slug"), fields, now=NOW)
    assert 1 <= len(preset) <= 60
    assert SLUG_RE.fullmatch(preset)


def test_slug_preset_max_length_and_trailing_hyphen() -> None:
    title = {"title": "x" * 59 + " y"}
    value = generate_auto_id(make("slug"), title, now=NOW)
    assert value == "x" * 59
    assert len(value) <= 60
    assert not value.endswith("-")

    long_words = {"title": "word " * 20}
    value = generate_auto_id(make("slug"), long_words, now=NOW)
    assert len(value) <= 60
    assert value.startswith("word-word")
    assert not value.endswith("-")


# --------------------------------------------------------------------------- #
# Bare date/time patterns
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("YYYY-MM-DD", "2024-01-02"),
        ("YYYY-MM-dd", "2024-01-02"),
        ("YYYYMMDD", "20240102"),
        ("YYYY-MM-DD_HH-mm-ss", "2024-01-02_03-04-05"),
        ("YYYYMMDDTHHmmssZ", "20240102T030405Z"),
        ("YYYY", "2024"),
        ("YY", "24"),
        ("MM", "01"),
        ("DD", "02"),
        ("dd", "02"),
        ("HH", "03"),
        ("mm", "04"),
        ("ss", "05"),
        ("SSS", "678"),
        ("ffffff", "678901"),
        ("YYYY-MM", "2024-01"),
        ("YYYY.MM.DD", "2024.01.02"),
    ],
)
def test_bare_date_time_patterns(template: str, expected: str) -> None:
    spec = parse_auto_id(template, default_field="id")
    assert spec is not None
    assert generate_auto_id(spec, {}, now=NOW) == expected


# --------------------------------------------------------------------------- #
# Braced composable templates
# --------------------------------------------------------------------------- #


def test_braced_date_and_random_templates() -> None:
    value = generate_auto_id(make("{YYYY-MM-DD}-{uuid4:8}"), {}, now=NOW)
    assert re.fullmatch(r"2024-01-02-[0-9a-f]{8}", value)

    value = generate_auto_id(
        make("{YYYY-MM-DD}_{slug}"), {"title": "Docker Compose Guide"}, now=NOW
    )
    assert value == "2024-01-02_docker-compose-guide"

    value = generate_auto_id(make("{YYYY-MM-DD}-{seq:3}"), {}, now=NOW)
    assert value == "2024-01-02-001"

    value = generate_auto_id(
        make("{software}-{slug:20}"),
        {"software": "docker", "title": "Docker Compose Guide"},
        now=NOW,
    )
    assert value == "docker-docker-compose-guide"

    assert (
        generate_auto_id(make("{slug:7}"), {"title": "Docker Compose Guide"}, now=NOW)
        == "docker"
    )
    assert (
        generate_auto_id(make("{slug:10}"), {"title": "Docker Compose Guide"}, now=NOW)
        == "docker-com"
    )


def test_braced_hex_rand_alnum_templates() -> None:
    value = generate_auto_id(make("{hex:12}"), {}, now=NOW)
    assert len(value) == 12
    assert HEX_RE.fullmatch(value)

    value = generate_auto_id(make("{rand:8}"), {}, now=NOW)
    assert len(value) == 8
    assert HEX_RE.fullmatch(value)

    value = generate_auto_id(make("{alnum:10}"), {}, now=NOW)
    assert len(value) == 10
    assert re.fullmatch(r"[a-z0-9]{10}", value)


def test_braced_uuid_and_ulid_templates() -> None:
    value = generate_auto_id(make("{uuid7:12}"), {}, now=NOW)
    assert value == f"{NOW_MS:012x}"

    value = generate_auto_id(make("{uuid4}"), {}, now=NOW)
    assert UUID4_RE.fullmatch(value)

    value = generate_auto_id(make("{uuid7}"), {}, now=NOW)
    assert UUID7_RE.fullmatch(value)
    assert int(value.replace("-", "")[:12], 16) == NOW_MS

    value = generate_auto_id(make("{ulid}"), {}, now=NOW)
    assert ULID_RE.fullmatch(value)
    assert ulid_timestamp(value) == NOW_MS


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{YYYY-MM-dd}", "2024-01-02"),
        ("{YYYY-MM-DD}", "2024-01-02"),
        ("{YYYYMMDD}", "20240102"),
        ("{YYYY-MM}", "2024-01"),
        ("{HHmmss}", "030405"),
        ("{YYYY}", "2024"),
        ("{YY}", "24"),
        ("{MM}", "01"),
        ("{DD}", "02"),
        ("{dd}", "02"),
        ("{HH}", "03"),
        ("{mm}", "04"),
        ("{ss}", "05"),
        ("{SSS}", "678"),
        ("{ffffff}", "678901"),
        ("{YYYY}-{MM}-{DD}", "2024-01-02"),
        ("{YYYY}{MM}{DD}", "20240102"),
        ("{utc_timestamp}", "20240102T030405.678901Z"),
        ("{iso_timestamp}", "2024-01-02T03-04-05Z"),
        ("{unix_ms}", str(NOW_MS)),
        ("{unix_s}", str(NOW_S)),
    ],
)
def test_braced_date_and_shorthand_tokens(template: str, expected: str) -> None:
    assert generate_auto_id(make(template), {}, now=NOW) == expected


def test_braced_literal_text_around_tokens() -> None:
    spec = make("entry-{YYYY}-{MM}-{seq:2}-v1")
    assert generate_auto_id(spec, {}, now=NOW) == "entry-2024-01-01-v1"


# --------------------------------------------------------------------------- #
# Sequence allocation
# --------------------------------------------------------------------------- #


def test_sequence_allocation_empty_gaps_and_non_matching() -> None:
    spec = make("{YYYY-MM-DD}-{seq:3}")
    assert generate_auto_id(spec, {}, now=NOW) == "2024-01-02-001"
    assert generate_auto_id(spec, {}, existing_ids=[], now=NOW) == "2024-01-02-001"
    assert (
        generate_auto_id(
            spec,
            {},
            existing_ids=["2024-01-02-001", "2024-01-02-003"],
            now=NOW,
        )
        == "2024-01-02-004"
    )
    ignored = [
        "2024-01-03-009",
        "other-2024-01-02-005",
        "2024-01-02-abc",
        "2024-01-02-001x",
        "x2024-01-02-001",
        "2024-01-02-",
    ]
    assert generate_auto_id(spec, {}, existing_ids=ignored, now=NOW) == "2024-01-02-001"


def test_sequence_zero_padding_overflow() -> None:
    spec = make("{YYYY-MM-DD}-{seq:3}")
    assert (
        generate_auto_id(
            spec, {}, existing_ids=["2024-01-02-999"], now=NOW
        )
        == "2024-01-02-1000"
    )
    assert (
        generate_auto_id(
            spec,
            {},
            existing_ids=["2024-01-02-002", "2024-01-02-1000"],
            now=NOW,
        )
        == "2024-01-02-1001"
    )


def test_sequence_without_padding_and_prefix_suffix() -> None:
    bare = make("item-{seq}")
    assert generate_auto_id(bare, {}, now=NOW) == "item-1"
    assert (
        generate_auto_id(bare, {}, existing_ids=["item-9", "item-10"], now=NOW)
        == "item-11"
    )
    assert generate_auto_id(bare, {}, existing_ids=["item-x"], now=NOW) == "item-1"

    prefix = make("P-{seq:4}-{YYYY}")
    assert generate_auto_id(prefix, {}, now=NOW) == "P-0001-2024"
    assert (
        generate_auto_id(prefix, {}, existing_ids=["P-0007-2024"], now=NOW)
        == "P-0008-2024"
    )

    suffix_only = make("{seq}-{YYYY}")
    assert generate_auto_id(suffix_only, {}, now=NOW) == "1-2024"
    assert (
        generate_auto_id(suffix_only, {}, existing_ids=["7-2024"], now=NOW)
        == "8-2024"
    )


def test_sequence_digits_pattern_requires_full_digits() -> None:
    spec = make("id-{seq:2}")
    existing = ["id-01", "id-002", "id-3", "id-4a", "id-", "id--5"]
    assert generate_auto_id(spec, {}, existing_ids=existing, now=NOW) == "id-04"


def test_has_sequence_token() -> None:
    assert has_sequence_token(make("{seq}")) is True
    assert has_sequence_token(make("P-{seq:4}-{YYYY}")) is True
    assert has_sequence_token(make("{YYYY-MM-DD}-{seq:12}")) is True
    assert has_sequence_token(make("{YYYY-MM-DD}-{slug}")) is False
    assert has_sequence_token(make("{utc_timestamp}-{uuid4:8}")) is False
    assert has_sequence_token(make("YYYY-MM-DD")) is False
    assert has_sequence_token(make("slug")) is False


# --------------------------------------------------------------------------- #
# Metadata field tokens and encode_fn
# --------------------------------------------------------------------------- #


def test_metadata_field_token_and_encode_fn() -> None:
    spec = make("{software}-{slug}")
    assert (
        generate_auto_id(
            spec,
            {"software": "compose", "title": "Docker Compose Guide"},
            now=NOW,
        )
        == "compose-docker-compose-guide"
    )

    calls: list[tuple[str, str]] = []

    def encode(field: str, value: str) -> str:
        calls.append((field, value))
        return value.replace("/", "_").replace(":", "_")

    doi_spec = make("{doi}")
    value = generate_auto_id(
        doi_spec,
        {"doi": "10.1234/abc:def"},
        encode_fn=encode,
    )
    assert value == "10.1234_abc_def"
    assert calls == [("doi", "10.1234/abc:def")]

    assert generate_auto_id(make("{version}"), {"version": 3}) == "3"
    assert generate_auto_id(make("{version}"), {"version": 1.5}) == "1.5"


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"software": None},
        {"software": ""},
        {"software": "   "},
        {"software": True},
        {"software": False},
        {"software": ["x"]},
        {"software": {"x": 1}},
    ],
)
def test_metadata_field_missing_or_blank_raises(fields: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        generate_auto_id(make("{software}"), fields)


def test_metadata_field_missing_different_from_blank_error() -> None:
    with pytest.raises(ValueError, match="software"):
        generate_auto_id(make("{software}"), {})


def test_metadata_field_encode_fn_must_return_usable_string() -> None:
    spec = make("{doi}")
    with pytest.raises(ValueError):
        generate_auto_id(spec, {"doi": "10.1234/abc"}, encode_fn=lambda f, v: v)
    with pytest.raises(ValueError):
        generate_auto_id(spec, {"doi": "10.1234/abc"}, encode_fn=lambda f, v: "   ")
    with pytest.raises(ValueError):
        generate_auto_id(
            spec, {"doi": "10.1234/abc"}, encode_fn=lambda f, v: 123  # type: ignore[return-value]
        )
    assert generate_auto_id(
        spec, {"doi": "10.1234/abc"}, encode_fn=lambda f, v: v.replace("/", "_")
    ) == "10.1234_abc"


# --------------------------------------------------------------------------- #
# Timezone handling
# --------------------------------------------------------------------------- #


def test_timezone_utc_vs_local_with_aware_now(shanghai_timezone: None) -> None:
    # 2024-01-01 20:00 UTC is 2024-01-02 04:00 in Asia/Shanghai.
    now = dt.datetime(2024, 1, 1, 20, 0, 0, tzinfo=UTC)
    utc_spec = AutoIdSpec("YYYY-MM-DD", "id", timezone="utc")
    local_spec = AutoIdSpec("YYYY-MM-DD", "id", timezone="local")

    assert generate_auto_id(utc_spec, {}, now=now) == "2024-01-01"
    assert generate_auto_id(local_spec, {}, now=now) == "2024-01-02"
    assert (
        generate_auto_id(AutoIdSpec("{HHmmss}", "id", timezone="local"), {}, now=now)
        == "040000"
    )
    assert (
        generate_auto_id(AutoIdSpec("{HHmmss}", "id", timezone="utc"), {}, now=now)
        == "200000"
    )

    # An explicit aware datetime in another offset is converted to the target zone.
    other_offset = dt.datetime(
        2024, 1, 1, 2, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=5))
    )  # 2023-12-31 21:00 UTC / 2024-01-01 05:00 Shanghai
    assert generate_auto_id(utc_spec, {}, now=other_offset) == "2023-12-31"
    assert generate_auto_id(local_spec, {}, now=other_offset) == "2024-01-01"


def test_timezone_naive_now_is_treated_as_utc(shanghai_timezone: None) -> None:
    naive = dt.datetime(2024, 1, 1, 20, 0, 0)
    utc_spec = AutoIdSpec("YYYY-MM-DD", "id", timezone="utc")
    local_spec = AutoIdSpec("YYYY-MM-DD", "id", timezone="local")
    assert generate_auto_id(utc_spec, {}, now=naive) == "2024-01-01"
    assert generate_auto_id(local_spec, {}, now=naive) == "2024-01-02"


def test_timezone_utc_only_presets_and_tokens_ignore_local(shanghai_timezone: None) -> None:
    now = dt.datetime(2024, 1, 1, 20, 0, 0, tzinfo=UTC)
    expected_ms = 1704139200000
    expected_s = 1704139200

    local_specs = {
        "utc_timestamp": "20240101T200000.000000Z",
        "iso_timestamp": "2024-01-01T20-00-00Z",
        "unix_ms": str(expected_ms),
        "unix_s": str(expected_s),
        "{utc_timestamp}": "20240101T200000.000000Z",
        "{iso_timestamp}": "2024-01-01T20-00-00Z",
        "{unix_ms}": str(expected_ms),
        "{unix_s}": str(expected_s),
    }
    for template, expected in local_specs.items():
        spec = AutoIdSpec(template, "id", timezone="local")
        assert generate_auto_id(spec, {}, now=now) == expected

    uuid7_value = generate_auto_id(AutoIdSpec("uuid7", "id", timezone="local"), {}, now=now)
    assert int(uuid7_value.replace("-", "")[:12], 16) == expected_ms
    ulid_value = generate_auto_id(AutoIdSpec("ulid", "id", timezone="local"), {}, now=now)
    assert ulid_timestamp(ulid_value) == expected_ms

    # Plain date tokens inside braces do honour a local timezone.
    assert (
        generate_auto_id(
            AutoIdSpec("{YYYY}-{MM}-{DD}", "id", timezone="local"), {}, now=now
        )
        == "2024-01-02"
    )
    assert (
        generate_auto_id(
            AutoIdSpec("YYYY-MM-DD", "id", timezone="local"), {}, now=now
        )
        == "2024-01-02"
    )


# --------------------------------------------------------------------------- #
# parse_auto_id: forms and defaults
# --------------------------------------------------------------------------- #


def test_parse_auto_id_none() -> None:
    assert parse_auto_id(None, default_field=None) is None
    assert parse_auto_id(None, default_field="id") is None


def test_parse_auto_id_shorthand() -> None:
    spec = parse_auto_id("YYYY-MM-DD", default_field="id")
    assert spec == AutoIdSpec(
        template="YYYY-MM-DD", field="id", allow_explicit=True, timezone="utc"
    )
    spec = parse_auto_id("{YYYY}-{uuid4:8}", default_field="slug")
    assert spec == AutoIdSpec(
        template="{YYYY}-{uuid4:8}", field="slug", allow_explicit=True, timezone="utc"
    )


def test_parse_auto_id_object_form() -> None:
    spec = parse_auto_id({"template": "{YYYY}-{seq:2}"}, default_field="id")
    assert spec == AutoIdSpec(
        template="{YYYY}-{seq:2}", field="id", allow_explicit=True, timezone="utc"
    )

    spec = parse_auto_id(
        {
            "template": "slug",
            "field": "custom",
            "allow_explicit": False,
            "timezone": "local",
        },
        default_field="id",
    )
    assert spec == AutoIdSpec(
        template="slug", field="custom", allow_explicit=False, timezone="local"
    )

    spec = parse_auto_id(
        {"template": "{slug}", "allow_explicit": True, "timezone": "utc"},
        default_field="title",
    )
    assert spec == AutoIdSpec(
        template="{slug}", field="title", allow_explicit=True, timezone="utc"
    )


def test_parse_auto_id_key_in_error_message_and_accepts_path() -> None:
    key = "collections.Misc.auto_id"
    with pytest.raises(ValueError) as exc:
        parse_auto_id(
            {"template": "bad/name"},
            default_field="id",
            key=key,
            path=Path("config.json"),
        )
    assert key in str(exc.value)

    with pytest.raises(ValueError) as exc:
        parse_auto_id("YYYY-MM-DD", default_field=None, key=key)
    assert key in str(exc.value)


@pytest.mark.parametrize(
    ("raw", "default_field"),
    [
        # Invalid raw types.
        ([], "id"),
        (42, "id"),
        (True, "id"),
        (1.5, "id"),
        (b"YYYY", "id"),
        # Empty shorthand.
        ("", "id"),
        ("   ", "id"),
        ("\t", "id"),
        # Shorthand missing or invalid default field.
        ("YYYY-MM-DD", None),
        ("YYYY-MM-DD", ""),
        ("YYYY-MM-DD", "1bad"),
        ("YYYY-MM-DD", "bad-name"),
        ("YYYY-MM-DD", "bad field"),
        ("YYYY-MM-DD", 123),  # type: ignore[arg-type]
        # Object form missing template or default field.
        ({}, "id"),
        ({"field": "id"}, "id"),
        ({"template": ""}, "id"),
        ({"template": "   "}, "id"),
        ({"template": 123}, "id"),
        ({"template": None}, "id"),
        ({"template": "YYYY-MM-DD"}, None),
        ({"template": "YYYY-MM-DD"}, "1bad"),
        # Object form invalid field.
        ({"template": "YYYY-MM-DD", "field": None}, "id"),
        ({"template": "YYYY-MM-DD", "field": ""}, "id"),
        ({"template": "YYYY-MM-DD", "field": 7}, "id"),
        ({"template": "YYYY-MM-DD", "field": "bad-name"}, "id"),
        ({"template": "YYYY-MM-DD", "field": "bad name"}, "id"),
        # Unknown keys.
        ({"template": "YYYY-MM-DD", "extra": 1}, "id"),
        ({"template": "YYYY-MM-DD", "default_field": "id"}, "id"),
        # Invalid allow_explicit types.
        ({"template": "YYYY-MM-DD", "allow_explicit": 0}, "id"),
        ({"template": "YYYY-MM-DD", "allow_explicit": 1}, "id"),
        ({"template": "YYYY-MM-DD", "allow_explicit": "true"}, "id"),
        ({"template": "YYYY-MM-DD", "allow_explicit": None}, "id"),
        # Invalid timezone values/types.
        ({"template": "YYYY-MM-DD", "timezone": "UTC"}, "id"),
        ({"template": "YYYY-MM-DD", "timezone": "Local"}, "id"),
        ({"template": "YYYY-MM-DD", "timezone": ""}, "id"),
        ({"template": "YYYY-MM-DD", "timezone": None}, "id"),
        ({"template": "YYYY-MM-DD", "timezone": 1}, "id"),
    ],
)
def test_parse_auto_id_rejects_invalid_forms(raw: object, default_field: object) -> None:
    with pytest.raises(ValueError) as exc:
        parse_auto_id(raw, default_field=default_field)  # type: ignore[arg-type]
    assert "auto_id" in str(exc.value)


@pytest.mark.parametrize(
    "template",
    [
        # Empty / whitespace.
        "",
        "   ",
        # Unsafe path characters and relative names.
        "/",
        "\\",
        "\x00",
        "a/b",
        "a\\b",
        "{YYYY}/{MM}",
        "{YYYY}\\x",
        "a\x00b",
        ".",
        "..",
        # Whitespace inside templates.
        "YYYY MM",
        "{YYYY} {MM}",
        "YYYY\tMM",
        # Bare unknown / arbitrary literals (no recognised date/time token).
        "foobar",
        "unknown_preset",
        "SUMM",
        "summary",
        "2024",
        "2024-01-02",
        "YYYY:MM",
        "YYYY@MM",
        "YYYY,MM",
        # Unbalanced / malformed braces.
        "{YYYY",
        "YYYY}",
        "{YYYY}}",
        "{{YYYY}}",
        "{}",
        "}{",
        "{YYYY}{",
        "{YYYY{}",
        "{ YYYY }",
        # Invalid braced tokens and widths.
        "{bogus:3}",
        "{hex:}",
        "{hex:0}",
        "{hex:-1}",
        "{hex:+1}",
        "{hex:abc}",
        "{hex:65}",
        "{hex:1:2}",
        "{hex: 12}",
        "{uuid4:0}",
        "{uuid4:33}",
        "{uuid7:0}",
        "{uuid7:33}",
        "{alnum:0}",
        "{alnum:65}",
        "{slug:0}",
        "{slug:121}",
        "{seq:0}",
        "{seq:13}",
        "{foo-bar}",
        "{YYYY:2}",
        "{YYYY-MM-DD:1}",
        "{ulid:1}",
        "{uuid4_hex:3}",
        # More than one sequence token.
        "{seq}-{seq}",
        "{YYYY}-{seq:2}-{seq:3}",
        "{seq}{seq:12}",
        "{seq:1}-{seq:2}",
    ],
)
@pytest.mark.parametrize("as_object", [False, True])
def test_parse_auto_id_rejects_invalid_templates(template: str, as_object: bool) -> None:
    raw: object = {"template": template} if as_object else template
    with pytest.raises(ValueError) as exc:
        parse_auto_id(raw, default_field="id")
    assert "auto_id" in str(exc.value)


@pytest.mark.parametrize(
    "template",
    [
        # Parameterised boundaries.
        "{uuid4:1}",
        "{uuid4:32}",
        "{uuid7:1}",
        "{uuid7:32}",
        "{hex:1}",
        "{rand:1}",
        "{rand:64}",
        "{alnum:1}",
        "{alnum:64}",
        "{slug:1}",
        "{slug:120}",
        "{seq:1}",
        "{seq:12}",
        # Bare date/time tokens, combined and atomic inside braces.
        "{YYYY}",
        "{YY}",
        "{MM}",
        "{DD}",
        "{dd}",
        "{HH}",
        "{mm}",
        "{ss}",
        "{SSS}",
        "{ffffff}",
        "{YYYY-MM-DD}",
        "{YYYY-MM-dd}",
        "{YYYYMMDD}",
        "{YYYY-MM}",
        "{HHmmss}",
        "{utc_timestamp}",
        "{iso_timestamp}",
        "{unix_ms}",
        "{unix_s}",
        "{uuid4}",
        "{uuid7}",
        "{ulid}",
        "{slug}",
        "{seq}",
        # Named presets.
        "utc_timestamp",
        "iso_timestamp",
        "uuid4",
        "uuid4_hex",
        "uuid7",
        "ulid",
        "unix_ms",
        "unix_s",
        "slug",
        # Bare date/time patterns.
        "YYYY-MM-DD",
        "YYYY-MM-dd",
        "YYYYMMDD",
        "YYYY-MM-DD_HH-mm-ss",
        "YYYYMMDDTHHmmssZ",
        # Metadata field tokens.
        "{custom_field}",
        "{software}-{slug}",
        "{UUID4_hex}",
    ],
)
def test_parse_auto_id_accepts_valid_templates(template: str) -> None:
    spec = parse_auto_id(template, default_field="id")
    assert spec == AutoIdSpec(
        template=template, field="id", allow_explicit=True, timezone="utc"
    )


# --------------------------------------------------------------------------- #
# Rendered output safety
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("bad_value", [".", "..", "a/b", "a\\b", "a\x00b"])
def test_generate_rejects_unsafe_rendered_values(bad_value: str) -> None:
    spec = parse_auto_id("{x}", default_field="x")
    assert spec is not None
    with pytest.raises(ValueError):
        generate_auto_id(spec, {"x": bad_value})


def test_generate_rejects_invalid_timezone_on_direct_spec() -> None:
    spec = AutoIdSpec("YYYY-MM-DD", "id", timezone="UTC")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        generate_auto_id(spec, {}, now=NOW)
