"""Tests for the catalog configuration loader (``annex_library.spec``).

The contract lives in ``docs/CATALOG-CONFIG.md``; ``config.example.toml`` is
the adoption copy of the built-in ``DEFAULT_CONFIG``. Nothing here touches the
network or the filesystem outside ``tmp_path``.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from annex_library.catalog import COLLECTIONS
from annex_library.spec import (
    DEFAULT_CONFIG,
    FORMATS,
    CatalogSpec,
    SpecError,
    load_spec,
    parse_spec,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = REPO_ROOT / "config.example.toml"

COMMON_REQUIRED = ("title", "source", "url", "published", "captured", "stage", "tags")
DOI_REQUIRED = (*COMMON_REQUIRED, "authors", "version_type")
ISBN_REQUIRED = ("title", "source", "published", "captured", "stage", "tags", "authors")

MINIMAL_CONFIG = r"""schema = 1

[collections.DOI]

[[collections.DOI.bundles]]
pattern = '^DOI-(?P<identifier>10\.\d{4,}_.+)$'
format = "doi"
decode = { "_" = "/" }
field = "doi"
"""

VALID_BUNDLE = r"""[[collections.DOI.bundles]]
pattern = '^DOI-(?P<identifier>10\..+)$'
format = "doi"
field = "doi"
required = ["doi"]
label = "DOI-<identifier>"
"""

VALID_CONFIG = "schema = 1\n\n[collections.DOI]\n\n" + VALID_BUNDLE
PATTERN_LINE = r"pattern = '^DOI-(?P<identifier>10\..+)$'"


def rule_signature(spec: CatalogSpec) -> dict[str, object]:
    """Return a comparable (pattern-as-text) form of every collection rule."""
    return {
        name: {
            "required": collection.required,
            "bundles": tuple(
                (
                    rule.pattern.pattern,
                    rule.format,
                    rule.field,
                    rule.required,
                    rule.decode,
                    rule.label,
                )
                for rule in collection.bundles
            ),
        }
        for name, collection in spec.collections.items()
    }


# ---------------------------------------------------------------------------
# The built-in configuration
# ---------------------------------------------------------------------------


def test_default_spec_enables_every_collection() -> None:
    spec = parse_spec(DEFAULT_CONFIG, source="default")
    assert spec.schema == 1
    assert spec.source == "default"
    assert spec.path is None
    assert set(spec.collections) == set(COLLECTIONS)
    assert len(spec.collections) == 7
    for name in COLLECTIONS:
        assert spec.enabled(name)


def test_default_doi_has_three_bundle_rules() -> None:
    collection = parse_spec(DEFAULT_CONFIG).collection("DOI")
    assert collection is not None
    assert [rule.format for rule in collection.bundles] == ["doi", "pmid", "arxiv"]
    assert [rule.field for rule in collection.bundles] == ["doi", "pmid", "arxiv_id"]
    assert [rule.required for rule in collection.bundles] == [
        ("doi",),
        ("pmid",),
        ("arxiv_id",),
    ]
    assert [rule.label for rule in collection.bundles] == [
        "DOI-<DOI with / encoded as _>",
        "PMID-<digits>",
        "arXiv-<identifier>",
    ]


def test_default_required_fields_match_current_validation() -> None:
    spec = parse_spec(DEFAULT_CONFIG)
    doi = spec.collection("DOI")
    assert doi is not None
    assert doi.required == DOI_REQUIRED
    isbn = spec.collection("ISBN")
    assert isbn is not None
    assert isbn.required == ISBN_REQUIRED

    assert spec.required_for("DOI", "DOI-10.1017_CBO9780511811166") == (*DOI_REQUIRED, "doi")
    assert spec.required_for("DOI", "PMID-31415926") == (*DOI_REQUIRED, "pmid")
    assert spec.required_for("DOI", "arXiv-2101.00001v2") == (*DOI_REQUIRED, "arxiv_id")
    assert spec.required_for("ISBN", "ISBN-978-0-306-40615-7") == (*ISBN_REQUIRED, "isbn")
    assert spec.required_for("Misc", "20261121T101530.123456Z") == (*COMMON_REQUIRED, "id")
    for name in ("Bilibili", "YouTube", "Vimeo"):
        assert spec.required_for(name, "dQw4w9WgXcQ") == (*COMMON_REQUIRED, "video_id")
    assert spec.required_for("SelfHosted", "notes-2026.11") == COMMON_REQUIRED


def test_default_config_matches_the_example_file() -> None:
    default = parse_spec(DEFAULT_CONFIG, source="default")
    example = parse_spec(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    assert example.source == "file"
    assert example.path is None
    assert rule_signature(default) == rule_signature(example)


# ---------------------------------------------------------------------------
# load_spec
# ---------------------------------------------------------------------------


def test_load_spec_without_a_file_uses_the_defaults(tmp_path: Path) -> None:
    spec = load_spec(tmp_path)
    assert spec.source == "default"
    assert spec.path is None
    assert rule_signature(spec) == rule_signature(parse_spec(DEFAULT_CONFIG, source="default"))


def test_load_spec_reads_the_file_and_disables_missing_collections(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(MINIMAL_CONFIG, encoding="utf-8")

    spec = load_spec(tmp_path)
    assert spec.source == "file"
    assert spec.path == path
    assert spec.enabled("DOI")
    assert not spec.enabled("ISBN")
    assert spec.collection("ISBN") is None
    assert spec.match("ISBN", "ISBN-978-0-306-40615-7") is None
    assert spec.required_for("ISBN", "ISBN-978-0-306-40615-7") == ()
    assert spec.describe()["path"] == str(path)

    rule = spec.match("DOI", "DOI-10.1017_CBO9780511811166")
    assert rule is not None
    assert rule.identifier("DOI-10.1017_CBO9780511811166") == "10.1017/CBO9780511811166"


def test_load_spec_never_falls_back_when_the_file_is_invalid(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("schema = 2\n", encoding="utf-8")
    with pytest.raises(SpecError):
        load_spec(tmp_path)


def test_load_spec_reports_the_line_for_malformed_toml(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("schema = 1\n[collections.DOI\n", encoding="utf-8")
    with pytest.raises(SpecError) as caught:
        load_spec(tmp_path)
    error = caught.value
    assert error.path == path
    assert error.line == 2
    assert str(error).startswith(f"{path}:2: invalid TOML:")


def test_load_spec_wraps_read_errors(tmp_path: Path) -> None:
    (tmp_path / "config.toml").mkdir()
    with pytest.raises(SpecError) as caught:
        load_spec(tmp_path)
    assert str(caught.value).startswith(f"{tmp_path / 'config.toml'}:")


def test_load_spec_rejects_invalid_utf8(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_bytes(b"schema = 1\n\xff\n")
    with pytest.raises(SpecError) as caught:
        load_spec(tmp_path)
    assert "utf-8" in str(caught.value).casefold()


# ---------------------------------------------------------------------------
# Strict parsing
# ---------------------------------------------------------------------------

INVALID_DOCUMENTS = [
    pytest.param(
        "[collections.DOI]\n\n" + VALID_BUNDLE,
        "missing required key",
        id="missing-schema",
    ),
    pytest.param(
        VALID_CONFIG.replace("schema = 1", "schema = 2", 1),
        "unsupported schema 2",
        id="schema-2",
    ),
    pytest.param(
        VALID_CONFIG.replace("schema = 1", 'schema = "1"', 1),
        "must be the integer 1",
        id="schema-string",
    ),
    pytest.param(
        VALID_CONFIG.replace("schema = 1", "schema = true", 1),
        "must be the integer 1",
        id="schema-boolean",
    ),
    pytest.param(
        VALID_CONFIG.replace("schema = 1", "schema = 1\nextra = 1", 1),
        "extra: unknown top-level key",
        id="unknown-top-level-key",
    ),
    pytest.param(
        "schema = 1\ncollections = 3\n",
        "collections: must be a table",
        id="collections-not-a-table",
    ),
    pytest.param(
        "schema = 1\ncollections = { DOI = 3 }\n",
        "collections.DOI: must be a table",
        id="collection-not-a-table",
    ),
    pytest.param(
        VALID_CONFIG.replace("[collections.DOI]", "[collections.Books]").replace(
            "[collections.DOI.bundles]", "[collections.Books.bundles]"
        ),
        "unknown collection",
        id="unknown-collection",
    ),
    pytest.param(
        VALID_CONFIG.replace("[collections.DOI]\n", "[collections.DOI]\nextra = 1\n", 1),
        "collections.DOI.extra: unknown key",
        id="unknown-collection-key",
    ),
    pytest.param(
        "schema = 1\n[collections.DOI]\n",
        "at least one",
        id="collection-without-bundles",
    ),
    pytest.param(
        VALID_CONFIG.replace(VALID_BUNDLE, "bundles = 3\n"),
        "array of tables",
        id="bundles-not-an-array",
    ),
    pytest.param(
        VALID_CONFIG.replace(VALID_BUNDLE, "bundles = []\n"),
        "at least one",
        id="empty-bundles",
    ),
    pytest.param(
        VALID_CONFIG.replace(VALID_BUNDLE, "bundles = [3]\n"),
        "bundles[0]: must be a table",
        id="bundle-not-a-table",
    ),
    pytest.param(
        VALID_CONFIG.replace('format = "doi"', 'format = "doi"\nextra = 1', 1),
        "bundles[0].extra: unknown key",
        id="unknown-bundle-key",
    ),
    pytest.param(
        VALID_CONFIG.replace(PATTERN_LINE + "\n", "", 1),
        ".pattern: missing required key",
        id="missing-pattern",
    ),
    pytest.param(
        VALID_CONFIG.replace(PATTERN_LINE, "pattern = 3", 1),
        ".pattern: must be a string",
        id="pattern-not-a-string",
    ),
    pytest.param(
        VALID_CONFIG.replace(PATTERN_LINE, r"pattern = '^DOI-(?P<identifier>[0-9'", 1),
        "invalid regular expression",
        id="invalid-regex",
    ),
    pytest.param(
        VALID_CONFIG.replace(PATTERN_LINE, r"pattern = '^DOI-(?P<doi>10\..+)$'", 1),
        "(?P<identifier>",
        id="missing-identifier-group",
    ),
    pytest.param(
        VALID_CONFIG.replace('format = "doi"\n', "", 1),
        ".format: missing required key",
        id="missing-format",
    ),
    pytest.param(
        VALID_CONFIG.replace('format = "doi"', "format = 3", 1),
        ".format: must be a string",
        id="format-not-a-string",
    ),
    pytest.param(
        VALID_CONFIG.replace('format = "doi"', 'format = "nope"', 1),
        "unknown format 'nope'",
        id="unknown-format",
    ),
    pytest.param(
        VALID_CONFIG.replace('field = "doi"', 'field = ""', 1),
        ".field: must be a nonempty string",
        id="empty-field",
    ),
    pytest.param(
        VALID_CONFIG.replace('field = "doi"', "field = 3", 1),
        ".field: must be a nonempty string",
        id="field-not-a-string",
    ),
    pytest.param(
        VALID_CONFIG.replace('label = "DOI-<identifier>"', 'label = ""', 1),
        ".label: must be a nonempty string",
        id="empty-label",
    ),
    pytest.param(
        VALID_CONFIG.replace('label = "DOI-<identifier>"', "label = 3", 1),
        ".label: must be a nonempty string",
        id="label-not-a-string",
    ),
    pytest.param(
        VALID_CONFIG.replace('required = ["doi"]', 'required = "doi"', 1),
        "array of nonempty strings",
        id="required-not-an-array",
    ),
    pytest.param(
        VALID_CONFIG.replace('required = ["doi"]', 'required = ["doi", 3]', 1),
        ".required[1]: must be a nonempty string",
        id="required-bad-item",
    ),
    pytest.param(
        VALID_CONFIG.replace('required = ["doi"]', 'required = [""]', 1),
        ".required[0]: must be a nonempty string",
        id="required-empty-string",
    ),
    pytest.param(
        VALID_CONFIG.replace('field = "doi"', 'decode = "x"\nfield = "doi"', 1),
        "table of string keys and string values",
        id="decode-not-a-table",
    ),
    pytest.param(
        VALID_CONFIG.replace('field = "doi"', 'decode = { "_" = 3 }\nfield = "doi"', 1),
        ".decode._: value must be a string",
        id="decode-value-not-a-string",
    ),
    pytest.param(
        "schema = 1\nschema = 1\n",
        "invalid TOML",
        id="duplicate-key",
    ),
    pytest.param(
        "schema = 1\n[collections.DOI\n",
        "invalid TOML",
        id="malformed-toml",
    ),
]


@pytest.mark.parametrize(("document", "fragment"), INVALID_DOCUMENTS)
def test_invalid_configuration_raises_spec_error(document: str, fragment: str) -> None:
    with pytest.raises(SpecError) as caught:
        parse_spec(document)
    assert fragment in str(caught.value)


def test_spec_error_formats_its_location() -> None:
    error = SpecError("boom", path=Path("config.toml"), line=12)
    assert isinstance(error, ValueError)
    assert error.message == "boom"
    assert error.path == Path("config.toml")
    assert error.line == 12
    assert str(error) == "config.toml:12: boom"
    assert str(SpecError("boom", path=Path("config.toml"))) == "config.toml: boom"
    assert str(SpecError("boom")) == "boom"


# ---------------------------------------------------------------------------
# Bundle matching and decode
# ---------------------------------------------------------------------------


def test_default_doi_rules_capture_and_decode_identifiers() -> None:
    spec = parse_spec(DEFAULT_CONFIG)
    doi_rule = spec.match("DOI", "DOI-10.1017_CBO9780511811166")
    assert doi_rule is not None
    assert doi_rule.format == "doi"
    assert doi_rule.identifier("DOI-10.1017_CBO9780511811166") == "10.1017/CBO9780511811166"
    assert doi_rule.identifier("DOI-10.1017_A_B") == "10.1017/A_B"
    assert doi_rule.identifier("PMID-31415926") is None

    pmid_rule = spec.match("DOI", "PMID-31415926")
    assert pmid_rule is not None
    assert pmid_rule.format == "pmid"
    assert pmid_rule.identifier("PMID-31415926") == "31415926"

    arxiv_rule = spec.match("DOI", "arXiv-2101.00001v2")
    assert arxiv_rule is not None
    assert arxiv_rule.format == "arxiv"
    assert arxiv_rule.identifier("arXiv-2101.00001v2") == "2101.00001v2"


def test_bundle_patterns_are_fullmatches() -> None:
    spec = parse_spec(DEFAULT_CONFIG)
    assert spec.match("DOI", "DOI-10.1017_CBO9780511811166") is not None
    # A trailing suffix is part of the identifier, not a prefix/suffix match.
    suffixed = spec.match("DOI", "DOI-10.1017_CBO9780511811166-extra")
    assert suffixed is not None
    assert suffixed.identifier("DOI-10.1017_CBO9780511811166-extra") == (
        "10.1017/CBO9780511811166-extra"
    )
    assert spec.match("DOI", "XDOI-10.1017_CBO9780511811166") is None
    assert spec.match("DOI", "doi-10.1017_CBO9780511811166") is None
    assert spec.match("DOI", "PMID-12a") is None
    assert spec.match("DOI", "arXiv-hep-th/9901001") is None


def test_first_matching_bundle_rule_wins() -> None:
    spec = parse_spec(
        r"""schema = 1

