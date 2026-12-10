"""Tests for the catalog configuration loader (``annex_library.spec``)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from annex_library.catalog import COLLECTIONS
from annex_library.spec import (
    CONFIG_NAME,
    DEFAULT_CONFIG,
    CatalogSpec,
    SpecError,
    load_spec,
    parse_spec,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = REPO_ROOT / "config.example.json"


# --------------------------------------------------------------------------- #
# Built-in defaults and example sync
# --------------------------------------------------------------------------- #


def test_default_spec_enables_every_collection() -> None:
    spec = parse_spec(DEFAULT_CONFIG, source="default")
    assert spec.schema == 1
    assert spec.source == "default"
    assert spec.path is None
    assert set(spec.collections) == set(COLLECTIONS)
    for name in COLLECTIONS:
        assert spec.enabled(name)


def test_config_example_json_matches_default_config() -> None:
    assert EXAMPLE_CONFIG.is_file()
    file_spec = parse_spec(EXAMPLE_CONFIG.read_text(encoding="utf-8"), source="file", path=EXAMPLE_CONFIG)
    default_spec = parse_spec(DEFAULT_CONFIG, source="default")
    assert file_spec.describe()["format"] == default_spec.describe()["format"]
    assert file_spec.describe()["collections"] == default_spec.describe()["collections"]


def test_default_collection_templates_and_id_fields() -> None:
    spec = parse_spec(DEFAULT_CONFIG)

    doi = spec.collection("DOI")
    assert doi is not None
    assert doi.bundle.raw == "DOI-{doi}"
    assert doi.entry_id.raw == "DOI-{doi}"
    assert doi.id_field == "doi"
    assert doi.bundle_depth == 1
    assert doi.render_entry_id({"doi": "10.1002/smll.202311661"}) == "DOI-10.1002_smll.202311661"
    assert doi.render_bundle({"doi": "10.1234/a/b"}) == "DOI-10.1234_a_b"

    isbn = spec.collection("ISBN")
    assert isbn is not None
    assert isbn.id_field == "isbn"
    assert isbn.render_entry_id({"isbn": "978-0-12-457551-X"}) == "ISBN-978-0-12-457551-X"

    misc = spec.collection("Misc")
    assert misc is not None
    assert misc.id_field == "id"
    assert misc.render_entry_id({"id": "20261121T125651.861607Z"}) == "20261121T125651.861607Z"

    for video in ("Bilibili", "YouTube", "Vimeo"):
        col = spec.collection(video)
        assert col is not None
        assert col.id_field == "video_id"
        assert col.bundle_depth == 2
        assert col.entry_id.raw == "{video_id}"


# --------------------------------------------------------------------------- #
# Format rules and overrides
# --------------------------------------------------------------------------- #


def test_project_and_collection_format_rules() -> None:
    spec = parse_spec(DEFAULT_CONFIG)
    doi = spec.collection("DOI")
    bili = spec.collection("Bilibili")
    misc = spec.collection("Misc")
    vimeo = spec.collection("Vimeo")
    assert doi and bili and misc and vimeo

    # Strict calendar YYYY-MM-dd check
    assert doi.validate_field("captured", "2026-11-09") is None
    assert doi.validate_field("captured", "2026-02-30") is not None
    assert doi.validate_field("captured", "2026-13-01") is not None
    assert doi.validate_field("captured", "2026-11-09T10:00:00Z") is not None
    assert doi.validate_field("captured", 20261109) is not None

    # DOI overrides published to allow YYYY-MM and YYYY
    assert doi.validate_field("published", "2024-04-10") is None
    assert doi.validate_field("published", "2024-04") is None
    assert doi.validate_field("published", "2024") is None
    assert doi.validate_field("published", "2024-13") is not None

    # Bilibili overrides published and captured to allow zoned ISO-8601 datetimes
    assert bili.validate_field("published", "2026-11-05T18:25+08:00") is None
    assert bili.validate_field("published", "2026-11-05T18:25:00Z") is None
    assert bili.validate_field("published", "2026-11-05") is None
    assert bili.validate_field("captured", "2026-11-07T09:00+08:00") is None
    assert bili.validate_field("published", "2026-11-05T18:25") is not None

    # Misc vs SelfHosted id formats
    assert misc.validate_field("id", "20261121T125651.861607Z") is None
    assert misc.validate_field("id", "not-a-timestamp") is not None

    # Stage format
    assert doi.validate_field("stage", "library") is None
    assert doi.validate_field("stage", "draft") is not None


def test_template_matching_handles_underscores_and_vimeo_na() -> None:
    spec = parse_spec(DEFAULT_CONFIG)
    bili = spec.collection("Bilibili")
    vimeo = spec.collection("Vimeo")
    doi = spec.collection("DOI")
    assert bili and vimeo and doi

    fields = {
        "video_id": "BV1wJsb6JE3F",
        "authors": ["拉斯_特维德"],
        "published": "2026-11-19T12:00+08:00",
    }
    assert bili.bundle_matches("BV1wJsb6JE3F/拉斯_特维德_2026-11-19_未来10年普通人的财富机会", fields)
    assert not bili.bundle_matches("BV1wJsb6JE3F/别人_2026-11-19_标题", fields)
    assert not bili.bundle_matches("BV1wJsb6JE3F/拉斯_特维德_2026-11-19_", fields)
    assert not bili.bundle_matches("BV1wJsb6JE3F", fields)

    vimeo_fields = {"video_id": "570486331", "authors": ["Bruker"], "published": "unknown"}
    assert vimeo.bundle_matches("570486331/Bruker_NA_Thin-Films-Knowledge-Pack", vimeo_fields)
    assert vimeo.render_bundle(vimeo_fields, wildcard="Thin-Films-Knowledge-Pack") == "570486331/Bruker_NA_Thin-Films-Knowledge-Pack"

    assert doi.bundle_matches("DOI-10.48550_arXiv.2310.10042", {"doi": "10.48550/arxiv.2310.10042"})
    assert not doi.bundle_matches("DOI-10.48550_arXiv.2310.10042/extra", {"doi": "10.48550/arXiv.2310.10042"})


# --------------------------------------------------------------------------- #
# Validation and error reporting
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        ("[]", "top-level JSON value must be an object"),
        ("{}", "schema: missing required key"),
        ('{"schema": 2}', "schema: unsupported schema 2"),
        ('{"schema": true}', "schema: must be the integer 1"),
        ('{"schema": 1, "extra": 1}', "extra: unknown key"),
        ('{"schema": 1, "format": []}', "format: must be an object"),
        ('{"schema": 1, "format": {"doi": ""}}', "format.doi: format pattern must be nonempty"),
        ('{"schema": 1, "format": {"doi": "[unclosed"}}', "invalid regular expression"),
        ('{"schema": 1, "collections": []}', "collections: must be an object"),
        ('{"schema": 1, "collections": {"Nope": {}}}', "collections.Nope: unknown collection"),
        ('{"schema": 1, "collections": {"DOI": {"entry_id": "x"}}}', "collections.DOI.bundle: missing required key"),
        ('{"schema": 1, "collections": {"DOI": {"bundle": "x"}}}', "collections.DOI.entry_id: missing required key"),
        ('{"schema": 1, "collections": {"DOI": {"bundle": "x", "entry_id": "a/b"}}}', "entry_id must be a single segment"),
        ('{"schema": 1, "collections": {"DOI": {"bundle": "x", "entry_id": "{a}*"}}}', "'*' wildcard is not allowed"),
        ('{"schema": 1, "collections": {"DOI": {"bundle": "{a", "entry_id": "x"}}}', "unmatched"),
        ('{"schema": 1, "collections": {"DOI": {"bundle": "{123}", "entry_id": "x"}}}', "invalid placeholder"),
        ('{"schema": 1, "collections": {"DOI": {"bundle": "x/**", "entry_id": "x"}}}', "at most one '*'"),
        ('{"schema": 1, "collections": {"DOI": {"bundle": "x", "entry_id": "x", "encode": {"doi": ["", "_"]}}}}', "must be nonempty"),
        ('{"schema": 1, "collections": {"DOI": {"bundle": "x", "entry_id": "x", "required": [""]}}}', "must be a nonempty string"),
        ('{"schema": 1, "collections": {"DOI": {"bundle": "x", "entry_id": "x", "bogus": 1}}}', "collections.DOI.bogus: unknown key"),
    ],
)
def test_parse_spec_rejects_invalid_configs(doc: str, expected: str) -> None:
    with pytest.raises(SpecError, match=expected):
        parse_spec(doc)


def test_parse_spec_json_syntax_error_carries_line_and_path(tmp_path: Path) -> None:
    cfg = tmp_path / CONFIG_NAME
    cfg.write_text('{\n  "schema": 1,\n  bad json\n}\n', encoding="utf-8")
    with pytest.raises(SpecError) as excinfo:
        load_spec(tmp_path)
    err = excinfo.value
    assert err.path == cfg
    assert err.line == 3
    assert str(err).startswith(f"{cfg}:3: invalid JSON:")


def test_load_spec_defaults_only_when_absent(tmp_path: Path) -> None:
    spec = load_spec(tmp_path)
    assert spec.source == "default"
    assert spec.path is None

    (tmp_path / CONFIG_NAME).write_bytes(b"\xff\xfe")
    with pytest.raises(SpecError, match="invalid UTF-8"):
        load_spec(tmp_path)


def test_describe_round_trips_and_is_frozen() -> None:
    spec = parse_spec(DEFAULT_CONFIG, source="default")
    assert dataclasses.is_dataclass(spec)
    payload = spec.describe()
    reparsed = parse_spec(
        json.dumps(
            {
                "schema": payload["schema"],
                "format": payload["format"],
                "collections": payload["collections"],
            }
        )
    )
    assert reparsed.describe()["collections"] == payload["collections"]
    assert reparsed.describe()["format"] == payload["format"]


def test_default_doi_encode_handles_slash_colon_and_angle_brackets() -> None:
    spec = parse_spec(DEFAULT_CONFIG, source="default")
    doi_col = spec.collection("DOI")
    assert doi_col is not None
    assert doi_col.render_bundle(
        {"doi": "10.1002/1439-7641(20020315)3:3<276::AID-CPHC276>3.0.CO;2-A"}
    ) == "DOI-10.1002_1439-7641(20020315)3_3_276__AID-CPHC276_3.0.CO;2-A"
    assert doi_col.render_bundle(
        {"doi": "10.1023/B:JSFG.0000029237.70316.52"}
    ) == "DOI-10.1023_B_JSFG.0000029237.70316.52"
