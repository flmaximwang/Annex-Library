"""Presets stay valid, single-collection copies of config.example.json."""

import json
from pathlib import Path

import pytest

from annex_library.spec import parse_spec
from annex_library.validation import DEFAULT_SPEC

PRESETS = Path(__file__).resolve().parents[1] / "presets"
PRESET_PATHS = sorted(PRESETS.glob("*.json"))


def parsed(path: Path):
    return parse_spec(path.read_text(encoding="utf-8"), source="file", path=path)


def test_presets_cover_every_default_collection() -> None:
    assert {path.stem for path in PRESET_PATHS} == set(DEFAULT_SPEC.collections)


@pytest.mark.parametrize("path", PRESET_PATHS, ids=lambda path: path.stem)
def test_preset_is_a_valid_single_collection_config(path: Path) -> None:
    spec = parsed(path)
    assert spec.source == "file"
    assert spec.path == path
    assert spec.enabled(path.stem)
    assert [name for name in DEFAULT_SPEC.collections if spec.enabled(name)] == [path.stem]
    assert spec.describe()["format"] == DEFAULT_SPEC.describe()["format"]
    assert spec.describe()["collections"][path.stem] == DEFAULT_SPEC.describe()["collections"][path.stem]


def test_presets_merge_into_one_config() -> None:
    docs = [json.loads(path.read_text(encoding="utf-8")) for path in PRESET_PATHS]
    merged = {
        "schema": docs[0]["schema"],
        "format": docs[0]["format"],
        "collections": {name: col for doc in docs for name, col in doc["collections"].items()},
    }
    spec = parse_spec(json.dumps(merged), source="file")
    assert set(spec.collections) == set(DEFAULT_SPEC.collections)
    for name in DEFAULT_SPEC.collections:
        assert spec.describe()["collections"][name] == DEFAULT_SPEC.describe()["collections"][name]
