"""Presets stay valid, single-collection copies of config.example.json."""

import json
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
