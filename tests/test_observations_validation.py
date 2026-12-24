"""Generic GPS and ISO-date metadata validation, exercised through Biota records."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.spec import load_spec, parse_spec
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
BIOTA = REPO_ROOT / "presets" / "biota"
PLANTS_PRESET = BIOTA / "Plants.json"
VALIDATION_SOURCE = REPO_ROOT / "src" / "annex_library" / "validation.py"

BUNDLE = "Plants/ginkgo-biloba"
META_PATH = f"{BUNDLE}/metadata.json"


def _observation(**overrides: object) -> dict:
    observation: dict[str, object] = {
        "date": "2026-05-01",
        "lat": 28.6756,
        "lon": 121.4502,
        "alt_m": 12.5,
        "gps_raw": "28°40'32.23\"N 121°25'54.54\"E",
        "asset": "assets/IMG_2026.jpeg",
        "source": "plantnet",
        "score": 0.3965,
        "place": "Zhejiang, China",
    }
    observation.update(overrides)
    return observation


def _without(mapping: dict, *keys: str) -> dict:
    return {key: value for key, value in mapping.items() if key not in keys}


def _fields(**overrides: object) -> dict:
    fields: dict[str, object] = {
        "id": "ginkgo-biloba",
        "title": "Ginkgo biloba",
        "captured": "2026-05-01",
        "stage": "library",
        "tags": ["Biota/Plants/Ginkgo"],
        "observations": [_observation()],
    }
    fields.update(overrides)
    return fields


def _plants_config(*, required: list[str] | None = None) -> dict:
    doc = json.loads(PLANTS_PRESET.read_text(encoding="utf-8"))
    config = {
        "schema": doc["schema"],
        "format": doc["format"],
        "collections": copy.deepcopy(doc["collections"]),
    }
    if required is not None:
        config["collections"]["Plants"]["required"] = required
    return config


def _repo(tmp_path: Path, *, config: dict | None = None, required: list[str] | None = None) -> Path:
    root = tmp_path / "Library"
    root.mkdir()
    _run(root, "init", "-q", ".")
    _write(root, ".gitattributes", "* annex.largefiles=nothing\n")
    _write_json(root, "config.json", config if config is not None else _plants_config(required=required))
    _write(root, "README.md", "# Biota fixture\n")
    _run(root, "add", ".gitattributes", "config.json", "README.md")
    _run(root, "commit", "-qm", "fixture: biota config")
    return root


def _manager(root: Path, tmp_path: Path) -> IndexManager:
    return IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)


def _add_bundle(root: Path, fields: dict, body: str = "# Ginkgo biloba\n") -> str:
    _write_json(root, META_PATH, fields)
    _write(root, f"{BUNDLE}/summary.md", body)
    _run(root, "add", META_PATH, f"{BUNDLE}/summary.md")
    _run(root, "commit", "-qm", "fixture: ginkgo observations")
    return META_PATH


def _gps_problems(problems: list[dict]) -> list[dict]:
    return [p for p in problems if p["rule"] == "metadata.gps.invalid"]


def _date_problems(problems: list[dict]) -> list[dict]:
    return [p for p in problems if p["rule"] == "metadata.date.invalid"]


# --------------------------------------------------------------------------- #
# No hardcoded observations logic in validation.py
# --------------------------------------------------------------------------- #


def test_validation_module_has_no_observations_hardcoding() -> None:
    source = VALIDATION_SOURCE.read_text(encoding="utf-8")
    assert "observations" not in source
    for removed in (
        "_ARRAY_OBJECT_FIELDS",
        "_OBSERVATION_NUMBERS",
        "_OBSERVATION_STRINGS",
        "_validate_observations",
    ):
        assert removed not in source


# --------------------------------------------------------------------------- #
# Valid Biota observations
# --------------------------------------------------------------------------- #


def test_valid_observations_pass_validation(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    assert validate_metadata(BUNDLE, "Plants", _fields(), spec=spec) == []


def test_multiple_observations_on_one_species_are_valid(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    fields = _fields(
        observations=[
            _observation(),
            _observation(date="2018-03-14", lat=28.6756, lon=121.4502, alt_m=12.5),
            _observation(date="2026-06-01", lat=28.6761, lon=121.4510, alt_m=-3),
        ]
    )
    assert validate_metadata(BUNDLE, "Plants", fields, spec=spec) == []


def test_minimal_observation_without_gps_is_valid(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    fields = _fields(observations=[{"date": "2026-05-01"}, {"asset": "assets/IMG_1.jpeg"}])
    assert validate_metadata(BUNDLE, "Plants", fields, spec=spec) == []


def test_gps_boundaries_and_zero_are_valid(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    boundaries = [
        {"lat": -90, "lon": -180},
        {"lat": 90, "lon": 180},
        {"lat": -90, "lon": 180},
        {"lat": 90, "lon": -180},
        {"lat": 0, "lon": 0},
        {"lat": 90.0, "lon": 180.0},
        {"lat": -90.0, "lon": -180.0},
        {"lat": 0.0, "lon": 0.0},
    ]
    fields = _fields(observations=boundaries)
    assert validate_metadata(BUNDLE, "Plants", fields, spec=spec) == []


def test_negative_alt_m_is_valid(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    fields = _fields(observations=[_observation(alt_m=-154.2), _observation(alt_m=0)])
    assert validate_metadata(BUNDLE, "Plants", fields, spec=spec) == []


def test_empty_observations_list_is_valid(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    problems = validate_metadata(BUNDLE, "Plants", _fields(observations=[]), spec=spec)
    assert problems == []


def test_unknown_extra_fields_are_allowed_without_errors_or_warnings(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    extra_observation = _observation(
        notes="street tree",
        habitat="roadside",
        observer="Ada Lovelace",
        exif={"Make": "Apple", "DateTimeOriginal": "2026:05:01 10:00:00"},
        tags=["spring", "leaves"],
        nested={"depth": {"value": 1}},
    )
    fields = _fields(
        observations=[extra_observation],
        location="Zhejiang",
        observer="Ada Lovelace",
        extra_top_level={"kept": True},
    )
    assert validate_metadata(BUNDLE, "Plants", fields, spec=spec) == []


def test_null_optional_fields_are_treated_as_absent(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    observation = {
        "date": None,
        "lat": None,
        "lon": None,
        "alt_m": None,
        "gps_raw": None,
        "asset": None,
        "source": None,
        "score": None,
        "place": None,
    }
    assert validate_metadata(BUNDLE, "Plants", _fields(observations=[observation]), spec=spec) == []


# --------------------------------------------------------------------------- #
# Generic values never rejected (no scalar/type hardcoding)
# --------------------------------------------------------------------------- #


def test_arbitrary_unknown_field_values_never_error(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    fields = _fields(
        observations=[
            {
                "date": "2026-05-01",
                "lat": 28.6756,
                "lon": 121.4502,
                "gps_raw": 28.6756,
                "asset": {"path": "assets/x.jpeg"},
                "source": True,
                "score": "high",
                "place": ["Zhejiang", "China"],
                "notes": None,
                "custom_list": [1, "two", {"three": 3}],
            }
        ],
        scores=[1, 2, 3],
        keywords=["a", "b"],
        counts={"nested": True},
    )
    assert validate_metadata(BUNDLE, "Plants", fields, spec=spec) == []


def test_array_items_without_gps_or_date_are_not_type_checked(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    fields = _fields(observations=["2026-05-01", 1, None, ["lat", "lon"]])
    assert validate_metadata(BUNDLE, "Plants", fields, spec=spec) == []


# --------------------------------------------------------------------------- #
# Invalid GPS and ISO dates, anywhere
# --------------------------------------------------------------------------- #


INVALID_GPS_CASES: list[tuple[str, dict, str]] = [
    # Latitude range
    ("lat-below-range", {"lat": -90.001, "lon": 121.4}, "lat"),
    ("lat-above-range", {"lat": 90.001, "lon": 121.4}, "lat"),
    ("lat-just-above", {"lat": 90.0001, "lon": 121.4}, "lat"),
    ("lat-string", {"lat": "28.6756", "lon": 121.4}, "lat"),
    ("lat-bool-true", {"lat": True, "lon": 121.4}, "lat"),
    ("lat-nan", {"lat": float("nan"), "lon": 121.4}, "lat"),
    ("lat-inf", {"lat": float("inf"), "lon": 121.4}, "lat"),
    ("lat-negative-inf", {"lat": float("-inf"), "lon": 121.4}, "lat"),
    ("lat-list", {"lat": [28.6], "lon": 121.4}, "lat"),
    # Longitude range
    ("lon-below-range", {"lat": 28.6, "lon": -180.001}, "lon"),
    ("lon-above-range", {"lat": 28.6, "lon": 180.001}, "lon"),
    ("lon-string", {"lat": 28.6, "lon": "121.4502"}, "lon"),
    ("lon-bool", {"lat": 28.6, "lon": False}, "lon"),
    ("lon-nan", {"lat": 28.6, "lon": float("nan")}, "lon"),
    ("lon-inf", {"lat": 28.6, "lon": float("inf")}, "lon"),
    ("lon-dict", {"lat": 28.6, "lon": {"deg": 121}}, "lon"),
    # Paired coordinates
    ("lat-without-lon", {"lat": 28.6756}, "lat"),
    ("lon-without-lat", {"lon": 121.4502}, "lon"),
    ("lat-with-null-lon", {"lat": 28.6756, "lon": None}, "lat"),
    ("lon-with-null-lat", {"lat": None, "lon": 121.4502}, "lon"),
    # Elevation (only checked when GPS is present)
    ("alt-m-bool", {"lat": 28.6, "lon": 121.4, "alt_m": True}, "alt_m"),
    ("alt-m-string", {"lat": 28.6, "lon": 121.4, "alt_m": "12.5"}, "alt_m"),
    ("alt-m-nan", {"lat": 28.6, "lon": 121.4, "alt_m": float("nan")}, "alt_m"),
    ("alt-m-inf", {"lat": 28.6, "lon": 121.4, "alt_m": float("inf")}, "alt_m"),
    ("alt-m-list", {"lat": 28.6, "lon": 121.4, "alt_m": [12.5]}, "alt_m"),
]

INVALID_DATE_CASES: list[tuple[str, dict, str]] = [
    ("date-empty", {"date": ""}, "date"),
    ("date-slash", {"date": "2026/05/01"}, "date"),
    ("date-loose", {"date": "2026-5-1"}, "date"),
    ("date-invalid-calendar", {"date": "2026-02-30"}, "date"),
    ("date-timestamp", {"date": "2026-05-01T10:00:00Z"}, "date"),
    ("date-integer", {"date": 20260501}, "date"),
    ("date-bool", {"date": True}, "date"),
    ("date-whitespace", {"date": " 2026-05-01 "}, "date"),
    ("date-list", {"date": ["2026-05-01"]}, "date"),
]


@pytest.mark.parametrize(
    ("overrides", "token"),
    [(overrides, token) for _, overrides, token in INVALID_GPS_CASES],
    ids=[f"{name}" for name, _, _ in INVALID_GPS_CASES],
)
def test_invalid_observation_gps_is_metadata_gps_invalid(
    tmp_path: Path, overrides: dict, token: str
) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    observation = _without(_observation(), "lat", "lon")
    observation.update(overrides)
    problems = validate_metadata(
        BUNDLE, "Plants", _fields(observations=[observation]), spec=spec
    )
    gps = _gps_problems(problems)
    assert gps, f"expected metadata.gps.invalid for {token!r}"
    assert all(p["severity"] == "error" for p in gps)
    assert any(token in p["message"] for p in gps)
    assert all("metadata.json" in p["repair"] for p in gps)


@pytest.mark.parametrize(
    ("overrides", "token"),
    [(overrides, token) for _, overrides, token in INVALID_DATE_CASES],
    ids=[name for name, _, _ in INVALID_DATE_CASES],
)
def test_invalid_observation_dates_are_metadata_date_invalid(
    tmp_path: Path, overrides: dict, token: str
) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    observation = _observation()
    observation.update(overrides)
    problems = validate_metadata(
        BUNDLE, "Plants", _fields(observations=[observation]), spec=spec
    )
    dates = _date_problems(problems)
    assert dates, f"expected metadata.date.invalid for {token!r}"
    assert all(p["severity"] == "error" for p in dates)
    assert any(token in p["message"] for p in dates)
    assert all("metadata.json" in p["repair"] for p in dates)


def test_missing_coordinate_pair_reports_one_error(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    problems = validate_metadata(
        BUNDLE,
        "Plants",
        _fields(observations=[_without(_observation(), "lon")]),
        spec=spec,
    )
    gps = _gps_problems(problems)
    assert len(gps) == 1
    assert "lat" in gps[0]["message"]
    assert "lon" in gps[0]["message"]
    assert "together" in gps[0]["message"]


def test_out_of_range_coordinate_reports_value(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    problems = validate_metadata(
        BUNDLE, "Plants", _fields(observations=[_observation(lat=90.001)]), spec=spec
    )
    gps = _gps_problems(problems)
    assert len(gps) == 1
    assert "observations[0].lat" in gps[0]["message"]
    assert "90.001" in gps[0]["message"]


# --------------------------------------------------------------------------- #
# Generic top-level GPS and nested objects (no observations field involved)
# --------------------------------------------------------------------------- #


def test_top_level_lat_lon_is_validated_generically(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    fields = _fields()
    del fields["observations"]
    fields.update({"lat": 28.67, "lon": 121.43, "alt_m": 15.0})
    assert validate_metadata(BUNDLE, "Plants", fields, spec=spec) == []


def test_top_level_lat_lon_errors_are_reported(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    base = _fields()
    del base["observations"]

    missing_lon = validate_metadata(
        BUNDLE, "Plants", {**base, "lat": 28.67}, spec=spec
    )
    gps = _gps_problems(missing_lon)
    assert len(gps) == 1
    assert "lat and lon must both be provided together" in gps[0]["message"]

    bad_lon = validate_metadata(
        BUNDLE, "Plants", {**base, "lat": 28.67, "lon": 181}, spec=spec
    )
    assert any("lon" in p["message"] and "181" in p["message"] for p in _gps_problems(bad_lon))

    bad_alt = validate_metadata(
        BUNDLE, "Plants", {**base, "lat": 28.67, "lon": 121.43, "alt_m": "high"}, spec=spec
    )
    assert any("alt_m" in p["message"] for p in _gps_problems(bad_alt))


def test_top_level_date_is_checked_unless_collection_formats_it(tmp_path: Path) -> None:
    base = _fields()
    del base["observations"]
    located = {**base, "lat": 28.67, "lon": 121.43, "date": "2026-02-30"}

    # When nothing formats ``date``, a top-level date alongside top-level coordinates
    # falls back to the generic ISO-date check.
    unformatted = _plants_config()
    del unformatted["format"]["date"]
    (tmp_path / "unformatted").mkdir()
    unformatted_root = _repo(tmp_path / "unformatted", config=unformatted)
    unformatted_spec = load_spec(unformatted_root)
    problems = validate_metadata(
        BUNDLE, "Plants", located, spec=unformatted_spec
    )
    assert [(p["rule"], "date must be" in p["message"]) for p in problems] == [
        ("metadata.date.invalid", True)
    ]

    # When the config formats ``date`` (as the Biota presets do), the format rule owns
    # that field instead.
    root = _repo(tmp_path)
    spec = load_spec(root)
    problems = validate_metadata(
        BUNDLE, "Plants", located, spec=spec
    )
    assert [p["rule"] for p in problems] == ["metadata.format.date"]

    config = _plants_config()
    config["collections"]["Plants"]["format"] = {"date": "YYYY-MM-dd"}
    (tmp_path / "plain").mkdir()
    plain_root = _repo(tmp_path / "plain", config=config)
    plain_spec = load_spec(plain_root)
    problems = validate_metadata(
        BUNDLE, "Plants", located, spec=plain_spec
    )
    assert [p["rule"] for p in problems] == ["metadata.format.date"]


def test_nested_location_object_is_validated(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    good = _fields(
        location={"lat": 28.67, "lon": 121.43, "date": "2026-05-01"},
    )
    del good["observations"]
    assert validate_metadata(BUNDLE, "Plants", good, spec=spec) == []

    bad = _fields(location={"lat": 28.67, "lon": 200, "date": "2026-02-30"})
    del bad["observations"]
    problems = validate_metadata(BUNDLE, "Plants", bad, spec=spec)
    assert any(p["rule"] == "metadata.gps.invalid" and "location.lon" in p["message"] for p in problems)
    assert any(p["rule"] == "metadata.date.invalid" and "location.date" in p["message"] for p in problems)


@pytest.mark.parametrize("field_name", ["visits", "locations", "sightings", "waypoints"])
def test_arbitrary_array_field_names_are_validated(tmp_path: Path, field_name: str) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    fields = _fields(**{field_name: [
        {"date": "2026-05-01", "lat": 28.67, "lon": 121.43, "alt_m": 5.0},
        {"date": "2026-05-02", "lon": 121.45, "lat": -28.67},
    ]})
    del fields["observations"]
    assert validate_metadata(BUNDLE, "Plants", fields, spec=spec) == []

    bad_fields = _fields(**{field_name: [
        {"date": "2026-05-01", "lat": 95, "lon": 121.43},
        {"date": "2026-13-01", "lat": 28.0, "lon": 121.4},
    ]})
    del bad_fields["observations"]
    problems = validate_metadata(BUNDLE, "Plants", bad_fields, spec=spec)
    assert any(
        p["rule"] == "metadata.gps.invalid" and f"{field_name}[0].lat" in p["message"]
        for p in problems
    )
    assert any(
        p["rule"] == "metadata.date.invalid" and f"{field_name}[1].date" in p["message"]
        for p in problems
    )


def test_array_item_date_without_gps_is_still_validated(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    fields = _fields(visits=[{"date": "2026-02-30", "asset": "a.jpg"}])
    del fields["observations"]
    problems = validate_metadata(BUNDLE, "Plants", fields, spec=spec)
    assert [(p["rule"], "visits[0].date" in p["message"]) for p in problems] == [
        ("metadata.date.invalid", True)
    ]


def test_sources_object_is_exempt_from_gps_checks(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    fields = _fields(sources={"record": {"lat": 999, "lon": "n/a"}})
    del fields["observations"]
    assert validate_metadata(BUNDLE, "Plants", fields, spec=spec) == []


# --------------------------------------------------------------------------- #
# Generic custom required fields
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("visits", [{"date": "2026-05-01"}]),
        ("locations", [1, 2, 3]),
        ("scores", [1, 2]),
        ("observations", [{"lat": 28.67, "lon": 121.43}]),
        ("items", {"nested": True}),
        ("flag", False),
        ("count", 0),
        ("text", "nonempty"),
    ],
)
def test_custom_required_fields_accept_nonnull_nonblank_values(
    tmp_path: Path, field_name: str, value: object
) -> None:
    root = _repo(tmp_path, required=["id", "title", "captured", "stage", "tags", field_name])
    spec = load_spec(root)
    fields = _fields(**{field_name: value})
    if field_name != "observations":
        del fields["observations"]
    assert validate_metadata(BUNDLE, "Plants", fields, spec=spec) == []


@pytest.mark.parametrize("bad_value", [None, "", "   "])
def test_custom_required_blank_values_are_type_errors(
    tmp_path: Path, bad_value: object
) -> None:
    root = _repo(tmp_path, required=["id", "title", "captured", "stage", "tags", "visits"])
    spec = load_spec(root)
    fields = _fields(visits=bad_value)
    del fields["observations"]
    problems = validate_metadata(BUNDLE, "Plants", fields, spec=spec)
    assert sorted(p["rule"] for p in problems) == ["metadata.type.visits"]
    assert problems[0]["severity"] == "error"


def test_custom_required_missing_field_reports_required(tmp_path: Path) -> None:
    root = _repo(tmp_path, required=["id", "title", "captured", "stage", "tags", "visits"])
    spec = load_spec(root)
    fields = _fields()
    del fields["observations"]
    problems = validate_metadata(BUNDLE, "Plants", fields, spec=spec)
    assert sorted(p["rule"] for p in problems) == ["metadata.required.visits"]


def test_observations_in_required_does_not_trigger_scalar_type_errors(tmp_path: Path) -> None:
    root = _repo(tmp_path, required=["id", "title", "captured", "stage", "tags", "observations"])
    spec = load_spec(root)
    assert spec.collection("Plants").required.count("observations") == 1
    assert validate_metadata(BUNDLE, "Plants", _fields(), spec=spec) == []
    missing = _fields()
    del missing["observations"]
    problems = validate_metadata(BUNDLE, "Plants", missing, spec=spec)
    assert {p["rule"] for p in problems} == {"metadata.required.observations"}


def test_quotes_and_observations_are_both_array_object_fields(tmp_path: Path) -> None:
    config = _plants_config()
    config["collections"]["Plants"]["required"] = [
        "id",
        "title",
        "captured",
        "stage",
        "tags",
        "quotes",
        "observations",
    ]
    root = _repo(tmp_path, config=config)
    spec = parse_spec(json.dumps(config), source="file")
    fields = _fields(
        quotes=[
            {
                "currency": "CNY",
                "unit_price": 10.0,
                "spec": "1 specimen",
                "tax_included": True,
                "quoted_date": "2026-05-01",
                "source": "nursery",
            }
        ],
    )
    problems = validate_metadata(BUNDLE, "Plants", fields, spec=spec)
    assert problems == []


def test_scalar_required_fields_still_enforce_nonempty_strings(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    fields = _fields(title="", stage="   ", captured=None, id=5)
    del fields["observations"]
    problems = validate_metadata(BUNDLE, "Plants", fields, spec=spec)
    rules = {p["rule"] for p in problems}
    assert {"metadata.type.title", "metadata.type.stage", "metadata.type.captured", "metadata.type.id"} <= rules


# --------------------------------------------------------------------------- #
# Save / edit / check integration
# --------------------------------------------------------------------------- #


def test_invalid_observations_are_rejected_by_save_and_edit(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    manager = _manager(root, tmp_path)
    metadata = {
        "collection": "Plants",
        "id": "ginkgo-biloba",
        "title": "Ginkgo biloba",
        "observations": [_observation(lat=91)],
    }
    with pytest.raises(ToolError) as caught:
        annex_lib_save(manager, metadata=metadata, request_id="save-invalid-observations")
    assert caught.value.code == "validation_failed"
    diagnostics = caught.value.detail["diagnostics"]
    assert any(d["rule"] == "metadata.gps.invalid" for d in diagnostics)
    assert not (root / BUNDLE).exists()

    saved = annex_lib_save(
        manager,
        metadata={
            "collection": "Plants",
            "id": "ginkgo-biloba",
            "title": "Ginkgo biloba",
            "observations": [_observation()],
        },
        request_id="save-valid-observations",
    )
    assert saved["status"] == "committed"
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert stored["observations"] == [_observation()]

    version = annex_lib_search(manager, title="Ginkgo biloba")["works"][0]["versions"][0]
    revision = version["revision"]
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            manager,
            path=BUNDLE,
            revision=revision,
            field_updates={"observations": [_observation(lon=181)]},
            request_id="edit-invalid-observations",
        )
    assert caught.value.code == "validation_failed"
    diagnostics = caught.value.detail["diagnostics"]
    assert any(d["rule"] == "metadata.gps.invalid" and "lon" in d["message"] for d in diagnostics)


def test_check_catalog_accepts_valid_observations_in_disposable_biota_checkout(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _add_bundle(root, _fields(observations=[_observation(), _observation(date="2018-03-14")]))
    files, problems = check_catalog(root)
    assert META_PATH in files
    assert problems == []


def test_check_catalog_reports_invalid_observations_in_disposable_biota_checkout(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _add_bundle(root, _fields(observations=[_observation(lat=90.5)]))
    _, problems = check_catalog(root)
    hits = [p for p in problems if p["path"] == META_PATH]
    assert [p["rule"] for p in hits] == ["metadata.gps.invalid"]
    assert hits[0]["severity"] == "error"


def test_check_catalog_validates_gps_on_non_biota_checkout(tmp_path: Path) -> None:
    config = _plants_config()
    config["collections"] = {"Misc": config["collections"]["Plants"]}
    config["collections"]["Misc"]["bundle"] = "{id}"
    config["collections"]["Misc"]["entry_id"] = "MISC-{id}"
    root = _repo(tmp_path, config=config)
    bundle = "Misc/ginkgo-biloba"
    _write_json(
        root,
        f"{bundle}/metadata.json",
        {
            "id": "ginkgo-biloba",
            "title": "Ginkgo biloba",
            "captured": "2026-05-01",
            "stage": "library",
            "tags": ["biota"],
            "observations": [{"lat": 28.6756}],
        },
    )
    _write(root, f"{bundle}/summary.md", "# Ginkgo\n")
    _run(root, "add", f"{bundle}/metadata.json", f"{bundle}/summary.md")
    _run(root, "commit", "-qm", "fixture: misc observations")
    _, problems = check_catalog(root)
    hits = [p for p in problems if p["path"] == f"{bundle}/metadata.json"]
    assert [p["rule"] for p in hits] == ["metadata.gps.invalid"]


def test_check_catalog_validates_arbitrary_gps_fields_everywhere(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _add_bundle(
        root,
        _fields(
            lat=28.67,
            lon=121.43,
            location={"lat": 28.67, "lon": 121.43, "date": "2026-05-01"},
            visits=[{"date": "2026-02-30", "lat": 28.67, "lon": 121.43}],
            scores=[1, 2],
        ),
    )
    _, problems = check_catalog(root)
    hits = [p for p in problems if p["path"] == META_PATH]
    assert sorted(p["rule"] for p in hits) == [
        "metadata.date.invalid",
    ]

    _write_json(root, META_PATH, _fields(location={"lat": 91, "lon": 121.43}))
    _run(root, "add", META_PATH)
    _run(root, "commit", "-qm", "fixture: bad nested gps")
    _, problems = check_catalog(root)
    hits = [p for p in problems if p["path"] == META_PATH]
    assert [p["rule"] for p in hits] == ["metadata.gps.invalid"]


def test_check_ok_with_empty_observations_and_unknown_fields(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _add_bundle(
        root,
        _fields(
            observations=[_observation(notes="ok", habitat="garden")],
            extra="preserved",
        ),
    )
    manager = _manager(root, tmp_path)
    result = annex_lib_check(manager, path=BUNDLE)
    assert result["ok"] is True
    assert result["diagnostics"] == []


def test_check_flags_invalid_observations_through_annex_lib_check(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _add_bundle(root, _fields(observations=[_observation(lon=-180.5)]))
    manager = _manager(root, tmp_path)
    result = annex_lib_check(manager, path=BUNDLE)
    assert result["ok"] is False
    assert [d["rule"] for d in result["diagnostics"]] == ["metadata.gps.invalid"]