[collections.Misc]

[[collections.Misc.bundles]]
pattern = '^(?P<identifier>a.*)$'
format = "segment"
label = "first"

[[collections.Misc.bundles]]
pattern = '^(?P<identifier>ab.*)$'
format = "segment"
label = "second"
"""
    )
    rule = spec.match("Misc", "abc")
    assert rule is not None
    assert rule.label == "first"


def test_decode_maps_every_key_once_in_order() -> None:
    spec = parse_spec(
        r"""schema = 1

[collections.Misc]

[[collections.Misc.bundles]]
pattern = '^X-(?P<identifier>a_b-c)$'
format = "segment"
decode = { "_" = "/", "-" = ":" }
"""
    )
    rule = spec.match("Misc", "X-a_b-c")
    assert rule is not None
    assert rule.identifier("X-a_b-c") == "a/b:c"


# ---------------------------------------------------------------------------
# Identifier formats
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "10.1017/CBO9780511811166",
        "10.1234/abc",
        "https://doi.org/10.1017/CBO9780511811166",
        "10.1017/CBO9780511811166-extra",
    ],
)
def test_doi_format_accepts(value: str) -> None:
    assert FORMATS["doi"].validate(value) is None


@pytest.mark.parametrize(
    "value",
    [
        "10.123/abc",
        "not-a-doi",
        "10.1017/",
        "10.1017/a//b",
        "",
    ],
)
def test_doi_format_rejects(value: str) -> None:
    assert FORMATS["doi"].validate(value) is not None


def test_doi_format_agreement_with_frontmatter() -> None:
    doi = FORMATS["doi"]
    assert doi.matches("10.1017/CBO9780511811166", "10.1017/CBO9780511811166")
    assert doi.matches("https://doi.org/10.1017/CBO9780511811166", "10.1017/CBO9780511811166")
    assert doi.matches("10.1017/cbo9780511811166", "10.1017/CBO9780511811166")
    assert not doi.matches("10.1017/OTHER", "10.1017/CBO9780511811166")
    assert not doi.matches("", "10.1017/CBO9780511811166")
    assert not doi.matches(None, "10.1017/CBO9780511811166")


def test_doi_bundle_with_an_invalid_suffix_fails_format_validation() -> None:
    spec = parse_spec(DEFAULT_CONFIG)
    rule = spec.match("DOI", "DOI-10.1017_CBO9780511811166/")
    assert rule is not None
    identifier = rule.identifier("DOI-10.1017_CBO9780511811166/")
    assert identifier == "10.1017/CBO9780511811166/"
    assert FORMATS["doi"].validate(identifier) is not None


def test_pmid_format() -> None:
    pmid = FORMATS["pmid"]
    assert pmid.validate("31415926") is None
    assert pmid.validate("") is not None
    assert pmid.validate("31415a") is not None
    assert pmid.matches(31415926, "31415926")
    assert not pmid.matches("31415926", "31415927")


def test_arxiv_format() -> None:
    arxiv = FORMATS["arxiv"]
    assert arxiv.validate("2101.00001v2") is None
    assert arxiv.validate("") is not None
    assert arxiv.validate("hep-th/9901001") is not None
    assert arxiv.matches("2101.00001V2", "2101.00001v2")
    assert not arxiv.matches("2101.00001", "2101.00002")


@pytest.mark.parametrize(
    "value",
    [
        "978-0-306-40615-7",
        "9780306406157",
        "0-306-40615-2",
        "0306406152",
        "080442957X",
        "080442957x",
    ],
)
def test_isbn_format_accepts_10_and_13_digits(value: str) -> None:
    assert FORMATS["isbn"].validate(value) is None


@pytest.mark.parametrize(
    "value",
    [
        "978-0-306-40615-8",
        "0306406153",
        "123",
        "",
        "978030640615",
    ],
)
def test_isbn_format_rejects_bad_lengths_and_checksums(value: str) -> None:
    assert FORMATS["isbn"].validate(value) is not None


def test_isbn_format_compares_digits_only() -> None:
    isbn = FORMATS["isbn"]
    assert isbn.matches("978-0-306-40615-7", "9780306406157")
    assert isbn.matches("0-306-40615-2", "0306406152")
    assert not isbn.matches("978-0-306-40615-7", "9780306406158")
    assert not isbn.matches("", "9780306406157")


def test_timestamp_format() -> None:
    timestamp = FORMATS["timestamp"]
    assert timestamp.validate("20261121T101530.123456Z") is None
    for value in (
        "2026-11-21T10:15:30Z",
        "20261121T101530Z",
        "20261121T101530.12345Z",
        "20261121T101530.123456",
        "20261121T101530.123456+00:00",
        "20261121T101530.123456Z\n",
        "",
    ):
        assert timestamp.validate(value) is not None
    assert timestamp.matches("20261121T101530.123456Z", "20261121T101530.123456Z")
    assert not timestamp.matches("20261121T101530.123456Z", "20261121T101530.123457Z")


@pytest.mark.parametrize("name", ["video_id", "segment"])
def test_path_segment_formats(name: str) -> None:
    fmt = FORMATS[name]
    assert fmt.validate("dQw4w9WgXcQ") is None
    assert fmt.validate("notes-2026.11") is None
    for value in ("", "a/b", "a\\b", "a b", "a\tb", "a\nb", "a\x00b"):
        assert fmt.validate(value) is not None
    assert fmt.matches("dQw4w9WgXcQ", "dQw4w9WgXcQ")
    assert not fmt.matches("dQw4w9WgXcQ", "other")


def test_default_collections_use_their_formats() -> None:
    spec = parse_spec(DEFAULT_CONFIG)
    isbn = spec.match("ISBN", "ISBN-978-0-306-40615-7")
    assert isbn is not None
    assert isbn.format == "isbn"
    assert isbn.identifier("ISBN-978-0-306-40615-7") == "978-0-306-40615-7"

    misc = spec.match("Misc", "20261121T101530.123456Z")
    assert misc is not None
    assert misc.format == "timestamp"
    assert misc.field == "id"

    for name, bundle in (
        ("Bilibili", "BV1xx411c7mD"),
        ("YouTube", "dQw4w9WgXcQ"),
        ("Vimeo", "76979871"),
    ):
        rule = spec.match(name, bundle)
        assert rule is not None
        assert rule.format == "video_id"
        assert rule.identifier(bundle) == bundle

    self_hosted = spec.match("SelfHosted", "notes-2026.11")
    assert self_hosted is not None
    assert self_hosted.format == "segment"


# ---------------------------------------------------------------------------
# Required fields and description
# ---------------------------------------------------------------------------


def test_required_for_unions_collection_and_bundle_rules() -> None:
    spec = parse_spec(
        r"""schema = 1

