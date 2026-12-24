"""Standard ``observations`` metadata structure for Biota species records."""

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


def _observation_problems(problems: list[dict]) -> list[dict]:
    return [p for p in problems if p["rule"] == "metadata.observations.invalid"]


def _invalid_cases() -> list[tuple[str, dict, str]]:
    def obs(**overrides: object) -> dict:
        return {"observations": [_observation(**overrides)]}

    return [
        # Top-level container shape
        ("observations-not-list-object", {"observations": {"lat": 1, "lon": 2}}, "observations"),
        ("observations-not-list-string", {"observations": "2026-05-01"}, "observations"),
        ("observations-not-list-number", {"observations": 12}, "observations"),
        ("observations-not-list-null-value", {"observations": None}, "observations"),
        # Element shape
        ("item-not-object-string", {"observations": ["2026-05-01"]}, "observations[0]"),
        ("item-not-object-number", {"observations": [1]}, "observations[0]"),
        ("item-not-object-list", {"observations": [["lat", "lon"]]}, "observations[0]"),
        ("item-not-object-null", {"observations": [None]}, "observations[0]"),
        ("second-item-not-object", {"observations": [_observation(), "bad"]}, "observations[1]"),
        # Latitude range
        ("lat-below-range", obs(lat=-90.001), "lat"),
        ("lat-above-range", obs(lat=90.001), "lat"),
        ("lat-just-above", obs(lat=90.0001), "lat"),
        ("lat-string", obs(lat="28.6756"), "lat"),
        ("lat-bool-true", obs(lat=True), "lat"),
        ("lat-nan", obs(lat=float("nan")), "lat"),
        ("lat-inf", obs(lat=float("inf")), "lat"),
        ("lat-negative-inf", obs(lat=float("-inf")), "lat"),
        # Longitude range
        ("lon-below-range", obs(lon=-180.001), "lon"),
        ("lon-above-range", obs(lon=180.001), "lon"),
        ("lon-string", obs(lon="121.4502"), "lon"),
        ("lon-bool", obs(lon=False), "lon"),
        ("lon-nan", obs(lon=float("nan")), "lon"),
        ("lon-inf", obs(lon=float("inf")), "lon"),
        # Paired coordinates
        ("lat-without-lon", {"observations": [_without(_observation(), "lon")]}, "lat"),
        ("lon-without-lat", {"observations": [_without(_observation(), "lat")]}, "lon"),
        (
            "lat-with-null-lon",
            {"observations": [_observation(lon=None)]},
            "lat",
        ),
        (
            "lon-with-null-lat",
            {"observations": [_observation(lat=None)]},
            "lon",
        ),
        # Dates
        ("date-empty", obs(date=""), "date"),
        ("date-slash", obs(date="2026/05/01"), "date"),
        ("date-loose", obs(date="2026-5-1"), "date"),
        ("date-invalid-calendar", obs(date="2026-02-30"), "date"),
        ("date-timestamp", obs(date="2026-05-01T10:00:00Z"), "date"),
        ("date-integer", obs(date=20260501), "date"),
        ("date-bool", obs(date=True), "date"),
        ("date-whitespace", obs(date=" 2026-05-01 "), "date"),
        # Optional numeric fields
        ("alt-m-bool", obs(alt_m=True), "alt_m"),
        ("alt-m-string", obs(alt_m="12.5"), "alt_m"),
        ("alt-m-nan", obs(alt_m=float("nan")), "alt_m"),
        ("alt-m-inf", obs(alt_m=float("inf")), "alt_m"),
        ("score-bool", obs(score=False), "score"),
        ("score-string", obs(score="0.3965"), "score"),
        ("score-nan", obs(score=float("nan")), "score"),
        ("score-inf", obs(score=float("-inf")), "score"),
        # Optional string fields
        ("gps-raw-number", obs(gps_raw=28.6756), "gps_raw"),
        ("gps-raw-list", obs(gps_raw=[28.6756, 121.4502]), "gps_raw"),
        ("asset-number", obs(asset=2026), "asset"),
        ("asset-object", obs(asset={"path": "assets/x.jpeg"}), "asset"),
        ("source-number", obs(source=1), "source"),
        ("source-bool", obs(source=True), "source"),
        ("place-number", obs(place=121), "place"),
        ("place-list", obs(place=["Zhejiang", "China"]), "place"),
    ]


INVALID_OBSERVATION_CASES = _invalid_cases()


# --------------------------------------------------------------------------- #
# Valid observations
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
# Invalid observations
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("overrides", "token"),
    [(overrides, token) for _, overrides, token in INVALID_OBSERVATION_CASES],
    ids=[name for name, _, _ in INVALID_OBSERVATION_CASES],
)
def test_invalid_observations_are_errors(tmp_path: Path, overrides: dict, token: str) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    problems = validate_metadata(BUNDLE, "Plants", _fields(**overrides), spec=spec)
    observation_problems = _observation_problems(problems)
    assert observation_problems, f"expected metadata.observations.invalid for {token!r}"
    assert all(p["severity"] == "error" for p in observation_problems)
    assert any(token in p["message"] for p in observation_problems)
    assert all("metadata.json" in p["repair"] for p in observation_problems)


def test_missing_coordinate_pair_reports_one_error(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    problems = validate_metadata(
        BUNDLE,
        "Plants",
        _fields(observations=[_without(_observation(), "lon")]),
        spec=spec,
    )
    observation_problems = _observation_problems(problems)
    assert len(observation_problems) == 1
    assert "lat" in observation_problems[0]["message"]
    assert "lon" in observation_problems[0]["message"]
    assert "together" in observation_problems[0]["message"]


def test_out_of_range_coordinate_reports_value(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    spec = load_spec(root)
    problems = validate_metadata(
        BUNDLE, "Plants", _fields(observations=[_observation(lat=90.001)]), spec=spec
    )
    observation_problems = _observation_problems(problems)
    assert len(observation_problems) == 1
    assert "observations[0].lat" in observation_problems[0]["message"]
    assert "90.001" in observation_problems[0]["message"]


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
    assert any(d["rule"] == "metadata.observations.invalid" for d in diagnostics)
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
    assert any(d["rule"] == "metadata.observations.invalid" for d in diagnostics)


# --------------------------------------------------------------------------- #
# Collection configuration and check_catalog
# --------------------------------------------------------------------------- #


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
    assert [p["rule"] for p in hits] == ["metadata.observations.invalid"]
    assert hits[0]["severity"] == "error"


def test_check_catalog_validates_observations_on_non_biota_checkout(tmp_path: Path) -> None:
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
    assert [p["rule"] for p in hits] == ["metadata.observations.invalid"]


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
    assert [d["rule"] for d in result["diagnostics"]] == ["metadata.observations.invalid"]
