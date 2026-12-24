"""Presets stay valid, single-collection copies of config.example.json."""

import json
import shutil
from pathlib import Path

import pytest

from annex_library.spec import parse_spec

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = REPO_ROOT / "config.example.json"
PRESETS = REPO_ROOT / "presets"
PRESET_PATHS = sorted(PRESETS.glob("*.json"))

EXAMPLE_SPEC = parse_spec(
    EXAMPLE_PATH.read_text(encoding="utf-8"), source="file", path=EXAMPLE_PATH
)
EXAMPLE_RAW = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))


def parsed(path: Path):
    return parse_spec(path.read_text(encoding="utf-8"), source="file", path=path)


def test_presets_cover_every_example_collection() -> None:
    assert len(PRESET_PATHS) == 7
    assert {path.stem for path in PRESET_PATHS} == set(EXAMPLE_SPEC.collections)


@pytest.mark.parametrize("path", PRESET_PATHS, ids=lambda path: path.stem)
def test_preset_is_a_valid_single_collection_config(path: Path) -> None:
    spec = parsed(path)
    assert spec.schema == 2
    assert spec.source == "file"
    assert spec.path == path
    assert spec.enabled(path.stem)
    assert [name for name in EXAMPLE_SPEC.collections if spec.enabled(name)] == [path.stem]
    assert spec.describe()["format"] == EXAMPLE_SPEC.describe()["format"]
    assert spec.describe()["collections"][path.stem] == EXAMPLE_SPEC.describe()["collections"][path.stem]

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["schema"] == 2
    assert raw["format"] == EXAMPLE_RAW["format"]
    assert raw["collections"] == {path.stem: EXAMPLE_RAW["collections"][path.stem]}


def test_presets_merge_into_one_config() -> None:
    docs = [json.loads(path.read_text(encoding="utf-8")) for path in PRESET_PATHS]
    merged = {
        "schema": docs[0]["schema"],
        "format": docs[0]["format"],
        "collections": {name: col for doc in docs for name, col in doc["collections"].items()},
    }
    assert merged["schema"] == 2
    assert merged["format"] == EXAMPLE_RAW["format"]
    assert merged["collections"] == EXAMPLE_RAW["collections"]
    spec = parse_spec(json.dumps(merged), source="file")
    assert spec.schema == 2
    assert spec.describe()["format"] == EXAMPLE_SPEC.describe()["format"]
    assert spec.describe()["collections"] == EXAMPLE_SPEC.describe()["collections"]


CHEATSHEET_PRESETS = PRESETS / "cheatsheet"
CHEATSHEET_PRESET_PATHS = sorted(CHEATSHEET_PRESETS.glob("*.json"))


def test_cheatsheet_presets_cover_expected_collections() -> None:
    assert {path.stem for path in CHEATSHEET_PRESET_PATHS} == {
        "Hosts",
        "References",
        "Runbooks",
        "Software",
    }


@pytest.mark.parametrize("path", CHEATSHEET_PRESET_PATHS, ids=lambda path: path.stem)
def test_cheatsheet_preset_is_a_valid_schema2_single_collection_config(path: Path) -> None:
    spec = parsed(path)
    assert spec.schema == 2
    assert spec.source == "file"
    assert spec.path == path
    assert list(spec.collections) == [path.stem]
    assert spec.enabled(path.stem)


def test_cheatsheet_presets_share_format_and_merge_cleanly() -> None:
    docs = [json.loads(path.read_text(encoding="utf-8")) for path in CHEATSHEET_PRESET_PATHS]
    assert all(doc["schema"] == 2 for doc in docs)
    assert all(doc["format"] == docs[0]["format"] for doc in docs)
    merged = {
        "schema": docs[0]["schema"],
        "format": docs[0]["format"],
        "collections": {name: col for doc in docs for name, col in doc["collections"].items()},
    }
    spec = parse_spec(json.dumps(merged), source="file")
    assert spec.schema == 2
    assert set(spec.collections) == {"Software", "Hosts", "Runbooks", "References"}


