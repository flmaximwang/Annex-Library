"""Tests for the schema 2 catalog configuration loader (``annex_library.spec``)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

import annex_library.spec as spec_module
from annex_library.auto_id import AutoIdSpec
from annex_library.spec import (
    CONFIG_NAME,
    CatalogSpec,
    SpecError,
    load_spec,
    parse_spec,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = REPO_ROOT / "config.example.json"


def example_spec() -> CatalogSpec:
    return parse_spec(
        EXAMPLE_CONFIG.read_text(encoding="utf-8"),
        source="file",
        path=EXAMPLE_CONFIG,
    )


def collection_doc(name: str, collection: dict) -> str:
    return json.dumps({"schema": 2, "collections": {name: collection}})


# --------------------------------------------------------------------------- #
# Schema 2 example config
# --------------------------------------------------------------------------- #


def test_config_example_json_parses_and_round_trips_verbatim() -> None:
    assert EXAMPLE_CONFIG.is_file()
    raw = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    spec = example_spec()
    assert spec.schema == 2
    assert spec.source == "file"
    assert spec.path == EXAMPLE_CONFIG
    payload = spec.describe()
    assert payload["schema"] == 2
    assert payload["format"] == raw["format"]
    assert payload["collections"] == raw["collections"]
    for name, raw_collection in raw["collections"].items():
        assert set(payload["collections"][name]) == set(raw_collection)


def test_default_config_is_no_longer_exported() -> None:
    assert not hasattr(spec_module, "DEFAULT_CONFIG")
    assert "DEFAULT_CONFIG" not in spec_module.__dict__
    with pytest.raises(ImportError):
        exec("from annex_library.spec import DEFAULT_CONFIG", {})


def test_example_collection_templates_and_id_fields() -> None:
    spec = example_spec()

    doi = spec.collection("DOI")
    assert doi is not None
    assert doi.bundle.raw == "DOI-{doi}"
    assert doi.entry_id.raw == "DOI-{doi}"
    assert doi.id_field == "doi"
    assert doi.bundle_depth == 1
    assert doi.classification == "doi"
    assert doi.kind == "paper"
    assert doi.case_insensitive is True
    assert doi.auto_id is None
    assert doi.assets_dir is None
    assert doi.render_entry_id({"doi": "10.1002/smll.202311661"}) == "DOI-10.1002_smll.202311661"
    assert doi.render_bundle({"doi": "10.1234/a/b"}) == "DOI-10.1234_a_b"

    isbn = spec.collection("ISBN")
    assert isbn is not None
    assert isbn.id_field == "isbn"
    assert isbn.classification == "isbn"
    assert isbn.kind == "book"
    assert isbn.render_entry_id({"isbn": "978-0-12-457551-X"}) == "ISBN-978-0-12-457551-X"

    misc = spec.collection("Misc")
    assert misc is not None
    assert misc.id_field == "id"
    assert misc.auto_id == AutoIdSpec(template="utc_timestamp", field="id")
    assert misc.assets_dir == "assets"
    assert misc.kind == "misc-note"
    assert misc.render_entry_id({"id": "20261121T125651.861607Z"}) == "20261121T125651.861607Z"

    for video in ("Bilibili", "YouTube", "Vimeo"):
        col = spec.collection(video)
        assert col is not None
        assert col.id_field == "video_id"
        assert col.bundle_depth == 2
        assert col.entry_id.raw == "{video_id}"
        assert col.assets_dir == "assets"
        assert col.kind == "video-summary"


# --------------------------------------------------------------------------- #
# Format rules and overrides
# --------------------------------------------------------------------------- #


def test_project_and_collection_format_rules() -> None:
    spec = example_spec()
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
    spec = example_spec()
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


def test_default_doi_encode_handles_slash_colon_and_angle_brackets() -> None:
    spec = example_spec()
    doi_col = spec.collection("DOI")
    assert doi_col is not None
    assert doi_col.render_bundle(
        {"doi": "10.1002/1439-7641(20020315)3:3<276::AID-CPHC276>3.0.CO;2-A"}
    ) == "DOI-10.1002_1439-7641(20020315)3_3_276__AID-CPHC276_3.0.CO;2-A"
    assert doi_col.render_bundle(
        {"doi": "10.1023/B:JSFG.0000029237.70316.52"}
    ) == "DOI-10.1023_B_JSFG.0000029237.70316.52"


# --------------------------------------------------------------------------- #
# Schema validation
# --------------------------------------------------------------------------- #


def test_schema_1_points_at_migration_tool() -> None:
    with pytest.raises(SpecError) as caught:
        parse_spec('{"schema": 1}')
    message = str(caught.value)
    assert "schema: unsupported schema 1; expected 2" in message
    assert "migration/config/1-to-2/" in message


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        ('{"schema": 3}', "schema: unsupported schema 3; expected 2"),
        ('{"schema": 0}', "schema: unsupported schema 0; expected 2"),
        ('{"schema": true}', "schema: must be the integer 2"),
        ('{"schema": "2"}', "schema: must be the integer 2"),
        ('{"schema": null}', "schema: must be the integer 2"),
        ("{}", "schema: missing required key"),
    ],
)
def test_unsupported_or_missing_schema_is_rejected(doc: str, expected: str) -> None:
    with pytest.raises(SpecError, match=expected):
        parse_spec(doc)


# --------------------------------------------------------------------------- #
# Collection names
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["Cheatsheet", "Ops", "Notes-2026", "笔记", "café"])
def test_arbitrary_custom_collection_names_are_accepted(name: str) -> None:
    doc = collection_doc(name, {"bundle": "x", "entry_id": "x"})
    spec = parse_spec(doc)
    assert list(spec.collections) == [name]
    assert spec.enabled(name)
    assert spec.collection(name) is not None


@pytest.mark.parametrize(
    "name",
    [
        "",
        "  ",
        "a/b",
        "a\\b",
        ".",
        "..",
        ".hidden",
        "config.json",
        " Ops",
        "Ops ",
        "bad\x00name",
    ],
)
def test_invalid_collection_names_are_rejected(name: str) -> None:
    doc = collection_doc(name, {"bundle": "x", "entry_id": "x"})
    with pytest.raises(SpecError, match="invalid collection name"):
        parse_spec(doc)


@pytest.mark.parametrize(("first", "second"), [("Ops", "ops"), ("DOI", "doi"), ("Books", "BOOKS")])
def test_case_insensitive_duplicate_collection_names_are_rejected(
    first: str, second: str
) -> None:
    doc = json.dumps(
        {
            "schema": 2,
            "collections": {
                first: {"bundle": "x", "entry_id": "x"},
                second: {"bundle": "y", "entry_id": "y"},
            },
        }
    )
    with pytest.raises(SpecError) as caught:
        parse_spec(doc)
    message = str(caught.value)
    assert f"duplicate collection name colliding with {first!r}" in message


# --------------------------------------------------------------------------- #
# Optional collection keys
# --------------------------------------------------------------------------- #


def test_optional_collection_keys_default_without_name_magic() -> None:
    doc = json.dumps(
        {
            "schema": 2,
            "collections": {
                "DOI": {"bundle": "DOI-{doi}", "entry_id": "DOI-{doi}"},
                "Misc": {"bundle": "{id}", "entry_id": "{id}"},
            },
        }
    )
    spec = parse_spec(doc)
    for name in ("DOI", "Misc"):
        col = spec.collection(name)
        assert col is not None
        assert col.classification is None
        assert col.auto_id is None
        assert col.assets_dir is None
        assert col.kind is None
        assert col.case_insensitive is False
        assert col.to_json() == {
            "bundle": col.bundle.raw,
            "entry_id": col.entry_id.raw,
            "required": [],
        }


def test_optional_collection_keys_accept_explicit_null_defaults() -> None:
    doc = collection_doc(
        "Ops",
        {
            "bundle": "x",
            "entry_id": "{id}",
            "classification": None,
            "auto_id": None,
            "assets_dir": None,
            "kind": None,
            "case_insensitive": None,
        },
    )
    spec = parse_spec(doc)
    col = spec.collection("Ops")
    assert col is not None
    assert col.classification is None
    assert col.auto_id is None
    assert col.assets_dir is None
    assert col.kind is None
    assert col.case_insensitive is False


def test_optional_collection_keys_parse_and_serialize() -> None:
    raw_auto_id = {
        "template": "{slug}-{seq:3}",
        "field": "work_id",
        "allow_explicit": False,
        "timezone": "local",
    }
    doc = collection_doc(
        "Papers",
        {
            "bundle": "Paper-{doi}",
            "entry_id": "Paper-{doi}",
            "classification": "doi",
            "auto_id": raw_auto_id,
            "assets_dir": "assets/figures",
            "kind": " paper ",
            "case_insensitive": True,
            "encode": {"doi": [["/", "_"]]},
            "required": ["doi", "title"],
            "format": {"published": "YYYY-MM-dd"},
        },
    )
    spec = parse_spec(doc)
    col = spec.collection("Papers")
    assert col is not None
    assert col.classification == "doi"
    assert col.auto_id == AutoIdSpec(
        template="{slug}-{seq:3}",
        field="work_id",
        allow_explicit=False,
        timezone="local",
    )
    assert col.assets_dir == "assets/figures"
    assert col.kind == "paper"
    assert col.case_insensitive is True
    assert col.to_json() == {
        "bundle": "Paper-{doi}",
        "entry_id": "Paper-{doi}",
        "classification": "doi",
        "auto_id": raw_auto_id,
        "assets_dir": "assets/figures",
        "kind": "paper",
        "case_insensitive": True,
        "encode": {"doi": ["/", "_"]},
        "required": ["doi", "title"],
        "format": {"published": "YYYY-MM-dd"},
    }
    reparsed = parse_spec(collection_doc("Papers", col.to_json()))
    assert reparsed.describe()["collections"] == spec.describe()["collections"]


@pytest.mark.parametrize(
    ("entry_id", "raw_auto_id", "expected_json"),
    [
        ("{id}", "utc_timestamp", "utc_timestamp"),
        ("{id}", "YYYY-MM-DD", "YYYY-MM-DD"),
        ("{id}", {"template": "YYYY-MM-DD"}, "YYYY-MM-DD"),
        ("{id}", {"template": "YYYY-MM-DD", "field": "id"}, "YYYY-MM-DD"),
        (
            "{id}",
            {"template": "YYYY-MM-DD", "field": "work_id"},
            {
                "template": "YYYY-MM-DD",
                "field": "work_id",
                "allow_explicit": True,
                "timezone": "utc",
            },
        ),
        (
            "{id}",
            {"template": "{seq:3}", "allow_explicit": False, "timezone": "local"},
            {
                "template": "{seq:3}",
                "field": "id",
                "allow_explicit": False,
                "timezone": "local",
            },
        ),
        ("Paper-{doi}", {"template": "{slug}", "field": "doi"}, "{slug}"),
    ],
)
def test_auto_id_shorthand_and_object_forms_round_trip(
    entry_id: str, raw_auto_id: object, expected_json: object
) -> None:
    collection = {"bundle": "x", "entry_id": entry_id, "auto_id": raw_auto_id}
    spec = parse_spec(collection_doc("Ops", collection))
    col = spec.collection("Ops")
    assert col is not None
    assert col.auto_id is not None
    assert col.to_json()["auto_id"] == expected_json
    reparsed = parse_spec(collection_doc("Ops", col.to_json()))
    assert reparsed.describe()["collections"] == spec.describe()["collections"]


def test_auto_id_shorthand_requires_entry_id_placeholder() -> None:
    doc = collection_doc(
        "Ops",
        {"bundle": "x", "entry_id": "fixed", "auto_id": "utc_timestamp"},
    )
    with pytest.raises(SpecError, match="default field must be a valid identifier"):
        parse_spec(doc)


@pytest.mark.parametrize("value", ["", None])
def test_assets_dir_empty_and_null_normalize_to_none(value: object) -> None:
    doc = collection_doc(
        "Ops", {"bundle": "x", "entry_id": "{id}", "assets_dir": value}
    )
    spec = parse_spec(doc)
    col = spec.collection("Ops")
    assert col is not None
    assert col.assets_dir is None
    assert "assets_dir" not in col.to_json()


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"classification": "bogus"}, "unknown classification 'bogus'; expected one of doi, isbn"),
        ({"classification": "DOI"}, "unknown classification 'DOI'; expected one of doi, isbn"),
        ({"classification": 1}, "unknown classification 1; expected one of doi, isbn"),
        ({"classification": ["doi"]}, "unknown classification"),
        ({"auto_id": {"template": ""}}, "template must be a nonempty string"),
        ({"auto_id": "a/b"}, "must not contain"),
        ({"auto_id": 123}, "must be a template string or an object"),
        ({"auto_id": {"template": "YYYY", "bogus": 1}}, "unknown key 'bogus'"),
        ({"auto_id": {"template": "YYYY", "timezone": "mars"}}, "timezone must be 'utc' or 'local'"),
        (
            {"auto_id": {"template": "YYYY", "allow_explicit": "yes"}},
            "allow_explicit must be a boolean",
        ),
        (
            {"auto_id": {"template": "YYYY", "field": "not an id"}},
            "field must be a valid identifier",
        ),
        ({"assets_dir": "/assets"}, "invalid assets_dir"),
        ({"assets_dir": "assets/"}, "invalid assets_dir"),
        ({"assets_dir": "a\\b"}, "invalid assets_dir"),
        ({"assets_dir": "bad\x00name"}, "invalid assets_dir"),
        ({"assets_dir": "   "}, "invalid assets_dir"),
        ({"assets_dir": " assets"}, "invalid assets_dir"),
        ({"assets_dir": "assets "}, "invalid assets_dir"),
        ({"assets_dir": "a//b"}, "invalid assets_dir"),
        ({"assets_dir": "."}, "invalid assets_dir"),
        ({"assets_dir": ".."}, "invalid assets_dir"),
        ({"assets_dir": "a/./b"}, "invalid assets_dir"),
        ({"assets_dir": "a/../b"}, "invalid assets_dir"),
        ({"assets_dir": 123}, "invalid assets_dir"),
        ({"kind": ""}, "kind: must be a nonempty string"),
        ({"kind": "   "}, "kind: must be a nonempty string"),
        ({"kind": 7}, "kind: must be a nonempty string"),
        ({"case_insensitive": 0}, "case_insensitive: must be a boolean"),
        ({"case_insensitive": 1}, "case_insensitive: must be a boolean"),
        ({"case_insensitive": "true"}, "case_insensitive: must be a boolean"),
        ({"case_insensitive": []}, "case_insensitive: must be a boolean"),
    ],
)
def test_optional_collection_keys_reject_bad_values(
    extra: dict, expected: str
) -> None:
    collection = {"bundle": "x", "entry_id": "{id}", **extra}
    with pytest.raises(SpecError, match=expected):
        parse_spec(collection_doc("Ops", collection))


def test_bundle_matches_uses_case_insensitive_flag() -> None:
    doc = json.dumps(
        {
            "schema": 2,
            "collections": {
                "DOI": {"bundle": "DOI-{id}", "entry_id": "{id}"},
                "Books": {
                    "bundle": "Book-{isbn}",
                    "entry_id": "{isbn}",
                    "case_insensitive": True,
                },
            },
        }
    )
    spec = parse_spec(doc)
    doi = spec.collection("DOI")
    books = spec.collection("Books")
    assert doi and books

    assert doi.case_insensitive is False
    assert doi.bundle_matches("DOI-ABC", {"id": "ABC"})
    assert not doi.bundle_matches("doi-abc", {"id": "ABC"})

    assert books.case_insensitive is True
    assert books.bundle_matches("book-978-0", {"isbn": "978-0"})
    assert books.bundle_matches("BOOK-978-0", {"isbn": "978-0"})
    assert not books.bundle_matches("book-978-1", {"isbn": "978-0"})


# --------------------------------------------------------------------------- #
# Validation and error reporting
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        ("[]", "top-level JSON value must be an object"),
        ("{}", "schema: missing required key"),
        ('{"schema": 1}', "migration/config/1-to-2/"),
        ('{"schema": 2, "extra": 1}', "extra: unknown key"),
        ('{"schema": 2, "format": []}', "format: must be an object"),
        ('{"schema": 2, "format": {"doi": ""}}', "format.doi: format pattern must be nonempty"),
        ('{"schema": 2, "format": {"doi": "[unclosed"}}', "invalid regular expression"),
        ('{"schema": 2, "collections": []}', "collections: must be an object"),
        ('{"schema": 2, "collections": {"": {}}}', "invalid collection name"),
        (
            '{"schema": 2, "collections": {"Ops": {"entry_id": "x"}}}',
            "collections.Ops.bundle: missing required key",
        ),
        (
            '{"schema": 2, "collections": {"Ops": {"bundle": "x"}}}',
            "collections.Ops.entry_id: missing required key",
        ),
        (
            '{"schema": 2, "collections": {"Ops": {"bundle": "x", "entry_id": "a/b"}}}',
            "entry_id must be a single segment",
        ),
        (
            '{"schema": 2, "collections": {"Ops": {"bundle": "x", "entry_id": "{a}*"}}}',
            r"'\*' wildcard is not allowed",
        ),
        (
            '{"schema": 2, "collections": {"Ops": {"bundle": "{a", "entry_id": "x"}}}',
            "unmatched",
        ),
        (
            '{"schema": 2, "collections": {"Ops": {"bundle": "{123}", "entry_id": "x"}}}',
            "invalid placeholder",
        ),
        (
            '{"schema": 2, "collections": {"Ops": {"bundle": "x/**", "entry_id": "x"}}}',
            r"at most one '\*'",
        ),
        (
            '{"schema": 2, "collections": {"Ops": {"bundle": "x", "entry_id": "x", "encode": {"doi": ["", "_"]}}}}',
            "must be nonempty",
        ),
        (
            '{"schema": 2, "collections": {"Ops": {"bundle": "x", "entry_id": "x", "required": [""]}}}',
            "must be a nonempty string",
        ),
        (
            '{"schema": 2, "collections": {"Ops": {"bundle": "x", "entry_id": "x", "bogus": 1}}}',
            "collections.Ops.bogus: unknown key",
        ),
    ],
)
def test_parse_spec_rejects_invalid_configs(doc: str, expected: str) -> None:
    with pytest.raises(SpecError, match=expected):
        parse_spec(doc)


def test_parse_spec_json_syntax_error_carries_line_and_path(tmp_path: Path) -> None:
    cfg = tmp_path / CONFIG_NAME
    cfg.write_text('{\n  "schema": 2,\n  bad json\n}\n', encoding="utf-8")
    with pytest.raises(SpecError) as excinfo:
        load_spec(tmp_path)
    err = excinfo.value
    assert err.path == cfg
    assert err.line == 3
    assert str(err).startswith(f"{cfg}:3: invalid JSON:")


def test_load_spec_missing_config_json_fails_loudly(tmp_path: Path) -> None:
    with pytest.raises(SpecError) as caught:
        load_spec(tmp_path)
    err = caught.value
    assert err.path == tmp_path / CONFIG_NAME
    assert "config.json" in str(err)
    assert "schema 2" in str(err)


def test_load_spec_reads_valid_config_json(tmp_path: Path) -> None:
    cfg = tmp_path / CONFIG_NAME
    cfg.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    spec = load_spec(tmp_path)
    assert spec.schema == 2
    assert spec.source == "file"
    assert spec.path == cfg
    assert spec.describe()["collections"] == example_spec().describe()["collections"]


def test_load_spec_rejects_invalid_utf8(tmp_path: Path) -> None:
    (tmp_path / CONFIG_NAME).write_bytes(b"\xff\xfe")
    with pytest.raises(SpecError, match="invalid UTF-8"):
        load_spec(tmp_path)


def test_describe_round_trips_and_is_frozen() -> None:
    spec = example_spec()
    assert dataclasses.is_dataclass(spec)
    with pytest.raises(dataclasses.FrozenInstanceError):
        spec.schema = 1  # type: ignore[misc]
    payload = spec.describe()
    assert payload["schema"] == 2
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
