"""Generic GPS indexing and spatial search for ``annex-lib-search``.

These tests build a disposable schema-2 Library of biota-style records whose
``metadata.json`` carries an ``observations`` list (WGS-84 ``lat``/``lon``,
``date``, ``alt_m``, ``gps_raw``, ``asset``, ``source``, ``score`` and
``place``), then exercise ``bbox`` and ``near`` + ``radius_km`` search through
:mod:`annex_library.index`, :mod:`annex_library.tools` and the CLI. Additional
tests prove the index is generic: top-level ``lat``/``lon``, nested coordinate
objects and arbitrary object arrays (including non-``observations`` field
names) are all geocoded without any hardcoded field name, and dotted
``fields`` filters index scalar sub-fields of nested objects/object arrays.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from annex_library import cli
from annex_library.index import (
    EARTH_RADIUS_KM,
    SCHEMA_VERSION,
    Index,
    Query,
    haversine_km,
    search,
)
from annex_library.refresh import IndexManager
from annex_library.tools import ToolError, annex_lib_search

# Taizhou, Zhejiang and Hangzhou, Zhejiang — the same species observed twice.
TAIZHOU = (28.675619, 121.431817)
HANGZHOU = (30.2741, 120.1551)

CONFIG: dict[str, Any] = {
    "schema": 2,
    "collections": {
        "Animals": {
            "bundle": "{id}",
            "entry_id": "AN-{id}",
            "kind": "animal",
        },
        "Plants": {
            "bundle": "{id}",
            "entry_id": "PL-{id}",
            "kind": "plant",
        },
    },
}

SPECIES_META: dict[str, Any] = {
    "id": "panthera-tigris",
    "scientific_name": "Panthera tigris",
    "title": "Panthera tigris (Amur tiger) observations",
    "source": "field-survey",
    "url": "https://example.test/tiger",
    "stage": "library",
    "captured": "2026-03-01",
    "tags": ["biota/animal", "survey/field"],
    "common_name": "Amur tiger",
    "habitat": "forest",
    "observation_summary": {"count": 2, "region": "Zhejiang"},
    "observations": [
        {
            "date": "2025-05-01",
            "lat": TAIZHOU[0],
            "lon": TAIZHOU[1],
            "alt_m": 12.5,
            "gps_raw": "N28.675619 E121.431817",
            "asset": "tiger-taizhou.jpg",
            "source": "camera-trap",
            "score": 0.91,
            "place": "台州 Taizhou",
            "observer": {"name": "L. Chen", "affiliation": "ZJ Survey"},
        },
        {
            "date": "2025-06-02",
            "lat": HANGZHOU[0],
            "lon": HANGZHOU[1],
            "alt_m": 8.0,
            "gps_raw": "N30.2741 E120.1551",
            "asset": "tiger-hangzhou.jpg",
            "source": "camera-trap",
            "score": 0.77,
            "place": "杭州 Hangzhou, Zhejiang",
        },
    ],
}

BAMBOO_META: dict[str, Any] = {
    "id": "bambusa-vulgaris",
    "title": "Bambusa vulgaris observations",
    "source": "field-survey",
    "stage": "library",
    "captured": "2026-02-15",
    "tags": ["biota/plant", "survey/field"],
    "observations": [
        {
            "date": "2025-04-10",
            "lat": 31.2304,
            "lon": 121.4737,
            "place": "Shanghai",
            "asset": "bamboo-shanghai.jpg",
        }
    ],
}

GINKGO_META: dict[str, Any] = {
    "id": "ginkgo-biloba",
    "title": "Ginkgo biloba observations",
    "source": "field-survey",
    "stage": "library",
    "captured": "2026-01-20",
    "tags": ["biota/plant", "survey/archive"],
    "observations": [
        {
            "date": "2024-11-05",
            "lat": 35.6762,
            "lon": 139.6503,
            "place": "Tokyo",
            "asset": "ginkgo-tokyo.jpg",
        }
    ],
}

NO_GPS_META: dict[str, Any] = {
    "id": "vulpes-vulpes",
    "title": "Vulpes vulpes notes without coordinates",
    "source": "field-survey",
    "stage": "library",
    "captured": "2026-02-01",
    "tags": ["biota/animal", "survey/archive"],
    "observations": [
        {"date": "2025-01-01", "place": "Unknown field site", "asset": "fox.jpg"},
    ],
}

# Near the antimeridian: 179.9 E and 179.9 W are ~22.3 km apart at the equator.
ANTIMERIDIAN_EAST = (0.0, 179.9)
ANTIMERIDIAN_WEST = (0.0, -179.9)


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "fixture")
    env.setdefault("GIT_AUTHOR_EMAIL", "fixture@example.test")
    env.setdefault("GIT_COMMITTER_NAME", "fixture")
    env.setdefault("GIT_COMMITTER_EMAIL", "fixture@example.test")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}")
    return proc


def _write(root: Path, rel_path: str, content: str) -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_json(root: Path, rel_path: str, payload: dict) -> Path:
    return _write(root, rel_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _add_bundle(root: Path, bundle: str, metadata: dict, *, summary: str = "# Summary\n") -> None:
    _write_json(root, f"{bundle}/metadata.json", metadata)
    _write(root, f"{bundle}/summary.md", summary)


def _commit(root: Path, message: str = "fixture") -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)


@pytest.fixture()
def library(tmp_path: Path) -> Path:
    root = tmp_path / "Library"
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", ".")
    _write_json(root, "config.json", CONFIG)
    _write(root, "README.md", "# Biota Library\n")

    _add_bundle(root, "Animals/panthera-tigris", SPECIES_META, summary="# Tiger\n")
    _add_bundle(root, "Plants/bambusa-vulgaris", BAMBOO_META, summary="# Bamboo\n")
    _add_bundle(root, "Plants/ginkgo-biloba", GINKGO_META, summary="# Ginkgo\n")
    _add_bundle(root, "Animals/vulpes-vulpes", NO_GPS_META, summary="# Fox\n")
    _add_bundle(
        root,
        "Animals/antimeridian-east",
        {
            "id": "antimeridian-east",
            "title": "Antimeridian east record",
            "source": "field-survey",
            "stage": "library",
            "captured": "2026-01-10",
            "tags": ["biota/animal"],
            "observations": [
                {"lat": ANTIMERIDIAN_EAST[0], "lon": ANTIMERIDIAN_EAST[1], "place": "East"}
            ],
        },
        summary="# East\n",
    )
    _add_bundle(
        root,
        "Animals/antimeridian-west",
        {
            "id": "antimeridian-west",
            "title": "Antimeridian west record",
            "source": "field-survey",
            "stage": "library",
            "captured": "2026-01-11",
            "tags": ["biota/animal"],
            "observations": [
                {"lat": ANTIMERIDIAN_WEST[0], "lon": ANTIMERIDIAN_WEST[1], "place": "West"}
            ],
        },
        summary="# West\n",
    )
    _commit(root, "fixture: biota library")
    return root


@pytest.fixture()
def index(library: Path, tmp_path: Path) -> Index:
    idx = Index(tmp_path / "index.sqlite3", library)
    idx.build()
    yield idx
    idx.close()


@pytest.fixture()
def search_manager(library: Path, tmp_path: Path):
    manager = IndexManager(Index(tmp_path / "tool.sqlite3", library), watch=False)
    manager.start()
    try:
        yield manager
    finally:
        manager.stop()


def _work_ids(index: Index, **kwargs: Any) -> list[str]:
    works, _ = search(index, Query(**kwargs))
    return [work.work_id for work in works]


def _bbox(lat_min: float, lat_max: float, lon_min: float, lon_max: float) -> dict[str, float]:
    return {
        "lat_min": lat_min,
        "lat_max": lat_max,
        "lon_min": lon_min,
        "lon_max": lon_max,
    }


TAIZHOU_BBOX = _bbox(28.0, 29.0, 121.0, 122.0)
HANGZHOU_BBOX = _bbox(30.0, 31.0, 120.0, 121.0)
SHANGHAI_BBOX = _bbox(31.0, 32.0, 121.0, 122.0)
TOKYO_BBOX = _bbox(35.0, 36.5, 139.0, 140.0)


# --------------------------------------------------------------------------- #
# Haversine helper
# --------------------------------------------------------------------------- #


def test_haversine_distance_matches_known_values_and_is_symmetric() -> None:
    assert haversine_km(0.0, 0.0, 0.0, 0.0) == 0.0
    # One degree of latitude is ~111.195 km on a sphere.
    assert haversine_km(0.0, 0.0, 1.0, 0.0) == pytest.approx(111.195, rel=1e-4)
    assert haversine_km(0.0, 0.0, 0.0, 1.0) == pytest.approx(111.195, rel=1e-4)
    assert haversine_km(52.5200, 13.4050, 48.8566, 2.3522) == pytest.approx(
        877.5, abs=1.0
    )
    assert haversine_km(*TAIZHOU, *HANGZHOU) == pytest.approx(216.5, abs=1.0)
    assert haversine_km(*TAIZHOU, *HANGZHOU) == pytest.approx(
        haversine_km(*HANGZHOU, *TAIZHOU), rel=1e-12
    )
    # Antipodal points: half the circumference.
    assert haversine_km(0.0, 0.0, 0.0, 180.0) == pytest.approx(
        math.pi * EARTH_RADIUS_KM, rel=1e-9
    )


# --------------------------------------------------------------------------- #
# Index population
# --------------------------------------------------------------------------- #


def test_entry_gps_table_is_populated_for_any_metadata_location(library: Path) -> None:
    idx = Index(library.parent / "obs.sqlite3", library)
    idx.build()
    try:
        rows = idx.conn.execute(
            "SELECT field, position, lat, lon, alt_m FROM entry_gps g "
            "JOIN entries e ON e.id = g.entry_id "
            "WHERE e.entry_id = 'AN-panthera-tigris' ORDER BY position"
        ).fetchall()
        assert [row["field"] for row in rows] == ["observations", "observations"]
        assert [row["position"] for row in rows] == [0, 1]
        first = dict(rows[0])
        assert first["lat"] == TAIZHOU[0]
        assert first["lon"] == TAIZHOU[1]
        assert first["alt_m"] == 12.5
        assert dict(rows[1])["lat"] == HANGZHOU[0]
        assert dict(rows[1])["lon"] == HANGZHOU[1]

        # An observation without coordinates contributes no GPS row at all.
        no_gps_rows = idx.conn.execute(
            "SELECT count(*) FROM entry_gps g JOIN entries e ON e.id = g.entry_id "
            "WHERE e.entry_id = 'AN-vulpes-vulpes'"
        ).fetchone()[0]
        assert no_gps_rows == 0

        # Every table in the schema is generic: the legacy hardcoded table is gone.
        tables = {
            row[0]
            for row in idx.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "entry_gps" in tables
        assert "entry_observations" not in tables
    finally:
        idx.close()


def test_entries_without_coordinates_have_no_gps_rows_and_invalid_values_are_skipped(
    library: Path, tmp_path: Path
) -> None:
    idx = Index(tmp_path / "invalid-obs.sqlite3", library)
    idx.build()
    try:
        _add_bundle(
            library,
            "Animals/invalid-observations",
            {
                "id": "invalid-observations",
                "title": "Invalid observation shapes",
                "captured": "2026-01-01",
                "observations": [
                    "not a dict",
                    {"lat": "28.5", "lon": 121.0, "place": "string lat"},
                    {"lat": True, "lon": 121.0},
                    {"lat": 99.0, "lon": 121.0},
                    {"lat": 28.0, "lon": 181.0},
                    {"lat": 28.0, "lon": 121.0, "alt_m": "high", "score": True},
                ],
            },
        )
        _add_bundle(library, "Animals/no-observations", {"id": "no-observations", "title": "None"})
        manager = IndexManager(Index(tmp_path / "invalid-refresh.sqlite3", library), watch=False)
        manager.start()
        try:
            rows = manager.index.conn.execute(
                "SELECT position, lat, lon, alt_m FROM entry_gps g "
                "JOIN entries e ON e.id = g.entry_id "
                "WHERE e.entry_id = 'AN-invalid-observations' ORDER BY position"
            ).fetchall()
            # Only the last dict carries valid finite in-range coordinates; the
            # non-dict item, string/boolean coordinates and out-of-range pairs
            # are skipped, and non-numeric alt_m becomes NULL.
            assert [row["position"] for row in rows] == [5]
            assert [(row["lat"], row["lon"]) for row in rows] == [(28.0, 121.0)]
            assert rows[-1]["alt_m"] is None

            none_rows = manager.index.conn.execute(
                "SELECT count(*) FROM entry_gps g JOIN entries e ON e.id = g.entry_id "
                "WHERE e.entry_id = 'AN-no-observations'"
            ).fetchone()[0]
            assert none_rows == 0
        finally:
            manager.stop()
    finally:
        idx.close()


# --------------------------------------------------------------------------- #
# Generic GPS extraction (no hardcoded field name)
# --------------------------------------------------------------------------- #


def _gps_library(tmp_path: Path, bundles: dict[str, dict]) -> Index:
    """Build a disposable index whose bundles carry arbitrary metadata shapes."""
    root = tmp_path / "GenericLibrary"
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", ".")
    _write_json(root, "config.json", CONFIG)
    _write(root, "README.md", "# Generic GPS Library\n")
    for bundle, metadata in bundles.items():
        _add_bundle(root, bundle, metadata)
    _commit(root, "fixture: generic gps")
    idx = Index(tmp_path / "generic.sqlite3", root)
    idx.build()
    return idx


def test_top_level_lat_lon_is_indexed_and_searchable(tmp_path: Path) -> None:
    # Shanghai coordinates at the top level of metadata.json.
    idx = _gps_library(
        tmp_path,
        {
            "Animals/top-level": {
                "id": "top-level",
                "title": "Top level coordinates",
                "captured": "2026-01-01",
                "lat": 31.2304,
                "lon": 121.4737,
                "alt_m": 4.5,
            },
        },
    )
    try:
        rows = idx.conn.execute(
            "SELECT field, position, lat, lon, alt_m FROM entry_gps g "
            "JOIN entries e ON e.id = g.entry_id WHERE e.entry_id = 'AN-top-level'"
        ).fetchall()
        assert [tuple(row) for row in rows] == [("", -1, 31.2304, 121.4737, 4.5)]
        assert _work_ids(idx, bbox=SHANGHAI_BBOX) == ["AN-top-level"]
        assert _work_ids(idx, near=(31.2304, 121.4737), radius_km=1.0) == ["AN-top-level"]
    finally:
        idx.close()


def test_top_level_nested_location_object_is_indexed_and_searchable(tmp_path: Path) -> None:
    idx = _gps_library(
        tmp_path,
        {
            "Animals/nested-location": {
                "id": "nested-location",
                "title": "Nested location object",
                "captured": "2026-01-01",
                "location": {
                    "lat": TAIZHOU[0],
                    "lon": TAIZHOU[1],
                    "place": "Taizhou coast",
                },
            },
        },
    )
    try:
        rows = idx.conn.execute(
            "SELECT field, position, lat, lon FROM entry_gps g "
            "JOIN entries e ON e.id = g.entry_id WHERE e.entry_id = 'AN-nested-location'"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            ("location", -1, TAIZHOU[0], TAIZHOU[1])
        ]
        assert _work_ids(idx, bbox=TAIZHOU_BBOX) == ["AN-nested-location"]
        assert _work_ids(idx, near=TAIZHOU, radius_km=1.0) == ["AN-nested-location"]
        # Nested scalar sub-fields are addressable under dotted keys.
        assert _work_ids(idx, fields={"location.place": "Taizhou coast"}) == [
            "AN-nested-location"
        ]
        assert _work_ids(
            idx, fields={"location.place": {"contains": "taizhou"}}
        ) == ["AN-nested-location"]
        # Free text matches nested scalar values too.
        assert _work_ids(idx, text="Taizhou coast") == ["AN-nested-location"]
    finally:
        idx.close()


def test_arbitrary_object_array_is_geocoded_and_addressable_by_dotted_fields(
    tmp_path: Path,
) -> None:
    idx = _gps_library(
        tmp_path,
        {
            "Animals/visits": {
                "id": "visits",
                "title": "Visits array",
                "captured": "2026-01-01",
                "visits": [
                    {
                        "lat": TAIZHOU[0],
                        "lon": TAIZHOU[1],
                        "note": "morning survey",
                        "source": "camera-trap",
                        "score": 0.62,
                    },
                    {
                        "lat": HANGZHOU[0],
                        "lon": HANGZHOU[1],
                        "note": "evening survey",
                        "source": "plantnet",
                        "score": 0.91,
                    },
                ],
            },
        },
    )
    try:
        rows = idx.conn.execute(
            "SELECT position, lat, lon FROM entry_gps g "
            "JOIN entries e ON e.id = g.entry_id WHERE e.entry_id = 'AN-visits' "
            "ORDER BY position"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            (0, TAIZHOU[0], TAIZHOU[1]),
            (1, HANGZHOU[0], HANGZHOU[1]),
        ]
        assert _work_ids(idx, bbox=TAIZHOU_BBOX) == ["AN-visits"]
        assert _work_ids(idx, near=HANGZHOU, radius_km=1.0) == ["AN-visits"]
        # Dotted fields filtering over the object array.
        assert _work_ids(idx, fields={"visits.note": {"contains": "morning"}}) == [
            "AN-visits"
        ]
        assert _work_ids(idx, fields={"visits.source": "plantnet"}) == ["AN-visits"]
        assert _work_ids(
            idx, fields={"visits.source": "plantnet", "visits.score": {"gte": 0.9}}
        ) == ["AN-visits"]
        assert _work_ids(
            idx, fields={"visits.source": "plantnet", "visits.score": {"gte": 0.95}}
        ) == []
        # Free text matches scalar values inside the array.
        assert _work_ids(idx, text="evening survey") == ["AN-visits"]
    finally:
        idx.close()


def test_dotted_fields_filter_object_arrays_and_nested_objects(index: Index) -> None:
    # observations.source and observations.score live inside the Biota array.
    assert _work_ids(
        index,
        fields={"observations.source": "plantnet"},
    ) == []
    assert _work_ids(
        index,
        fields={"observations.source": "camera-trap"},
    ) == ["AN-panthera-tigris"]
    assert _work_ids(
        index,
        fields={"observations.source": "camera-trap", "observations.score": {"gte": 0.5}},
    ) == ["AN-panthera-tigris"]
    assert _work_ids(
        index,
        fields={"observations.source": "camera-trap", "observations.score": {"gte": 0.95}},
    ) == []
    assert _work_ids(
        index,
        fields={"observations.place": {"contains": "临海"}},
    ) == []
    assert _work_ids(
        index,
        fields={"observations.place": {"contains": "台州"}},
    ) == ["AN-panthera-tigris"]
    assert _work_ids(
        index,
        fields={"observation_summary.region": "Zhejiang"},
    ) == ["AN-panthera-tigris"]
    assert _work_ids(
        index,
        fields={"observation_summary.count": {"gte": 2}},
    ) == ["AN-panthera-tigris"]
    assert _work_ids(
        index,
        fields={"observations.observer.name": "L. Chen"},
    ) == []
    # Nested sub-fields are not confused with the top-level field name.
    assert _work_ids(index, fields={"observations": "camera-trap"}) == []


def test_index_module_contains_no_hardcoded_observations_logic() -> None:
    ones = Path(__file__).resolve().parents[1] / "src" / "annex_library" / "index.py"
    text = ones.read_text(encoding="utf-8")
    # The only permitted occurrence is the legacy table name in the DROP list
    # of ``Index._rewrite`` so older caches are cleaned up; no code path may
    # hardcode the ``observations`` metadata field.
    occurrences = [line.strip() for line in text.splitlines() if "observations" in line]
    assert occurrences == ['"entry_observations",']


# --------------------------------------------------------------------------- #
# bbox searches
# --------------------------------------------------------------------------- #


def test_bbox_matches_each_region_and_returns_the_species_once(index: Index) -> None:
    works, summary = search(index, Query(bbox=TAIZHOU_BBOX))
    assert [work.work_id for work in works] == ["AN-panthera-tigris"]
    assert summary["total_works"] == 1
    # Both Taizhou and Hangzhou observations were matched above; asking for
    # either region still returns the species exactly once.
    hangzhou, _ = search(index, Query(bbox=HANGZHOU_BBOX))
    assert [work.work_id for work in hangzhou] == ["AN-panthera-tigris"]
    assert summary["filters"]["bbox"] == TAIZHOU_BBOX

    shanghai, _ = search(index, Query(bbox=SHANGHAI_BBOX))
    assert [work.work_id for work in shanghai] == ["PL-bambusa-vulgaris"]

    tokyo, _ = search(index, Query(bbox=TOKYO_BBOX))
    assert [work.work_id for work in tokyo] == ["PL-ginkgo-biloba"]


def test_bbox_preserves_all_observations_and_unknown_fields(index: Index) -> None:
    works, _ = search(index, Query(bbox=TAIZHOU_BBOX))
    version = works[0].versions[0]
    observations = version["extra"]["observations"]
    assert len(observations) == 2
    assert observations[0]["lat"] == TAIZHOU[0]
    assert observations[0]["lon"] == TAIZHOU[1]
    assert observations[0]["place"] == "台州 Taizhou"
    assert observations[0]["observer"] == {"name": "L. Chen", "affiliation": "ZJ Survey"}
    assert observations[1]["lat"] == HANGZHOU[0]
    assert observations[1]["place"] == "杭州 Hangzhou, Zhejiang"
    # The matched version also carries the top-level custom fields.
    assert version["extra"]["common_name"] == "Amur tiger"
    assert version["extra"]["habitat"] == "forest"


def test_bbox_excludes_non_matching_regions(index: Index) -> None:
    # A box that covers neither Taizhou nor Hangzhou contains nothing.
    empty, summary = search(index, Query(bbox=_bbox(10.0, 11.0, 10.0, 11.0)))
    assert empty == []
    assert summary["total_works"] == 0

    # A box covering Hangzhou but only the southern half of Shanghai.
    only_hangzhou, _ = search(index, Query(bbox=HANGZHOU_BBOX))
    assert [work.work_id for work in only_hangzhou] == ["AN-panthera-tigris"]

    # Entries without coordinates never match a GPS box.
    works, _ = search(index, Query(bbox=_bbox(-90.0, 90.0, -180.0, 180.0)))
    assert "AN-vulpes-vulpes" not in [work.work_id for work in works]
    assert set(_work_ids(index, bbox=_bbox(-90.0, 90.0, -180.0, 180.0))) == {
        "AN-panthera-tigris",
        "PL-bambusa-vulgaris",
        "PL-ginkgo-biloba",
        "AN-antimeridian-east",
        "AN-antimeridian-west",
    }


def test_bbox_boundaries_are_inclusive(index: Index) -> None:
    point = _bbox(TAIZHOU[0], TAIZHOU[0], TAIZHOU[1], TAIZHOU[1])
    assert _work_ids(index, bbox=point) == ["AN-panthera-tigris"]

    just_off = _bbox(
        TAIZHOU[0] + 1e-6, TAIZHOU[0] + 1e-6, TAIZHOU[1], TAIZHOU[1]
    )
    assert _work_ids(index, bbox=just_off) == []


# --------------------------------------------------------------------------- #
# near + radius_km
# --------------------------------------------------------------------------- #


def test_near_radius_uses_exact_haversine_distance(index: Index) -> None:
    distance_km = haversine_km(*TAIZHOU, *HANGZHOU)
    # A radius just above the exact distance includes Hangzhou; just below
    # excludes it, while the Taizhou observation stays within any small radius.
    assert _work_ids(index, near=TAIZHOU, radius_km=distance_km + 1e-6) == [
        "AN-panthera-tigris"
    ]
    # The species is returned once either way because its Taizhou observation
    # is at distance zero from the centre.
    assert _work_ids(index, near=TAIZHOU, radius_km=distance_km - 1e-6) == [
        "AN-panthera-tigris"
    ]

    # The boundary is enforced by distance and not by the bounding box: a
    # second species placed exactly at the radius edge.
    edge_radius = 50.0
    edge_distance_km = 50.0 - 0.05
    # Move due east from Taizhou by a known distance to get an edge point.
    delta_lon = math.degrees(
        edge_distance_km / (EARTH_RADIUS_KM * math.cos(math.radians(TAIZHOU[0])))
    )
    edge_lon = TAIZHOU[1] + delta_lon
    add_meta = {
        "id": "edge-species",
        "title": "Edge species",
        "captured": "2026-01-02",
        "observations": [{"lat": TAIZHOU[0], "lon": edge_lon, "place": "Edge"}],
    }
    _add_bundle(index.library_root, "Animals/edge-species", add_meta)
    manager = IndexManager(Index(index.path.parent / "edge.sqlite3", index.library_root), watch=False)
    manager.start()
    try:
        # The edge point is ~49.95 km away: inside 50.0, outside 49.9.
        works = _work_ids(
            manager.index, near=TAIZHOU, radius_km=edge_radius
        )
        assert "AN-edge-species" in works
        works = _work_ids(manager.index, near=TAIZHOU, radius_km=49.9)
        assert "AN-edge-species" not in works
    finally:
        manager.stop()


def test_near_radius_orders_nearest_first_with_deterministic_ties(index: Index) -> None:
    # Centre at Hangzhou: panthera (~0 km) < bamboo (~170 km) < ginkgo (~1750 km).
    works, summary = search(index, Query(near=HANGZHOU, radius_km=200.0))
    order = [work.work_id for work in works]
    assert order[:2] == ["AN-panthera-tigris", "PL-bambusa-vulgaris"]
    assert "PL-ginkgo-biloba" not in order
    assert summary["filters"]["near"] == f"{HANGZHOU[0]},{HANGZHOU[1]}"
    assert summary["filters"]["radius_km"] == 200.0

    # With a wide radius the far species is last.
    wide, _ = search(index, Query(near=HANGZHOU, radius_km=5000.0))
    wide_order = [work.work_id for work in wide]
    assert wide_order == ["AN-panthera-tigris", "PL-bambusa-vulgaris", "PL-ginkgo-biloba"]

    # Two species at exactly the same point tie-break by DOI presence, captured
    # date, title and entry_id, never by insertion order.
    _write_json(
        index.library_root,
        "Animals/coincident-a/metadata.json",
        {
            "id": "coincident-a",
            "title": "Coincident A",
            "captured": "2026-01-01",
            "observations": [{"lat": TAIZHOU[0], "lon": TAIZHOU[1]}],
        },
    )
    _write_json(
        index.library_root,
        "Animals/coincident-b/metadata.json",
        {
            "id": "coincident-b",
            "title": "Coincident B",
            "captured": "2026-01-02",
            "observations": [{"lat": TAIZHOU[0], "lon": TAIZHOU[1]}],
        },
    )
    manager = IndexManager(
        Index(index.path.parent / "coincident.sqlite3", index.library_root), watch=False
    )
    manager.start()
    try:
        works, _ = search(
            manager.index, Query(near=TAIZHOU, radius_km=1.0, title="Coincident")
        )
        assert [work.work_id for work in works] == [
            "AN-coincident-b",
            "AN-coincident-a",
        ]
    finally:
        manager.stop()


def test_radius_zero_matches_exact_coordinates_only(index: Index) -> None:
    works, summary = search(index, Query(near=TAIZHOU, radius_km=0.0))
    assert [work.work_id for work in works] == ["AN-panthera-tigris"]
    assert summary["filters"]["radius_km"] == 0.0

    # A tiny offset does not match at radius 0.
    assert _work_ids(index, near=(TAIZHOU[0] + 1e-7, TAIZHOU[1]), radius_km=0.0) == []


def test_near_radius_crosses_the_antimeridian(index: Index) -> None:
    # A radius of 25 km around 179.9 E covers 179.9 W (~22.3 km away).
    works, _ = search(
        index, Query(near=ANTIMERIDIAN_EAST, radius_km=25.0)
    )
    order = [work.work_id for work in works]
    assert order[0] == "AN-antimeridian-east"
    assert "AN-antimeridian-west" in order

    # A radius of 10 km stays on the eastern side only.
    tight, _ = search(index, Query(near=ANTIMERIDIAN_EAST, radius_km=10.0))
    assert [work.work_id for work in tight] == ["AN-antimeridian-east"]

    # The same works from the western side: 179.9 W centre reaches 179.9 E.
    west, _ = search(index, Query(near=ANTIMERIDIAN_WEST, radius_km=25.0))
    west_order = [work.work_id for work in west]
    assert west_order[0] == "AN-antimeridian-west"
    assert "AN-antimeridian-east" in west_order

    tight_west, _ = search(index, Query(near=ANTIMERIDIAN_WEST, radius_km=10.0))
    assert [work.work_id for work in tight_west] == ["AN-antimeridian-west"]


def test_polar_near_radius_skips_longitude_wrap_filter(index: Index) -> None:
    # At the pole every longitude is within the latitude band; the exact
    # Haversine predicate decides. A 200 km radius from the North Pole covers
    # latitudes >= ~88.2.
    _write_json(
        index.library_root,
        "Animals/polar/metadata.json",
        {
            "id": "polar",
            "title": "Polar record",
            "captured": "2026-01-03",
            "observations": [{"lat": 89.5, "lon": 45.0}],
        },
    )
    manager = IndexManager(
        Index(index.path.parent / "polar.sqlite3", index.library_root), watch=False
    )
    manager.start()
    try:
        works, _ = search(manager.index, Query(near=(90.0, 0.0), radius_km=200.0))
        assert [work.work_id for work in works] == ["AN-polar"]
        works, _ = search(manager.index, Query(near=(90.0, 0.0), radius_km=20.0))
        assert works == []
    finally:
        manager.stop()


def test_near_and_bbox_must_be_satisfied_by_the_same_observation(index: Index) -> None:
    # The Taizhou observation is inside the bbox; the Hangzhou observation is
    # near the Hangzhou centre. A record whose pair of observations separately
    # satisfy the two conditions but no single observation satisfies both must
    # not match.
    split_meta = {
        "id": "split-observations",
        "title": "Split observations",
        "captured": "2026-01-04",
        "observations": [
            {"lat": TAIZHOU[0], "lon": TAIZHOU[1]},
            {"lat": 40.0, "lon": 116.0},  # Beijing
        ],
    }
    _write_json(
        index.library_root, "Animals/split-observations/metadata.json", split_meta
    )
    manager = IndexManager(
        Index(index.path.parent / "split.sqlite3", index.library_root), watch=False
    )
    manager.start()
    try:
        # bbox around Beijing + near Taizhou: panthera has a Taizhou
        # observation and no Beijing one, so it must not match; the split
        # record has both, but no single observation is in Beijing and near
        # Taizhou.
        works, _ = search(
            manager.index,
            Query(
                bbox=_bbox(39.0, 41.0, 115.0, 117.0),
                near=TAIZHOU,
                radius_km=5.0,
            ),
        )
        assert works == []

        # Same observation satisfies both: a bbox around Taizhou plus a near
        # at Taizhou matches the species.
        works, _ = search(
            manager.index,
            Query(bbox=TAIZHOU_BBOX, near=TAIZHOU, radius_km=5.0),
        )
        assert "AN-panthera-tigris" in [work.work_id for work in works]
    finally:
        manager.stop()


# --------------------------------------------------------------------------- #
# Free-text place matching
# --------------------------------------------------------------------------- #


def test_text_search_matches_observation_place_chinese_and_english(index: Index) -> None:
    assert _work_ids(index, text="台州") == ["AN-panthera-tigris"]
    assert _work_ids(index, text="Taizhou") == ["AN-panthera-tigris"]
    assert _work_ids(index, text="taizhou zhejiang") == ["AN-panthera-tigris"]
    assert _work_ids(index, text="Hangzhou") == ["AN-panthera-tigris"]
    assert _work_ids(index, text="杭州") == ["AN-panthera-tigris"]
    assert _work_ids(index, text="Shanghai") == ["PL-bambusa-vulgaris"]
    assert _work_ids(index, text="Tokyo") == ["PL-ginkgo-biloba"]

    # A place term that exists only in an observation still matches; a
    # non-matching term does not.
    assert _work_ids(index, text="Unknown field site") == ["AN-vulpes-vulpes"]
    assert _work_ids(index, text="Atlantis") == []

    # Every term must match: combining a title word with a place word.
    assert _work_ids(index, text="observations Taizhou") == ["AN-panthera-tigris"]
    assert _work_ids(index, text="observations Shanghai") == ["PL-bambusa-vulgaris"]
    assert _work_ids(index, text="observations Atlantis") == []


# --------------------------------------------------------------------------- #
# Combination with existing filters
# --------------------------------------------------------------------------- #


def test_bbox_combines_with_title_tags_collection_fields_text_and_dates(index: Index) -> None:
    assert _work_ids(index, bbox=TAIZHOU_BBOX, title="tiger") == ["AN-panthera-tigris"]
    assert _work_ids(index, bbox=TAIZHOU_BBOX, title="bamboo") == []

    assert _work_ids(index, bbox=TAIZHOU_BBOX, tags=["biota/animal"]) == [
        "AN-panthera-tigris"
    ]
    assert _work_ids(index, bbox=TAIZHOU_BBOX, tags=["biota/plant"]) == []

    assert _work_ids(index, bbox=TAIZHOU_BBOX, collection="Animals") == [
        "AN-panthera-tigris"
    ]
    assert _work_ids(index, bbox=TAIZHOU_BBOX, collection="Plants") == []

    assert _work_ids(index, bbox=TAIZHOU_BBOX, fields={"habitat": "forest"}) == [
        "AN-panthera-tigris"
    ]
    assert _work_ids(index, bbox=TAIZHOU_BBOX, fields={"habitat": "desert"}) == []

    assert _work_ids(index, bbox=TAIZHOU_BBOX, text="台州") == ["AN-panthera-tigris"]
    assert _work_ids(index, bbox=TAIZHOU_BBOX, text="Hangzhou") == [
        "AN-panthera-tigris"
    ]
    assert _work_ids(index, bbox=TAIZHOU_BBOX, text="Shanghai") == []

    assert _work_ids(
        index,
        bbox=TAIZHOU_BBOX,
        captured_from="2026-02-01",
        captured_to="2026-03-31",
    ) == ["AN-panthera-tigris"]
    assert (
        _work_ids(index, bbox=TAIZHOU_BBOX, captured_from="2026-03-02") == []
    )
    assert (
        _work_ids(index, bbox=TAIZHOU_BBOX, captured_to="2026-02-28") == []
    )


def test_near_radius_combines_with_title_tags_collection_fields_text_and_dates(
    index: Index,
) -> None:
    near_taizhou = dict(near=TAIZHOU, radius_km=10.0)
    assert _work_ids(index, **near_taizhou, title="tiger") == ["AN-panthera-tigris"]
    assert _work_ids(index, **near_taizhou, title="bamboo") == []
    assert _work_ids(index, **near_taizhou, tags=["biota/animal"]) == [
        "AN-panthera-tigris"
    ]
    assert _work_ids(index, **near_taizhou, tags=["biota/plant"]) == []
    assert _work_ids(index, **near_taizhou, collection="Animals") == [
        "AN-panthera-tigris"
    ]
    assert _work_ids(index, **near_taizhou, collection="Plants") == []
    assert _work_ids(index, **near_taizhou, fields={"common_name": "Amur tiger"}) == [
        "AN-panthera-tigris"
    ]
    assert _work_ids(index, **near_taizhou, fields={"common_name": "Giant panda"}) == []
    assert _work_ids(index, **near_taizhou, text="Taizhou") == ["AN-panthera-tigris"]
    assert _work_ids(index, **near_taizhou, text="Tokyo") == []
    assert _work_ids(
        index,
        **near_taizhou,
        captured_from="2026-03-01",
        captured_to="2026-03-01",
    ) == ["AN-panthera-tigris"]
    assert _work_ids(index, **near_taizhou, captured_from="2026-03-02") == []


def test_entries_without_gps_never_match_gps_filters_but_match_normal_filters(
    index: Index,
) -> None:
    # Normal filters still find the coordinate-less entry.
    assert _work_ids(index, text="Vulpes") == ["AN-vulpes-vulpes"]
    assert set(_work_ids(index, tags=["biota/animal"])) == {
        "AN-panthera-tigris",
        "AN-antimeridian-east",
        "AN-antimeridian-west",
        "AN-vulpes-vulpes",
    }
    assert _work_ids(index, text="Unknown field site") == ["AN-vulpes-vulpes"]

    # GPS filters never return it, even for a whole-world box or near radius.
    assert "AN-vulpes-vulpes" not in _work_ids(
        index, bbox=_bbox(-90.0, 90.0, -180.0, 180.0)
    )
    assert "AN-vulpes-vulpes" not in _work_ids(index, near=TAIZHOU, radius_km=1.0)
    # Combined: tag matches both animals, GPS keeps only the geotagged one.
    assert set(_work_ids(
        index, tags=["biota/animal"], bbox=_bbox(-90.0, 90.0, -180.0, 180.0)
    )) == {
        "AN-panthera-tigris",
        "AN-antimeridian-east",
        "AN-antimeridian-west",
    }
    assert _work_ids(
        index, tags=["biota/animal"], near=TAIZHOU, radius_km=50.0
    ) == ["AN-panthera-tigris"]


def test_summary_echoes_gps_filters(index: Index) -> None:
    _, summary = search(index, Query())
    assert summary["filters"]["bbox"] is None
    assert summary["filters"]["near"] is None
    assert summary["filters"]["radius_km"] is None

    _, summary = search(index, Query(bbox=TAIZHOU_BBOX))
    assert summary["filters"]["bbox"] == TAIZHOU_BBOX
    assert summary["filters"]["near"] is None
    assert summary["filters"]["radius_km"] is None

    _, summary = search(
        index,
        Query(near=TAIZHOU, near_raw=" 28.675619 , 121.431817 ", radius_km=10.0),
    )
    assert summary["filters"]["near"] == " 28.675619 , 121.431817 "
    assert summary["filters"]["radius_km"] == 10.0

    # Without near_raw the point is rendered as "lat,lon".
    _, summary = search(index, Query(near=TAIZHOU, radius_km=0.0))
    assert summary["filters"]["near"] == f"{TAIZHOU[0]},{TAIZHOU[1]}"


# --------------------------------------------------------------------------- #
# Tool validation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "bbox",
    [
        "not-a-dict",
        ["lat_min", "lat_max", "lon_min", "lon_max"],
        {},
        {"lat_min": 28.0, "lat_max": 29.0, "lon_min": 121.0},
        {"lat_min": 28.0, "lat_max": 29.0, "lon_min": 121.0, "lon_max": 122.0, "extra": 1},
        {"lat_min": 29.0, "lat_max": 28.0, "lon_min": 121.0, "lon_max": 122.0},
        {"lat_min": 28.0, "lat_max": 29.0, "lon_min": 122.0, "lon_max": 121.0},
        {"lat_min": -91.0, "lat_max": 29.0, "lon_min": 121.0, "lon_max": 122.0},
        {"lat_min": 28.0, "lat_max": 91.0, "lon_min": 121.0, "lon_max": 122.0},
        {"lat_min": 28.0, "lat_max": 29.0, "lon_min": -181.0, "lon_max": 122.0},
        {"lat_min": 28.0, "lat_max": 29.0, "lon_min": 121.0, "lon_max": 181.0},
        {"lat_min": True, "lat_max": 29.0, "lon_min": 121.0, "lon_max": 122.0},
        {"lat_min": "28.0", "lat_max": 29.0, "lon_min": 121.0, "lon_max": 122.0},
        {"lat_min": None, "lat_max": 29.0, "lon_min": 121.0, "lon_max": 122.0},
        {"lat_min": float("nan"), "lat_max": 29.0, "lon_min": 121.0, "lon_max": 122.0},
        {"lat_min": float("inf"), "lat_max": 29.0, "lon_min": 121.0, "lon_max": 122.0},
        {"lat_min": 28.0, "lat_max": 29.0, "lon_min": [121.0], "lon_max": 122.0},
    ],
)
def test_annex_lib_search_rejects_invalid_bbox(search_manager, bbox: object) -> None:
    with pytest.raises(ToolError) as failure:
        annex_lib_search(search_manager, bbox=bbox)
    assert failure.value.code == "invalid_argument"
    assert "bbox" in str(failure.value)


@pytest.mark.parametrize(
    ("near", "radius_km"),
    [
        ("28.675619", 10.0),
        ("28.675619,121.431817,10", 10.0),
        ("abc,121.431817", 10.0),
        ("28.675619,abc", 10.0),
        ("", 10.0),
        ("  ", 10.0),
        ("91.0,121.431817", 10.0),
        ("-91.0,121.431817", 10.0),
        ("28.675619,181.0", 10.0),
        ("28.675619,-181.0", 10.0),
        ("nan,121.431817", 10.0),
        ("28.675619,inf", 10.0),
        (28.675619, 10.0),
        (None, 10.0),
        ("28.675619,121.431817", -1.0),
        ("28.675619,121.431817", float("nan")),
        ("28.675619,121.431817", float("inf")),
        ("28.675619,121.431817", True),
        ("28.675619,121.431817", "10"),
        ("28.675619,121.431817", None),
    ],
)
def test_annex_lib_search_rejects_invalid_near_and_radius(
    search_manager, near: object, radius_km: object
) -> None:
    with pytest.raises(ToolError) as failure:
        annex_lib_search(search_manager, near=near, radius_km=radius_km)
    assert failure.value.code == "invalid_argument"


def test_annex_lib_search_requires_near_and_radius_km_together(search_manager) -> None:
    with pytest.raises(ToolError) as failure:
        annex_lib_search(search_manager, radius_km=10.0)
    assert failure.value.code == "invalid_argument"
    assert "near" in str(failure.value)

    with pytest.raises(ToolError) as failure:
        annex_lib_search(search_manager, near="28.675619,121.431817")
    assert failure.value.code == "invalid_argument"
    assert "radius_km" in str(failure.value)


def test_annex_lib_search_requires_a_criterion_and_accepts_bbox_or_near(
    search_manager,
) -> None:
    with pytest.raises(ToolError) as failure:
        annex_lib_search(search_manager)
    assert failure.value.code == "invalid_argument"
    assert "bbox" in str(failure.value)
    assert "near/radius_km" in str(failure.value)

    payload = annex_lib_search(search_manager, bbox=TAIZHOU_BBOX)
    assert [work["work_id"] for work in payload["works"]] == ["AN-panthera-tigris"]
    assert payload["query"]["bbox"] == TAIZHOU_BBOX

    payload = annex_lib_search(
        search_manager, near=" 28.675619 , 121.431817 ", radius_km=10.0
    )
    assert [work["work_id"] for work in payload["works"]] == ["AN-panthera-tigris"]
    assert payload["query"]["near"] == "28.675619 , 121.431817"
    assert payload["query"]["radius_km"] == 10.0


def test_annex_lib_search_gps_combines_with_other_tool_filters(search_manager) -> None:
    payload = annex_lib_search(
        search_manager,
        bbox=TAIZHOU_BBOX,
        tags=["biota/animal"],
        title="tiger",
    )
    assert [work["work_id"] for work in payload["works"]] == ["AN-panthera-tigris"]
    assert payload["query"]["tags"] == ["biota/animal"]
    assert payload["query"]["title"] == "tiger"

    payload = annex_lib_search(
        search_manager,
        near="30.2741,120.1551",
        radius_km=300.0,
        collection="Animals",
    )
    assert [work["work_id"] for work in payload["works"]] == ["AN-panthera-tigris"]

    # Validation errors raised before any index access still use ToolError.
    with pytest.raises(ToolError) as failure:
        annex_lib_search(
            search_manager, bbox={"lat_min": 1.0}, near="1,1", radius_km=1.0
        )
    assert failure.value.code == "invalid_argument"


# --------------------------------------------------------------------------- #
# Rebuild / refresh / schema compatibility
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("old_version", ["5", "6"])
def test_old_index_is_automatically_rebuilt_to_v7_with_gps(
    library: Path, tmp_path: Path, old_version: str
) -> None:
    assert SCHEMA_VERSION == 7
    index_path = tmp_path / f"v{old_version}.sqlite3"
    idx = Index(index_path, library)
    idx.build()
    assert idx.meta("schema_version") == "7"
    idx.close()

    # Downgrade meta as an older cache would look and drop the GPS table (a v6
    # cache would have had ``entry_observations`` instead).
    with sqlite3.connect(index_path) as conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (old_version,))
        conn.execute("DROP TABLE IF EXISTS entry_gps")
        conn.execute("DROP TABLE IF EXISTS entry_observations")
        conn.commit()

    manager = IndexManager(Index(index_path, library), watch=False)
    manager.start()
    try:
        assert manager.index.meta("schema_version") == "7"
        rows = manager.index.conn.execute(
            "SELECT count(*) FROM entry_gps"
        ).fetchone()[0]
        assert rows == 6
        payload = annex_lib_search(manager, bbox=TAIZHOU_BBOX)
        assert [work["work_id"] for work in payload["works"]] == ["AN-panthera-tigris"]
        payload = annex_lib_search(
            manager, near="28.675619,121.431817", radius_km=10.0
        )
        assert [work["work_id"] for work in payload["works"]] == ["AN-panthera-tigris"]
    finally:
        manager.stop()


def test_deleting_the_sqlite_file_and_rebuilding_gives_identical_gps_results(
    library: Path, tmp_path: Path
) -> None:
    index_path = tmp_path / "rebuild.sqlite3"
    idx = Index(index_path, library)
    idx.build()
    first_bbox = _work_ids(idx, bbox=SHANGHAI_BBOX)
    idx.close()

    for suffix in ("", "-wal", "-shm"):
        Path(str(index_path) + suffix).unlink(missing_ok=True)
    assert not index_path.exists()

    rebuilt = Index(index_path, library)
    rebuilt.build()
    try:
        assert _work_ids(rebuilt, bbox=SHANGHAI_BBOX) == first_bbox
        near_works, near_summary = search(
            rebuilt, Query(near=HANGZHOU, radius_km=300.0)
        )
        assert [work.work_id for work in near_works] == [
            "AN-panthera-tigris",
            "PL-bambusa-vulgaris",
        ]
        assert near_summary["filters"]["radius_km"] == 300.0
        count = rebuilt.conn.execute(
            "SELECT count(*) FROM entry_gps"
        ).fetchone()[0]
        assert count == 6
    finally:
        rebuilt.close()


def test_cli_rebuild_repopulates_entry_gps(
    library: Path, tmp_path: Path, capsys
) -> None:
    index_path = tmp_path / "cli-rebuild.sqlite3"
    assert (
        cli.main(
            [
                "search",
                "--library",
                str(library),
                "--index",
                str(index_path),
                "--bbox",
                json.dumps(TAIZHOU_BBOX),
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert [work["work_id"] for work in payload["works"]] == ["AN-panthera-tigris"]

    with sqlite3.connect(index_path) as conn:
        conn.execute("DELETE FROM entry_gps")
        conn.commit()
        assert conn.execute("SELECT count(*) FROM entry_gps").fetchone()[0] == 0

    assert (
        cli.main(
            [
                "rebuild",
                "--library",
                str(library),
                "--index",
                str(index_path),
            ]
        )
        == 0
    )
    capsys.readouterr()
    with sqlite3.connect(index_path) as conn:
        repaired = conn.execute("SELECT count(*) FROM entry_gps").fetchone()[0]
    assert repaired == 6

    assert (
        cli.main(
            [
                "search",
                "--library",
                str(library),
                "--index",
                str(index_path),
                "--near",
                "28.675619,121.431817",
                "--radius-km",
                "10",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert [work["work_id"] for work in payload["works"]] == ["AN-panthera-tigris"]


def test_incremental_refresh_adds_updates_and_removes_gps_rows(
    library: Path, tmp_path: Path
) -> None:
    manager = IndexManager(Index(tmp_path / "refresh-obs.sqlite3", library), watch=False)
    manager.start()
    try:
        assert _work_ids(manager.index, bbox=TAIZHOU_BBOX) == ["AN-panthera-tigris"]

        # 1. Add an uncommitted new bundle with an observation.
        _write_json(
            library,
            "Animals/new-arrival/metadata.json",
            {
                "id": "new-arrival",
                "title": "New arrival",
                "captured": "2026-01-05",
                "observations": [{"lat": 28.7, "lon": 121.5, "place": "New site"}],
            },
        )
        assert manager.refresh_now() is True
        assert "AN-new-arrival" in _work_ids(
            manager.index, bbox=_bbox(28.0, 29.0, 121.0, 122.0)
        )
        assert _work_ids(manager.index, text="New site") == ["AN-new-arrival"]

        # 2. Move an existing bundle's observation to a new coordinate.
        meta_file = library / "Animals/panthera-tigris/metadata.json"
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        meta["observations"] = [
            {"lat": 40.0, "lon": 116.0, "place": "Beijing"}
        ]
        meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        assert manager.refresh_now() is True
        assert "AN-panthera-tigris" not in _work_ids(manager.index, bbox=TAIZHOU_BBOX)
        assert "AN-panthera-tigris" in _work_ids(
            manager.index, bbox=_bbox(39.0, 41.0, 115.0, 117.0)
        )
        assert _work_ids(manager.index, text="Taizhou") == []
        assert _work_ids(manager.index, text="Beijing") == ["AN-panthera-tigris"]
        stale = manager.index.conn.execute(
            "SELECT count(*) FROM entry_gps o JOIN entries e ON e.id = o.entry_id "
            "WHERE e.entry_id = 'AN-panthera-tigris' AND (o.lat = ? OR o.lon = ?)",
            (TAIZHOU[0], TAIZHOU[1]),
        ).fetchone()[0]
        assert stale == 0

        # 3. Remove a bundle's observations entirely.
        meta["observations"] = []
        meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        assert manager.refresh_now() is True
        assert _work_ids(
            manager.index, bbox=_bbox(39.0, 41.0, 115.0, 117.0)
        ) == []
        remaining = manager.index.conn.execute(
            "SELECT count(*) FROM entry_gps o JOIN entries e ON e.id = o.entry_id "
            "WHERE e.entry_id = 'AN-panthera-tigris'"
        ).fetchone()[0]
        assert remaining == 0

        # 4. Delete the bundle file and refresh: the rows must be gone.
        (library / "Animals/new-arrival/metadata.json").unlink()
        (library / "Animals/new-arrival").rmdir()
        assert manager.refresh_now() is True
        assert _work_ids(manager.index, text="New site") == []
        deleted_rows = manager.index.conn.execute(
            "SELECT count(*) FROM entry_gps o JOIN entries e ON e.id = o.entry_id "
            "WHERE e.entry_id = 'AN-new-arrival'"
        ).fetchone()[0]
        assert deleted_rows == 0
    finally:
        manager.stop()


# --------------------------------------------------------------------------- #
# CLI end-to-end
# --------------------------------------------------------------------------- #


def test_cli_search_bbox_inline_json_and_file_payload(
    library: Path, tmp_path: Path, capsys
) -> None:
    index_path = tmp_path / "cli-bbox.sqlite3"
    assert (
        cli.main(
            [
                "search",
                "--library",
                str(library),
                "--index",
                str(index_path),
                "--bbox",
                json.dumps(TAIZHOU_BBOX),
            ]
        )
        == 0
    )
    inline = json.loads(capsys.readouterr().out)
    assert [work["work_id"] for work in inline["works"]] == ["AN-panthera-tigris"]
    assert inline["query"]["bbox"] == TAIZHOU_BBOX

    bbox_file = tmp_path / "bbox.json"
    bbox_file.write_text(json.dumps(HANGZHOU_BBOX), encoding="utf-8")
    assert (
        cli.main(
            [
                "search",
                "--library",
                str(library),
                "--index",
                str(index_path),
                "--bbox",
                f"@{bbox_file}",
            ]
        )
        == 0
    )
    from_file = json.loads(capsys.readouterr().out)
    assert [work["work_id"] for work in from_file["works"]] == ["AN-panthera-tigris"]
    assert from_file["query"]["bbox"] == HANGZHOU_BBOX


def test_cli_search_bbox_accepts_stdin_and_equals_form(
    library: Path, tmp_path: Path, capsys, monkeypatch
) -> None:
    import io

    index_path = tmp_path / "cli-bbox-stdin.sqlite3"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(SHANGHAI_BBOX)))
    assert (
        cli.main(
            [
                "search",
                "--library",
                str(library),
                "--index",
                str(index_path),
                "--bbox",
                "-",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert [work["work_id"] for work in payload["works"]] == ["PL-bambusa-vulgaris"]

    assert (
        cli.main(
            [
                "search",
                "--library",
                str(library),
                "--index",
                str(index_path),
                f"--bbox={json.dumps(TOKYO_BBOX)}",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert [work["work_id"] for work in payload["works"]] == ["PL-ginkgo-biloba"]


def test_cli_search_near_radius_combines_with_tags_and_title(
    library: Path, tmp_path: Path, capsys
) -> None:
    index_path = tmp_path / "cli-near.sqlite3"
    assert (
        cli.main(
            [
                "search",
                "--library",
                str(library),
                "--index",
                str(index_path),
                "--near",
                "28.675619,121.431817",
                "--radius-km",
                "10",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert [work["work_id"] for work in payload["works"]] == ["AN-panthera-tigris"]
    assert payload["query"]["near"] == "28.675619,121.431817"
    assert payload["query"]["radius_km"] == 10.0

    assert (
        cli.main(
            [
                "search",
                "--library",
                str(library),
                "--index",
                str(index_path),
                "--near",
                "28.675619,121.431817",
                "--radius-km",
                "10",
                "--tags",
                "biota/animal",
                "--title",
                "tiger",
            ]
        )
        == 0
    )
    combined = json.loads(capsys.readouterr().out)
    assert [work["work_id"] for work in combined["works"]] == ["AN-panthera-tigris"]
    assert combined["query"]["tags"] == ["biota/animal"]
    assert combined["query"]["title"] == "tiger"

    # A mismatching tag eliminates the match.
    assert (
        cli.main(
            [
                "search",
                "--library",
                str(library),
                "--index",
                str(index_path),
                "--near",
                "28.675619,121.431817",
                "--radius-km",
                "10",
                "--tags",
                "biota/plant",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["total_works"] == 0


@pytest.mark.parametrize(
    ("extra", "expected_code"),
    [
        (["--bbox", "{not json"], "usage"),
        (["--bbox", '{"lat_min": 1}'], "invalid_argument"),
        (["--near", "28.675619,121.431817"], "invalid_argument"),
        (["--radius-km", "10"], "invalid_argument"),
        (["--near", "not-a-coordinate", "--radius-km", "10"], "invalid_argument"),
        (["--near", "28.675619,121.431817", "--radius-km", "-1"], "invalid_argument"),
    ],
)
def test_cli_search_invalid_gps_arguments_report_error_document(
    library: Path, tmp_path: Path, capsys, extra: list[str], expected_code: str
) -> None:
    expected_exit = 2 if expected_code == "usage" else 1
    assert (
        cli.main(
            [
                "search",
                "--library",
                str(library),
                "--index",
                str(tmp_path / "cli-bad-gps.sqlite3"),
                *extra,
            ]
        )
        == expected_exit
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == expected_code


def test_cli_search_bbox_requires_object_payload(
    library: Path, tmp_path: Path, capsys
) -> None:
    assert (
        cli.main(
            [
                "search",
                "--library",
                str(library),
                "--index",
                str(tmp_path / "cli-bbox-array.sqlite3"),
                "--bbox",
                "[1, 2, 3]",
            ]
        )
        == 2
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "usage"
    assert "--bbox" in payload["error"]["message"]