PRESET_BUNDLES = {
    "catalog": {"Vendors", "Products", "Services"},
    "roster": {"People", "Institutions", "Organizations"},
    "vocabulary": {"English", "Chinese", "Japanese", "Other", "Etymology"},
    "biota": {
        "Animals",
        "Plants",
        "Fungi",
        "Bacteria",
        "Archaea",
        "Protists",
        "Viruses",
        "CellLines",
        "References",
        "Observations",
    },
    "games": {
        "Titles",
        "Rules",
        "Patterns",
        "Guides",
        "Paths",
        "References",
    },
    "chemicals": {
        "Substances",
        "Families",
        "Functionals",
        "Reactions",
    },
    "omepedia": {
        "Elements",
        "Genes",
        "Plasmids",
        "Domains",
        "Proteins",
        "Complexes",
        "Pathways",
    },
    "benchbook": {
        "Devices",
        "Consumables",
        "Runbooks",
        "References",
    },
    "craft": {
        "Protocols",
        "Recipes",
        "Techniques",
        "References",
    },
    "diary": {
        "Diary",
    },
}


@pytest.mark.parametrize(
    ("bundle", "expected"),
    list(PRESET_BUNDLES.items()),
    ids=list(PRESET_BUNDLES),
)
def test_preset_bundle_is_valid_and_merges_cleanly(bundle: str, expected: set[str]) -> None:
    paths = sorted((PRESETS / bundle).glob("*.json"))
    assert {path.stem for path in paths} == expected
    docs = []
    for path in paths:
        spec = parsed(path)
        assert spec.schema == 2
        assert spec.source == "file"
        assert spec.path == path
        assert list(spec.collections) == [path.stem]
        assert spec.enabled(path.stem)
        docs.append(json.loads(path.read_text(encoding="utf-8")))
    assert all(doc["schema"] == 2 for doc in docs)
    assert all(doc["format"] == docs[0]["format"] for doc in docs)
    merged = {
        "schema": docs[0]["schema"],
        "format": docs[0]["format"],
        "collections": {name: col for doc in docs for name, col in doc["collections"].items()},
    }
    spec = parse_spec(json.dumps(merged), source="file")
    assert spec.schema == 2
    assert set(spec.collections) == expected


def test_diary_preset_multilevel_save_check_and_search(tmp_path: Path) -> None:
    from annex_library.index import Index
    from annex_library.refresh import IndexManager
    from annex_library.tools import annex_lib_search
    from annex_library.validation import check_catalog
    from annex_library.writes import save_record
    from tests.fixtures import _run, _write

    diary_preset = PRESETS / "diary" / "Diary.json"
    spec = parsed(diary_preset)
    col = spec.collection("Diary")
    assert col is not None
    assert col.bundle_depth == 4
    assert col.assets_dir == "assets"
    assert col.kind == "diary-entry"

    root = tmp_path / "DiaryRepo"
    root.mkdir()
    _run(root, "init", "-q", ".")
    _run(root, "annex", "init", "-q", "diary-test")
    _write(root, ".gitattributes", "*.png annex.largefiles=anything\n")
    (root / "config.json").write_text(diary_preset.read_text(encoding="utf-8"), encoding="utf-8")
    _run(root, "add", ".gitattributes", "config.json")
    _run(root, "commit", "-qm", "init diary config")

    photo = tmp_path / "sunset.png"
    photo.write_bytes(b"\x89PNG\r\n\x1a\nfake-image")

    manager = IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)
    try:
        res = save_record(
            manager,
            {
                "collection": "Diary",
                "year": "2026",
                "month": "12",
                "day": "24",
                "topic": "winter-walk",
                "date": "2026-12-24",
                "title": "Winter Walk by the Lake",
                "tags": ["life/daily", "mood/calm"],
                "body": "Cold evening air and an orange sunset over the lake.\n",
            },
            [str(photo)],
            "diary-save-1",
            local=True,
        )
        assert res["status"] == "committed"
        assert res["bundle"] == "Diary/2026/12/24/winter-walk"
        assert res["entry_id"] == "DIARY-2026-12-24_winter-walk"
        assert (root / "Diary/2026/12/24/winter-walk/summary.md").read_text(encoding="utf-8") == (
            "Cold evening air and an orange sunset over the lake.\n"
        )
        assert (root / "Diary/2026/12/24/winter-walk/assets/sunset.png").exists()

        # Also verify auto_id fallback for a non-ASCII title when topic is omitted.
        res_auto = save_record(
            manager,
            {
                "collection": "Diary",
                "year": "2026",
                "month": "12",
                "day": "24",
                "title": "冬至吃饺子",
                "tags": ["life/food"],
                "body": "晚上吃了韭菜鸡蛋饺子。\n",
            },
            None,
            "diary-save-2",
            local=True,
        )
        assert res_auto["status"] == "committed"
        assert res_auto["bundle"].startswith("Diary/2026/12/24/item-")

        _, problems = check_catalog(root)
        assert problems == []

        found = annex_lib_search(
            manager,
            text="orange sunset",
            fields={"year": "2026", "month": "12", "day": "24"},
        )
        assert len(found["works"]) == 1
        version = found["works"][0]["versions"][0]
        assert version["entry_id"] == "DIARY-2026-12-24_winter-walk"
        assert version["kind"] == "diary-entry"
        assert [att["name"] for att in version["attachments"]] == ["sunset.png"]
    finally:
        manager.stop()


