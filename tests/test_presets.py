"""Presets stay valid, single-collection copies of the example config."""

from pathlib import Path

import pytest

from annex_library.spec import parse_spec
from annex_library.validation import DEFAULT_SPEC

PRESETS = Path(__file__).resolve().parents[1] / "presets"
PRESET_PATHS = sorted(PRESETS.glob("*.toml"))


def parsed(path: Path):
    return parse_spec(path.read_text(), source="file", path=path)


def test_presets_cover_every_default_collection():
    assert {path.stem for path in PRESET_PATHS} == set(DEFAULT_SPEC.collections)


@pytest.mark.parametrize("path", PRESET_PATHS, ids=lambda path: path.stem)
def test_preset_is_a_valid_single_collection_config(path):
    spec = parsed(path)
    assert spec.source == "file"
    assert spec.path == path
    assert spec.enabled(path.stem)
    assert [name for name in DEFAULT_SPEC.collections if spec.enabled(name)] == [path.stem]
    assert spec.describe()["collections"][path.stem] == DEFAULT_SPEC.describe()["collections"][path.stem]


def test_presets_merge_into_one_config():
    body = [
        line
        for path in PRESET_PATHS
        for line in path.read_text().splitlines()
        if line.strip() != "schema = 1"
    ]
    spec = parse_spec("schema = 1\n" + "\n".join(body), source="file")
    assert set(spec.collections) == set(DEFAULT_SPEC.collections)
    for name in DEFAULT_SPEC.collections:
        assert spec.describe()["collections"][name] == DEFAULT_SPEC.describe()["collections"][name]
