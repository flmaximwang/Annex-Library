"""Standard ``quotes`` metadata structure and date-based expired-quote checks."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from annex_library import cli
from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.spec import load_spec
from annex_library.tool_table import TOOL_BY_NAME, parse_cli_args
from annex_library.tools import (
    ToolError,
    annex_lib_check,
    annex_lib_edit,
    annex_lib_save,
    annex_lib_search,
)
from annex_library.validation import check_catalog, validate_metadata
from tests.fixtures import _run, _write, _write_json

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG = REPO_ROOT / "presets" / "catalog"
BUNDLE = "Products/acme/heparin"
META_PATH = f"{BUNDLE}/metadata.json"


def _quote(**overrides: object) -> dict:
    quote: dict[str, object] = {
        "currency": "CNY",
        "unit_price": 1280.0,
        "spec": "100 mg",
        "tax_included": True,
        "quoted_date": "2026-12-01",
        "source": "vendor email 2026-12-01",
    }
    quote.update(overrides)
    return quote


def _without(mapping: dict, *keys: str) -> dict:
    return {key: value for key, value in mapping.items() if key not in keys}


def _fields(**overrides: object) -> dict:
    fields: dict[str, object] = {
        "vendor": "acme",
        "id": "heparin",
        "title": "Heparin sodium",
        "captured": "2026-12-01",
        "stage": "library",
        "tags": ["reagent"],
        "quotes": [_quote()],
    }
    fields.update(overrides)
    return fields


def _product_meta(**overrides: object) -> dict:
    metadata: dict[str, object] = {
        "collection": "Products",
        "vendor": "acme",
        "id": "heparin",
        "title": "Heparin sodium",
        "quotes": [_quote()],
    }
    metadata.update(overrides)
    return metadata


def _catalog_config() -> dict:
    docs = [
        json.loads((CATALOG / f"{name}.json").read_text(encoding="utf-8"))
        for name in ("Vendors", "Products", "Services")
    ]
    return {
        "schema": docs[0]["schema"],
        "format": docs[0]["format"],
        "collections": {
            name: collection
            for doc in docs
            for name, collection in doc["collections"].items()
        },
    }


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "Library"
    root.mkdir()
    _run(root, "init", "-q", ".")
    _write(root, ".gitattributes", "* annex.largefiles=nothing\n")
    _write_json(root, "config.json", _catalog_config())
    _write(root, "README.md", "# Quotes fixture\n")
    _run(root, "add", ".gitattributes", "config.json", "README.md")
    _run(root, "commit", "-qm", "fixture: catalog config")
    return root


def _manager(root: Path, tmp_path: Path) -> IndexManager:
    return IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)


def _version(manager: IndexManager, title: str) -> dict:
    works = annex_lib_search(manager, title=title)["works"]
    assert works, f"no indexed work for {title!r}"
    return works[0]["versions"][0]


# --------------------------------------------------------------------------- #
# Standard quotes structure
# --------------------------------------------------------------------------- #


def test_valid_quotes_pass_validation_save_edit_and_check(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    extra_quote = _quote(
        sku="H-100",
        moq=2,
        lead_time="2 weeks",
        notes="bulk pricing",
        vendor="Acme",
        valid_until=None,
    )
    assert (
        validate_metadata(
            BUNDLE,
            "Products",
            _fields(quotes=[extra_quote]),
            spec=spec,
            as_of="2026-12-15",
        )
        == []
    )
    # Quotes are validated in any collection whenever the field is present.
    assert (
        validate_metadata(
            "Vendors/acme",
            "Vendors",
            _fields(quotes=[_quote()]),
            spec=spec,
            as_of="2026-12-15",
        )
        == []
    )

    manager = _manager(root, tmp_path)
    saved = annex_lib_save(
        manager,
        metadata=_product_meta(quotes=[extra_quote]),
        request_id="save-valid-quotes",
    )
    assert saved["status"] == "committed"

    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert stored["quotes"][0]["sku"] == "H-100"
    assert stored["quotes"][0]["moq"] == 2
    assert stored["quotes"][0]["lead_time"] == "2 weeks"
    assert stored["quotes"][0]["notes"] == "bulk pricing"
    assert stored["quotes"][0]["vendor"] == "Acme"

    version = _version(manager, "Heparin sodium")
    edited = annex_lib_edit(
        manager,
        path=version["record_path"],
        revision=version["revision"],
        field_updates={"title": "Heparin sodium revised"},
        request_id="edit-valid-quotes",
    )
    assert edited["status"] == "committed"

    result = annex_lib_check(manager, path=BUNDLE, as_of="2026-12-15")
    assert set(result) == {"path", "ok", "diagnostics", "config"}
    assert result["ok"] is True
    assert result["diagnostics"] == []


INVALID_QUOTE_CASES = [
    ("quotes-not-list", {"quotes": {"currency": "CNY"}}, "quotes"),
    ("item-not-object", {"quotes": ["CNY 10"]}, "quotes[0]"),
    ("missing-currency", {"quotes": [_without(_quote(), "currency")]}, "currency"),
    ("missing-unit-price", {"quotes": [_without(_quote(), "unit_price")]}, "unit_price"),
    ("missing-spec", {"quotes": [_without(_quote(), "spec")]}, "spec"),
    ("missing-tax-included", {"quotes": [_without(_quote(), "tax_included")]}, "tax_included"),
    ("missing-quoted-date", {"quotes": [_without(_quote(), "quoted_date")]}, "quoted_date"),
    ("missing-source", {"quotes": [_without(_quote(), "source")]}, "source"),
    ("currency-lowercase", {"quotes": [_quote(currency="cny")]}, "currency"),
    ("currency-too-short", {"quotes": [_quote(currency="US")]}, "currency"),
    ("currency-too-long", {"quotes": [_quote(currency="USDD")]}, "currency"),
    ("currency-not-string", {"quotes": [_quote(currency=123)]}, "currency"),
    ("unit-price-negative", {"quotes": [_quote(unit_price=-1)]}, "unit_price"),
    ("unit-price-bool", {"quotes": [_quote(unit_price=True)]}, "unit_price"),
    ("unit-price-string", {"quotes": [_quote(unit_price="12.5")]}, "unit_price"),
    ("unit-price-nan", {"quotes": [_quote(unit_price=float("nan"))]}, "unit_price"),
    ("unit-price-inf", {"quotes": [_quote(unit_price=float("inf"))]}, "unit_price"),
    ("spec-blank", {"quotes": [_quote(spec="   ")]}, "spec"),
    ("spec-not-string", {"quotes": [_quote(spec=100)]}, "spec"),
    ("tax-included-string", {"quotes": [_quote(tax_included="true")]}, "tax_included"),
    ("tax-included-int", {"quotes": [_quote(tax_included=1)]}, "tax_included"),
    (
        "quoted-date-invalid-calendar",
        {"quotes": [_quote(quoted_date="2026-02-30")]},
        "quoted_date",
    ),
    ("quoted-date-loose", {"quotes": [_quote(quoted_date="2026-12-1")]}, "quoted_date"),
    ("quoted-date-slash", {"quotes": [_quote(quoted_date="2026/12/01")]}, "quoted_date"),
    (
        "valid-until-invalid-calendar",
        {"quotes": [_quote(valid_until="2026-02-30")]},
        "valid_until",
    ),
    ("valid-until-loose", {"quotes": [_quote(valid_until="2027-1-1")]}, "valid_until"),
    (
        "valid-until-before-quoted-date",
        {
            "quotes": [
                _quote(quoted_date="2026-12-10", valid_until="2026-12-09")
            ]
        },
        "valid_until",
    ),
    ("source-blank", {"quotes": [_quote(source="   ")]}, "source"),
    ("source-not-string", {"quotes": [_quote(source=42)]}, "source"),
]


@pytest.mark.parametrize(
    ("overrides", "token"),
    [(overrides, token) for _, overrides, token in INVALID_QUOTE_CASES],
    ids=[name for name, _, _ in INVALID_QUOTE_CASES],
)
def test_invalid_quotes_are_errors(
    tmp_path: Path, overrides: dict, token: str
) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    problems = validate_metadata(
        BUNDLE,
        "Products",
        _fields(**overrides),
        spec=spec,
        as_of="2026-12-15",
    )
    quote_problems = [p for p in problems if p["rule"] == "metadata.quotes.invalid"]
    assert quote_problems
    assert all(p["severity"] == "error" for p in quote_problems)
    assert any(token in p["message"] for p in quote_problems)
    assert all("metadata.json" in p["repair"] for p in quote_problems)


def test_invalid_quotes_are_rejected_by_save(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    manager = _manager(root, tmp_path)
    with pytest.raises(ToolError) as caught:
        annex_lib_save(
            manager,
            metadata=_product_meta(quotes=[_quote(currency="cny")]),
            request_id="save-invalid-quotes",
        )
    assert caught.value.code == "validation_failed"
    diagnostics = caught.value.detail["diagnostics"]
    assert any(d["rule"] == "metadata.quotes.invalid" for d in diagnostics)
    assert not (root / BUNDLE).exists()


# --------------------------------------------------------------------------- #
# Expired quote checks
# --------------------------------------------------------------------------- #


def test_expired_quote_warning_from_validate_metadata(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    problems = validate_metadata(
        BUNDLE,
        "Products",
        _fields(
            quotes=[
                _quote(
                    quoted_date="2026-01-05",
                    valid_until="2026-03-01",
                    source="vendor email 2026-01-05",
                )
            ]
        ),
        spec=spec,
        as_of="2026-04-01",
    )
    assert len(problems) == 1
    diag = problems[0]
    assert diag["rule"] == "metadata.quotes.expired"
    assert diag["severity"] == "warning"
    for token in (
        "quotes[0]",
        "100 mg",
        "1280",
        "CNY",
        "vendor email 2026-01-05",
        "2026-03-01",
        "2026-04-01",
    ):
        assert token in diag["message"]


def test_expired_quotes_warn_but_modern_save_and_edit_succeed(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    manager = _manager(root, tmp_path)
    quotes = [
        _quote(
            spec="100 mg",
            quoted_date="2026-01-05",
            valid_until="2026-03-01",
            source="vendor email 2026-01-05",
        ),
        _quote(
            spec="1 kU",
            quoted_date="2026-04-01",
            valid_until="2026-04-01",
            source="boundary vendor",
        ),
        _quote(
            spec="500 mL",
            quoted_date="2026-04-01",
            valid_until="2026-12-31",
            source="future vendor",
        ),
        _quote(spec="10 mg", source="open-ended vendor"),
    ]
    saved = annex_lib_save(
        manager,
        metadata=_product_meta(quotes=quotes),
        request_id="save-historical-expired",
    )
    assert saved["status"] == "committed"

    version = _version(manager, "Heparin sodium")
    edited = annex_lib_edit(
        manager,
        path=version["record_path"],
        revision=version["revision"],
        field_updates={"title": "Heparin sodium archived"},
        request_id="edit-historical-expired",
    )
    assert edited["status"] == "committed"

    result = annex_lib_check(manager, path=BUNDLE, as_of="2026-04-01")
    assert result["ok"] is True
    expired = [
        d for d in result["diagnostics"] if d["rule"] == "metadata.quotes.expired"
    ]
    assert len(expired) == 1
    diag = expired[0]
    assert diag["severity"] == "warning"
    for token in (
        "quotes[0]",
        "100 mg",
        "1280",
        "CNY",
        "vendor email 2026-01-05",
        "2026-03-01",
        "2026-04-01",
    ):
        assert token in diag["message"]
    assert diag["repair"] == (
        "Request an updated quote or update valid_until in metadata.json."
    )
    assert all(d["severity"] != "error" for d in result["diagnostics"])

    # valid_until == as_of is still valid; future and open-ended quotes are not expired.
    boundary = annex_lib_check(manager, path=BUNDLE, as_of="2026-03-01")
    assert boundary["ok"] is True
    assert boundary["diagnostics"] == []


def test_default_as_of_is_today_utc(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    problems = validate_metadata(
        BUNDLE,
        "Products",
        _fields(
            quotes=[
                _quote(
                    quoted_date="2000-01-01",
                    valid_until="2000-01-02",
                )
            ]
        ),
        spec=spec,
    )
    assert [p["rule"] for p in problems] == ["metadata.quotes.expired"]
    assert problems[0]["severity"] == "warning"


def test_top_level_valid_until_is_checked(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)

    expired = validate_metadata(
        BUNDLE,
        "Products",
        _fields(valid_until="2026-03-01"),
        spec=spec,
        as_of="2026-04-01",
    )
    assert [p["rule"] for p in expired] == ["metadata.quotes.expired"]
    assert expired[0]["severity"] == "warning"

    boundary = validate_metadata(
        BUNDLE,
        "Products",
        _fields(valid_until="2026-04-01"),
        spec=spec,
        as_of="2026-04-01",
    )
    assert boundary == []

    invalid = validate_metadata(
        BUNDLE,
        "Products",
        _fields(valid_until="2026-02-30"),
        spec=spec,
        as_of="2026-04-01",
    )
    assert any(
        p["rule"] == "metadata.quotes.invalid" and p["severity"] == "error"
        for p in invalid
    )


def test_check_catalog_accepts_as_of_date(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write_json(
        root,
        META_PATH,
        {
            "vendor": "acme",
            "id": "heparin",
            "title": "Heparin sodium",
            "captured": "2026-01-05",
            "stage": "library",
            "tags": [],
            "quotes": [
                _quote(quoted_date="2026-01-05", valid_until="2026-03-01")
            ],
        },
    )
    _write(root, f"{BUNDLE}/summary.md", "# Heparin sodium\n")
    _run(root, "add", BUNDLE)
    _run(root, "commit", "-qm", "add product with expired quote")

    _, problems = check_catalog(root, as_of=date(2026, 4, 1))
    expired = [p for p in problems if p["rule"] == "metadata.quotes.expired"]
    assert len(expired) == 1
    assert expired[0]["path"] == META_PATH
    assert expired[0]["severity"] == "warning"


@pytest.mark.parametrize(
    "value",
    ["", "not-a-date", "2026-02-30", "2026-1-1", "2026/01/01", "2026-01-01T00:00:00Z"],
)
def test_annex_lib_check_rejects_invalid_as_of(tmp_path: Path, value: str) -> None:
    root = _repo(tmp_path)
    manager = _manager(root, tmp_path)
    with pytest.raises(ToolError) as caught:
        annex_lib_check(manager, as_of=value)
    assert caught.value.code == "invalid_argument"


@pytest.mark.parametrize("value", ["not-a-date", "2026-02-30"])
def test_validation_chain_rejects_invalid_as_of(tmp_path: Path, value: str) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    with pytest.raises(ValueError):
        validate_metadata(BUNDLE, "Products", _fields(), spec=spec, as_of=value)
    with pytest.raises(ValueError):
        check_catalog(root, spec=spec, as_of=value)


# --------------------------------------------------------------------------- #
# Tool table, CLI and presets documentation
# --------------------------------------------------------------------------- #


def test_check_tool_exposes_as_of_parameter() -> None:
    spec = TOOL_BY_NAME["annex-lib-check"]
    params = {param.name: param for param in spec.params}
    assert set(params) == {"path", "as_of"}
    assert params["as_of"].type == "string"
    assert params["as_of"].nullable is True
    assert params["as_of"].default is None
    assert "YYYY-MM-DD" in params["as_of"].description
    assert "today UTC" in params["as_of"].description

    parsed_spec, kwargs = parse_cli_args(["check", "--as-of", "2026-04-01"])
    assert parsed_spec.name == "annex-lib-check"
    assert kwargs == {"path": None, "as_of": "2026-04-01"}
    assert parse_cli_args(["check"])[1] == {"path": None, "as_of": None}


def test_cli_check_as_of_end_to_end(tmp_path: Path, capsys) -> None:
    root = _repo(tmp_path)
    manager = _manager(root, tmp_path)
    saved = annex_lib_save(
        manager,
        metadata=_product_meta(
            quotes=[
                _quote(
                    quoted_date="2026-01-05",
                    valid_until="2026-03-01",
                    source="vendor email 2026-01-05",
                )
            ]
        ),
        request_id="cli-quote-seed",
    )
    assert saved["status"] == "committed"

    code = cli.main(
        [
            "check",
            "--as-of",
            "2026-04-01",
            "--path",
            BUNDLE,
            "--library",
            str(root),
            "--index",
            str(tmp_path / "cli.sqlite3"),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["ok"] is True
    assert any(d["rule"] == "metadata.quotes.expired" for d in payload["diagnostics"])


def test_catalog_presets_share_valid_until_and_readme_documents_quotes() -> None:
    docs = [
        json.loads((CATALOG / f"{name}.json").read_text(encoding="utf-8"))
        for name in ("Vendors", "Products", "Services")
    ]
    assert docs[0]["format"] == docs[1]["format"] == docs[2]["format"]
    assert all(doc["format"]["valid_until"] == "YYYY-MM-dd" for doc in docs)
    readme = (CATALOG / "README.md").read_text(encoding="utf-8")
    assert "quotes" in readme
    assert "valid_until" in readme
    assert "annex-lib check --as-of YYYY-MM-DD" in readme