def _biota_jpeg_with_exif(
    marker: str,
    *,
    date_time_original: str = "2018:03:14 09:30:00",
    gps: str = "N28.675619 E121.431817",
) -> bytes:
    """Minimal JPEG bytes carrying an EXIF APP1 segment (SOI..APP1..EOI)."""
    payload = (
        f"Exif\x00\x00MM\x00*\x00\x00\x00\x08"
        f"DateTimeOriginal={date_time_original};GPS={gps};marker={marker}"
    ).encode("ascii")
    app1 = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    return b"\xff\xd8" + app1 + b"\xff\xdb\x00\x04\x00\x00" + marker.encode("ascii") + b"\xff\xd9"


BIOTA_TAIZHOU = (28.675619, 121.431817)
BIOTA_HANGZHOU = (30.2741, 120.1551)
BIOTA_TAIZHOU_BBOX = {"lat_min": 28.0, "lat_max": 29.0, "lon_min": 121.0, "lon_max": 122.0}
BIOTA_HANGZHOU_BBOX = {"lat_min": 30.0, "lat_max": 31.0, "lon_min": 120.0, "lon_max": 121.0}


def _merged_biota_config() -> dict:
    """Merge ``Plants.json`` + ``Observations.json`` into one schema-2 config."""
    plants = json.loads((PRESETS / "biota" / "Plants.json").read_text(encoding="utf-8"))
    observations = json.loads(
        (PRESETS / "biota" / "Observations.json").read_text(encoding="utf-8")
    )
    return {
        "schema": plants["schema"],
        "format": plants["format"],
        "collections": {
            **plants["collections"],
            **observations["collections"],
        },
    }