[collections.Misc]
required = ["title", "id"]

[[collections.Misc.bundles]]
pattern = '^(?P<identifier>.+)$'
format = "segment"
required = ["id", "source"]
"""
    )
    assert spec.required_for("Misc", "anything") == ("title", "id", "source")


def test_required_for_unmatched_bundle_is_the_collection_list() -> None:
    spec = parse_spec(DEFAULT_CONFIG)
    assert spec.required_for("DOI", "Bogus-1") == DOI_REQUIRED


def test_describe_is_json_friendly_and_lists_rules() -> None:
    spec = parse_spec(DEFAULT_CONFIG, source="default")
    described = spec.describe()

    assert json.loads(json.dumps(described)) == described
    assert described["source"] == "default"
    assert described["path"] is None
    assert described["schema"] == 1
    assert list(described["collections"]) == list(spec.collections)

    doi = described["collections"]["DOI"]
    assert doi["required"] == list(DOI_REQUIRED)
    assert len(doi["bundles"]) == 3
    assert doi["bundles"][0] == {
        "pattern": r"^DOI-(?P<identifier>10\.\d{4,}_.+)$",
        "format": "doi",
        "field": "doi",
        "required": ["doi"],
        "label": "DOI-<DOI with / encoded as _>",
    }


def test_describe_reports_the_file_path(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(MINIMAL_CONFIG, encoding="utf-8")
    described = load_spec(tmp_path).describe()
    assert described["source"] == "file"
    assert described["path"] == str(path)


# ---------------------------------------------------------------------------
# Immutability
# ---------------------------------------------------------------------------


def test_spec_objects_are_frozen() -> None:
    spec = parse_spec(DEFAULT_CONFIG)
    with pytest.raises(dataclasses.FrozenInstanceError):
        spec.source = "file"  # type: ignore[misc]
    collection = spec.collection("DOI")
    assert collection is not None
    with pytest.raises(dataclasses.FrozenInstanceError):
        collection.name = "X"  # type: ignore[misc]
    rule = collection.bundles[0]
    with pytest.raises(dataclasses.FrozenInstanceError):
        rule.format = "pmid"  # type: ignore[misc]