@pytest.mark.skipif(
    shutil.which("git-annex") is None,
    reason="git-annex is required for annex staging tests",
)
def test_biota_observations_preset_save_search_and_reidentify(tmp_path: Path) -> None:
    from annex_library.index import Index
    from annex_library.refresh import IndexManager
    from annex_library.tools import (
        annex_lib_check,
        annex_lib_edit,
        annex_lib_save,
        annex_lib_search,
    )
    from tests.fixtures import _run, _write, _write_json

    observations_preset = json.loads(
        (PRESETS / "biota" / "Observations.json").read_text(encoding="utf-8")
    )
    merged = _merged_biota_config()
    # The two presets share one format object and expose the expected collections.
    assert merged["format"] == observations_preset["format"]
    assert "date" in merged["format"]
    config = parse_spec(json.dumps(merged), source="file")
    obs_col = config.collection("Observations")
    assert obs_col is not None
    assert obs_col.bundle_depth == 1
    assert obs_col.assets_dir == "assets"
    assert obs_col.kind == "observation"
    assert obs_col.auto_id is not None
    assert obs_col.auto_id.template == "{YYYY-MM-DD}-{seq:3}"
    assert obs_col.auto_id.field == "id"
    assert obs_col.auto_id.allow_explicit is True

    root = tmp_path / "Biota"
    root.mkdir()
    _run(root, "init", "-q", ".")
    _write(root, ".gitattributes", "* annex.largefiles=nothing\n*.jpeg annex.largefiles=anything\n")
    _write_json(root, "config.json", merged)
    _write(root, "README.md", "# Biota fixture\n")
    _run(root, "annex", "init", "-q")
    _run(root, "add", ".gitattributes", "config.json", "README.md")
    _run(root, "commit", "-qm", "init biota config")

    manager = IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)
    manager.start()
    try:
        # 1. A taxon card in Plants.
        species = annex_lib_save(
            manager,
            metadata={
                "collection": "Plants",
                "id": "camellia-japonica",
                "title": "Camellia japonica",
                "scientific_name": "Camellia japonica",
                "common_name": "Japanese camellia",
                "rank": "species",
                "captured": "2026-05-01",
                "stage": "library",
                "tags": ["Biota/Plants/Camellia"],
            },
            request_id="biota-species-save",
        )
        assert species["status"] == "committed"
        assert species["bundle"] == "Plants/camellia-japonica"
        assert species["entry_id"] == "PL-camellia-japonica"

        # 2. Two run-of-the-mill Observations with auto-allocated {YYYY-MM-DD}-{seq:3} IDs.
        img1 = tmp_path / "IMG_2018.jpeg"
        img1_bytes = _biota_jpeg_with_exif("IMG_2018")
        img1.write_bytes(img1_bytes)
        obs1 = annex_lib_save(
            manager,
            metadata={
                "collection": "Observations",
                "title": "Camellia japonica in Taizhou",
                "captured": "2026-05-01",
                "stage": "library",
                "tags": ["Biota/Observations", "Field/Taizhou"],
                "date": "2018-03-14",
                "lat": BIOTA_TAIZHOU[0],
                "lon": BIOTA_TAIZHOU[1],
                "alt_m": 12.5,
                "gps_raw": "28°40'32.23\"N 121°25'54.54\"E",
                "place": "Taizhou, Zhejiang, China",
                "source": "plantnet",
                "score": 0.3965,
                "taxon": "PL-camellia-japonica",
                "scientific_name": "Camellia japonica",
                "common_name": "Japanese camellia",
                "assets": ["assets/IMG_2018.jpeg"],
            },
            staged_files=[str(img1)],
            request_id="biota-obs-save-1",
        )
        assert obs1["status"] == "committed"
        first_id = obs1["bundle"].split("/", 1)[1]
        assert first_id.endswith("-001"), first_id
        assert obs1["entry_id"] == f"OBS-{first_id}"
        assert obs1["bundle"] == f"Observations/{first_id}"
        # The annexed image is byte-for-byte the staged EXIF JPEG.
        assert (root / "Observations" / first_id / "assets/IMG_2018.jpeg").read_bytes() == img1_bytes

        img2 = tmp_path / "IMG_2.jpeg"
        img2_bytes = _biota_jpeg_with_exif(
            "IMG_2", date_time_original="2018:04:05 10:00:00", gps="N30.274100 E120.155100"
        )
        img2.write_bytes(img2_bytes)
        obs2 = annex_lib_save(
            manager,
            metadata={
                "collection": "Observations",
                "title": "Camellia japonica in Hangzhou",
                "captured": "2026-05-01",
                "stage": "library",
                "tags": ["Biota/Observations", "Field/Hangzhou"],
                "date": "2018-04-05",
                "lat": BIOTA_HANGZHOU[0],
                "lon": BIOTA_HANGZHOU[1],
                "alt_m": 8.0,
                "place": "Hangzhou, Zhejiang, China",
                "source": "inaturalist",
                "score": 0.91,
                "taxon": "PL-camellia-japonica",
                "scientific_name": "Camellia japonica",
                "assets": ["assets/IMG_2.jpeg"],
            },
            staged_files=[str(img2)],
            request_id="biota-obs-save-2",
        )
        assert obs2["status"] == "committed"
        second_id = obs2["bundle"].split("/", 1)[1]
        assert second_id == first_id[:-3] + "002", second_id
        assert obs2["entry_id"] == f"OBS-{second_id}"
        assert (root / "Observations" / second_id / "assets/IMG_2.jpeg").read_bytes() == img2_bytes

        # 3. Search Observations by bbox and near+radius_km, combined with taxon/tags.
        by_bbox = annex_lib_search(manager, collection="Observations", bbox=BIOTA_TAIZHOU_BBOX)
        assert [w["versions"][0]["entry_id"] for w in by_bbox["works"]] == [obs1["entry_id"]]
        assert annex_lib_search(
            manager, collection="Observations", bbox=BIOTA_HANGZHOU_BBOX
        )["works"][0]["versions"][0]["entry_id"] == obs2["entry_id"]

        by_near = annex_lib_search(
            manager,
            collection="Observations",
            near=f"{BIOTA_TAIZHOU[0]},{BIOTA_TAIZHOU[1]}",
            radius_km=5.0,
        )
        assert [w["versions"][0]["entry_id"] for w in by_near["works"]] == [obs1["entry_id"]]

        by_taxon = annex_lib_search(
            manager,
            collection="Observations",
            bbox=BIOTA_TAIZHOU_BBOX,
            fields={"taxon": "PL-camellia-japonica"},
        )
        assert [w["versions"][0]["entry_id"] for w in by_taxon["works"]] == [obs1["entry_id"]]
        assert annex_lib_search(
            manager,
            collection="Observations",
            fields={"taxon": "PL-other-species"},
        )["total_works"] == 0

        by_tag = annex_lib_search(
            manager,
            collection="Observations",
            near=f"{BIOTA_HANGZHOU[0]},{BIOTA_HANGZHOU[1]}",
            radius_km=1.0,
            tags=["Field/Hangzhou"],
        )
        assert [w["versions"][0]["entry_id"] for w in by_tag["works"]] == [obs2["entry_id"]]
        assert annex_lib_search(
            manager, collection="Observations", tags=["Field/Hangzhou"], fields={"taxon": "PL-camellia-japonica"}
        )["total_works"] == 1

        # 4. An unidentified draft sighting is later identified without moving its image.
        img3 = tmp_path / "IMG_3.jpeg"
        img3_bytes = _biota_jpeg_with_exif("IMG_3", gps="N28.676000 E121.451000")
        img3.write_bytes(img3_bytes)
        draft = annex_lib_save(
            manager,
            metadata={
                "collection": "Observations",
                "title": "Unidentified roadside tree",
                "captured": "2026-05-01",
                "stage": "draft",
                "tags": ["Biota/Observations", "Field/Unknown"],
                "date": "2026-05-02",
                "lat": 28.676,
                "lon": 121.451,
                "place": "Taizhou, Zhejiang, China",
                "assets": ["assets/IMG_3.jpeg"],
                "notes": "needs id",
            },
            staged_files=[str(img3)],
            request_id="biota-obs-draft",
        )
        assert draft["status"] == "committed"
        draft_bundle = draft["bundle"]
        draft_asset = root / draft_bundle / "assets/IMG_3.jpeg"
        assert draft_asset.read_bytes() == img3_bytes
        # The unidentified draft is reachable by GPS, but not yet by taxon.
        near_draft = annex_lib_search(
            manager,
            collection="Observations",
            near=f"{28.676},{121.451}",
            radius_km=0.1,
        )
        assert [w["versions"][0]["entry_id"] for w in near_draft["works"]] == [draft["entry_id"]]
        assert annex_lib_search(
            manager, collection="Observations", fields={"taxon": "PL-camellia-japonica"}
        )["total_works"] == 2

        version = annex_lib_search(
            manager, collection="Observations", title="Unidentified roadside tree"
        )["works"][0]["versions"][0]
        revision = version["revision"]
        edited = annex_lib_edit(
            manager,
            path=draft_bundle,
            revision=revision,
            field_updates={
                "taxon": "PL-camellia-japonica",
                "scientific_name": "Camellia japonica",
                "common_name": "Japanese camellia",
                "stage": "library",
            },
            request_id="biota-obs-identify",
        )
        assert edited["status"] == "committed"
        assert (root / draft_bundle / "assets/IMG_3.jpeg").read_bytes() == img3_bytes
        # The identification is indexed and the photo stays put.
        identified = annex_lib_search(
            manager, collection="Observations", fields={"taxon": "PL-camellia-japonica"}
        )
        assert identified["total_works"] == 3
        assert any(
            w["versions"][0]["entry_id"] == draft["entry_id"] for w in identified["works"]
        )
        stored = json.loads(
            (root / draft_bundle / "metadata.json").read_text(encoding="utf-8")
        )
        assert stored["taxon"] == "PL-camellia-japonica"
        assert stored["scientific_name"] == "Camellia japonica"
        assert stored["stage"] == "library"
        assert stored["assets"] == ["assets/IMG_3.jpeg"]

        # 5. The whole checkout validates cleanly.
        checked = annex_lib_check(manager)
        assert checked["ok"] is True, checked["diagnostics"]
    finally:
        manager.stop()

