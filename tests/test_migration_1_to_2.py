"""Tests for schema 2 config, presets, and the schema 1 -> 2 migration tool."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = REPO_ROOT / "config.example.json"
PRESETS_DIR = REPO_ROOT / "presets"
SCRIPT_PATH = REPO_ROOT / "migration" / "config" / "1-to-2" / "migrate.py"
COLLECTIONS = ["DOI", "ISBN", "Misc", "SelfHosted", "Bilibili", "YouTube", "Vimeo"]


def _load_migrate_module():
    spec = importlib.util.spec_from_file_location("migrate_config_1_to_2", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


migrate = _load_migrate_module()

# The original schema-1 config.example.json: all seven collections with their
# customized templates, encode rules, required fields, and format overrides.
FULL_V1_CONFIG = r"""
{
  "schema": 1,
  "format": {
    "doi": "^10\\.\\d{4,}/[^\\s/]+(?:/[^\\s/]+)*$",
    "isbn": "^(?:97[89][- ]?)?(?:\\d[- ]?){9}[\\dXx]$",
    "video_id": "^[^/\\\\\\s]+$",
    "stage": "^library$",
    "published": "YYYY-MM-dd",
    "captured": "YYYY-MM-dd"
  },
  "collections": {
    "DOI": {
      "bundle": "DOI-{doi}",
      "entry_id": "DOI-{doi}",
      "encode": {
        "doi": [
          ["/", "_"],
          [":", "_"],
          ["<", "_"],
          [">", "_"]
        ]
      },
      "required": [
        "doi",
        "title",
        "source",
        "url",
        "published",
        "captured",
        "stage",
        "tags",
        "authors",
        "version_type"
      ],
      "format": {
        "published": [
          "YYYY-MM-dd",
          "^\\d{4}-(?:0[1-9]|1[0-2])$",
          "^\\d{4}$",
          "^unknown$"
        ]
      }
    },
    "ISBN": {
      "bundle": "ISBN-{isbn}",
      "entry_id": "ISBN-{isbn}",
      "required": [
        "isbn",
        "title",
        "source",
        "published",
        "captured",
        "stage",
        "tags",
        "authors"
      ],
      "format": {
        "published": [
          "YYYY-MM-dd",
          "^\\d{4}-(?:0[1-9]|1[0-2])$",
          "^\\d{4}$",
          "^unknown$"
        ]
      }
    },
    "Misc": {
      "bundle": "{id}",
      "entry_id": "{id}",
      "required": [
        "id",
        "title",
        "source",
        "url",
        "captured",
        "stage",
        "tags"
      ],
      "format": {
        "id": "^\\d{8}T\\d{6}\\.\\d{6}Z$",
        "published": [
          "YYYY-MM-dd",
          "^\\d{4}-(?:0[1-9]|1[0-2])(?:\\s*~\\s*\\d{4}-(?:0[1-9]|1[0-2]))?$",
          "^\\d{4}$",
          "^unknown$"
        ]
      }
    },
    "SelfHosted": {
      "bundle": "{id}",
      "entry_id": "{id}",
      "required": [
        "id",
        "title",
        "source",
        "url",
        "published",
        "captured",
        "stage",
        "tags"
      ],
      "format": {
        "id": "^[^/\\\\\\s]+$",
        "published": [
          "YYYY-MM-dd",
          "^\\d{4}-(?:0[1-9]|1[0-2])$",
          "^\\d{4}$",
          "^unknown$"
        ]
      }
    },
    "Bilibili": {
      "bundle": "{video_id}/{author}_{published}_*",
      "entry_id": "{video_id}",
      "required": [
        "video_id",
        "title",
        "source",
        "url",
        "published",
        "captured",
        "stage",
        "tags",
        "authors"
      ],
      "format": {
        "published": [
          "YYYY-MM-dd",
          "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}(?::\\d{2})?(?:Z|[+-]\\d{2}:\\d{2})$"
        ],
        "captured": [
          "YYYY-MM-dd",
          "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}(?::\\d{2})?(?:Z|[+-]\\d{2}:\\d{2})$"
        ]
      }
    },
    "YouTube": {
      "bundle": "{video_id}/{author}_{published}_*",
      "entry_id": "{video_id}",
      "required": [
        "video_id",
        "title",
        "source",
        "url",
        "published",
        "captured",
        "stage",
        "tags",
        "authors"
      ],
      "format": {
        "published": [
          "YYYY-MM-dd",
          "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}(?::\\d{2})?(?:Z|[+-]\\d{2}:\\d{2})$"
        ],
        "captured": [
          "YYYY-MM-dd",
          "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}(?::\\d{2})?(?:Z|[+-]\\d{2}:\\d{2})$"
        ]
      }
    },
    "Vimeo": {
      "bundle": "{video_id}/{author}_{published}_*",
      "entry_id": "{video_id}",
      "encode": {
        "published": [
          "unknown",
          "NA"
        ]
      },
      "required": [
        "video_id",
        "title",
        "source",
        "url",
        "published",
        "captured",
        "stage",
        "tags",
        "authors"
      ],
      "format": {
        "published": [
          "YYYY-MM-dd",
          "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}(?::\\d{2})?(?:Z|[+-]\\d{2}:\\d{2})$",
          "^unknown$"
        ]
      }
    }
  }
}
"""


def _example_config() -> dict:
    return json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))


def _v1_full_config() -> dict:
    return json.loads(FULL_V1_CONFIG)


def _write_config(path: Path, data: dict) -> str:
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text


# --------------------------------------------------------------------------- #
# Schema 2 example config and presets
# --------------------------------------------------------------------------- #


def test_example_config_has_expected_schema_2_collections() -> None:
    example = _example_config()
    assert example["schema"] == 2
    expected_keys = {
        "DOI": {
            "classification": "doi",
            "kind": "paper",
            "case_insensitive": True,
        },
        "ISBN": {
            "classification": "isbn",
            "kind": "book",
        },
        "Misc": {
            "auto_id": "utc_timestamp",
            "assets_dir": "assets",
            "kind": "misc-note",
        },
        "SelfHosted": {
            "auto_id": "utc_timestamp",
            "assets_dir": "assets",
            "kind": "document",
        },
        "Bilibili": {
            "assets_dir": "assets",
            "kind": "video-summary",
        },
        "YouTube": {
            "assets_dir": "assets",
            "kind": "video-summary",
        },
        "Vimeo": {
            "assets_dir": "assets",
            "kind": "video-summary",
        },
    }
    assert set(example["collections"]) == set(COLLECTIONS)
    for name, keys in expected_keys.items():
        collection = example["collections"][name]
        for key, value in keys.items():
            assert collection[key] == value, f"{name}.{key}"
        if name in {"DOI", "ISBN"}:
            assert "auto_id" not in collection
            assert "assets_dir" not in collection


def test_all_presets_match_example_config() -> None:
    example = _example_config()
    preset_paths = sorted(PRESETS_DIR.glob("*.json"))
    assert {path.stem for path in preset_paths} == set(COLLECTIONS)
    for path in preset_paths:
        preset = json.loads(path.read_text(encoding="utf-8"))
        assert preset["schema"] == 2, path.name
        assert preset["format"] == example["format"], path.name
        assert list(preset["collections"]) == [path.stem], path.name
        assert preset["collections"][path.stem] == example["collections"][path.stem], path.name


# --------------------------------------------------------------------------- #
# Dictionary migration
# --------------------------------------------------------------------------- #


def test_full_v1_config_migrates_to_exact_example_config() -> None:
    v1 = _v1_full_config()
    snapshot = copy.deepcopy(v1)
    migrated = migrate.migrate_config_dict(v1)
    assert migrated == _example_config()
    assert migrated["schema"] == 2
    assert v1 == snapshot, "migrate_config_dict must not mutate its input"


def test_partial_customized_v1_config_preserves_user_values() -> None:
    v1 = {
        "schema": 1,
        "format": {"stage": "^library$", "captured": "YYYY-MM-dd"},
        "collections": {
            "DOI": {
                "bundle": "Paper-{doi}",
                "entry_id": "P-{doi}",
                "encode": {"doi": [["/", "-"]]},
                "required": ["doi", "title", "custom_field"],
                "format": {"published": ["YYYY-MM-dd"]},
            },
            "Misc": {
                "bundle": "{id}",
                "entry_id": "{id}",
                "required": ["id", "title", "source", "url", "captured", "stage", "tags", "extra"],
                "format": {"id": "^custom$"},
            },
            "Ops": {
                "bundle": "{id}",
                "entry_id": "{id}",
                "auto_id": "slug",
                "kind": "ops-note",
            },
        },
        "top_level_extra": {"kept": True},
    }
    snapshot = copy.deepcopy(v1)
    migrated = migrate.migrate_config_dict(v1)

    assert v1 == snapshot
    assert migrated["schema"] == 2
    assert migrated["format"] == v1["format"]
    assert migrated["top_level_extra"] == {"kept": True}

    doi = migrated["collections"]["DOI"]
    assert doi["bundle"] == "Paper-{doi}"
    assert doi["entry_id"] == "P-{doi}"
    assert doi["encode"] == {"doi": [["/", "-"]]}
    assert doi["required"] == ["doi", "title", "custom_field"]
    assert doi["format"] == {"published": ["YYYY-MM-dd"]}
    assert doi["classification"] == "doi"
    assert doi["kind"] == "paper"
    assert doi["case_insensitive"] is True
    assert "auto_id" not in doi
    assert "assets_dir" not in doi

    assert migrated["collections"]["Misc"]["required"] == [
        "id",
        "title",
        "source",
        "url",
        "captured",
        "stage",
        "tags",
        "extra",
    ]
    assert migrated["collections"]["Misc"]["format"] == {"id": "^custom$"}
    assert migrated["collections"]["Misc"]["auto_id"] == "utc_timestamp"
    assert migrated["collections"]["Misc"]["assets_dir"] == "assets"
    assert migrated["collections"]["Misc"]["kind"] == "misc-note"

    assert migrated["collections"]["Ops"] == v1["collections"]["Ops"]
    assert "ISBN" not in migrated["collections"]


def test_v1_without_collections_is_bumped() -> None:
    assert migrate.migrate_config_dict({"schema": 1}) == {"schema": 2}


def test_preexisting_schema_2_keys_are_not_overwritten() -> None:
    v1 = {
        "schema": 1,
        "collections": {
            "DOI": {
                "bundle": "b",
                "entry_id": "e",
                "classification": "custom-doi",
                "kind": "custom-paper",
                "case_insensitive": False,
            },
            "ISBN": {
                "bundle": "b",
                "entry_id": "e",
                "classification": "isbn-13",
                "kind": "manual",
            },
            "Misc": {
                "bundle": "b",
                "entry_id": "e",
                "auto_id": "slug",
                "assets_dir": "media",
                "kind": "note",
            },
            "SelfHosted": {
                "bundle": "b",
                "entry_id": "e",
                "auto_id": "hash",
                "assets_dir": "files",
                "kind": "doc",
            },
            "Bilibili": {
                "bundle": "b",
                "entry_id": "e",
                "assets_dir": "media",
                "kind": "video",
            },
            "YouTube": {
                "bundle": "b",
                "entry_id": "e",
                "assets_dir": "media",
                "kind": "video",
            },
            "Vimeo": {
                "bundle": "b",
                "entry_id": "e",
                "assets_dir": "media",
                "kind": "video",
            },
        },
    }
    snapshot = copy.deepcopy(v1)
    migrated = migrate.migrate_config_dict(v1)
    assert migrated["schema"] == 2
    for name in COLLECTIONS:
        assert migrated["collections"][name] == v1["collections"][name]
    assert v1 == snapshot


def test_already_v2_config_raises() -> None:
    with pytest.raises(ValueError, match="config is already schema 2"):
        migrate.migrate_config_dict({"schema": 2})


@pytest.mark.parametrize(
    "data",
    [
        {"schema": 3},
        {"schema": True},
        {"schema": False},
        {"schema": "1"},
        {"schema": 1.0},
        {},
    ],
)
def test_unsupported_schema_raises(data: dict) -> None:
    with pytest.raises(ValueError, match=r"unsupported schema .*; expected 1"):
        migrate.migrate_config_dict(data)


@pytest.mark.parametrize("data", [None, [], "config", 1, True])
def test_non_dict_config_raises(data: object) -> None:
    with pytest.raises(ValueError, match="JSON object"):
        migrate.migrate_config_dict(data)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"schema": 1, "collections": []}, "collections must be an object"),
        ({"schema": 1, "collections": "DOI"}, "collections must be an object"),
        ({"schema": 1, "collections": None}, "collections must be an object"),
        ({"schema": 1, "collections": {"DOI": "not-an-object"}}, "collections.DOI must be an object"),
    ],
)
def test_invalid_collections_raise_cleanly(data: dict, message: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        migrate.migrate_config_dict(data)
    assert message in str(excinfo.value)


# --------------------------------------------------------------------------- #
# CLI behavior
# --------------------------------------------------------------------------- #


def test_cli_rejects_already_v2_config(tmp_path: Path, capsys) -> None:
    config_path = tmp_path / "config.json"
    before = _write_config(config_path, {"schema": 2})
    code = migrate.main([str(config_path)])
    captured = capsys.readouterr()
    assert code != 0
    assert "already schema 2" in captured.err
    assert config_path.read_text(encoding="utf-8") == before


def test_cli_rejects_unsupported_schema(tmp_path: Path, capsys) -> None:
    config_path = tmp_path / "config.json"
    before = _write_config(config_path, {"schema": 3})
    code = migrate.main([str(config_path)])
    captured = capsys.readouterr()
    assert code != 0
    assert "unsupported schema 3; expected 1" in captured.err
    assert config_path.read_text(encoding="utf-8") == before


def test_cli_rejects_invalid_json(tmp_path: Path, capsys) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text('{\n  "schema": 1,\n  bad json\n}\n', encoding="utf-8")
    before = config_path.read_text(encoding="utf-8")
    code = migrate.main([str(config_path)])
    captured = capsys.readouterr()
    assert code != 0
    assert "invalid JSON" in captured.err
    assert config_path.read_text(encoding="utf-8") == before


def test_cli_rejects_missing_file_and_missing_config(tmp_path: Path, capsys) -> None:
    missing = tmp_path / "missing.json"
    code = migrate.main([str(missing)])
    captured = capsys.readouterr()
    assert code != 0
    assert "not found" in captured.err

    empty_dir = tmp_path / "Library"
    empty_dir.mkdir()
    code = migrate.main([str(empty_dir)])
    captured = capsys.readouterr()
    assert code != 0
    assert "not found" in captured.err
    assert not (empty_dir / "config.json").exists()


def test_cli_dry_run_prints_diff_and_leaves_file_untouched(tmp_path: Path, capsys) -> None:
    config_path = tmp_path / "config.json"
    original = _write_config(config_path, _v1_full_config())
    code = migrate.main(["--dry-run", str(config_path)])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.startswith("--- ")
    assert "\n+++ " in captured.out
    assert "\n@@ " in captured.out
    assert '+  "schema": 2,' in captured.out
    assert "+      \"classification\": \"doi\"," in captured.out
    assert config_path.read_text(encoding="utf-8") == original


def test_cli_dry_run_accepts_directory_target(tmp_path: Path, capsys) -> None:
    library = tmp_path / "Library"
    config_path = library / "config.json"
    original = _write_config(config_path, {"schema": 1, "collections": {"DOI": {"bundle": "b", "entry_id": "e"}}})
    code = migrate.main(["--dry-run", str(library)])
    captured = capsys.readouterr()
    assert code == 0
    assert "config.json" in captured.out
    assert '+  "schema": 2,' in captured.out
    assert config_path.read_text(encoding="utf-8") == original


def test_cli_output_writes_new_file_and_leaves_source_untouched(tmp_path: Path, capsys) -> None:
    source = tmp_path / "source.json"
    v1 = {
        "schema": 1,
        "collections": {"Misc": {"bundle": "{id}", "entry_id": "{id}"}},
    }
    original = _write_config(source, v1)
    output = tmp_path / "migrated.json"
    code = migrate.main(["--output", str(output), str(source)])
    assert code == 0
    assert capsys.readouterr().err == ""
    assert source.read_text(encoding="utf-8") == original

    expected = migrate.migrate_config_dict(v1)
    text = output.read_text(encoding="utf-8")
    assert json.loads(text) == expected
    assert text == json.dumps(expected, indent=2, ensure_ascii=False) + "\n"
    assert text.endswith("\n")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["migrated.json", "source.json"]


@pytest.mark.parametrize("target_kind", ["directory", "file"])
def test_cli_in_place_accepts_directory_and_file_paths(tmp_path: Path, target_kind: str) -> None:
    library = tmp_path / "Library"
    config_path = library / "config.json"
    v1 = {
        "schema": 1,
        "collections": {
            "DOI": {"bundle": "DOI-{doi}", "entry_id": "DOI-{doi}"},
            "Ops": {"bundle": "{id}", "entry_id": "{id}", "note": "运维手册"},
        },
    }
    _write_config(config_path, v1)
    target = library if target_kind == "directory" else config_path

    code = migrate.main([str(target)])
    assert code == 0

    expected = migrate.migrate_config_dict(v1)
    text = config_path.read_text(encoding="utf-8")
    assert json.loads(text) == expected
    assert text == json.dumps(expected, indent=2, ensure_ascii=False) + "\n"
    assert "运维手册" in text
    assert "\\u8fd0" not in text
    assert sorted(path.name for path in library.iterdir()) == ["config.json"]


def test_script_is_executable_and_cli_works_as_subprocess(tmp_path: Path) -> None:
    assert os.access(SCRIPT_PATH, os.X_OK)
    config_path = tmp_path / "config.json"
    _write_config(config_path, {"schema": 1, "collections": {"ISBN": {"bundle": "b", "entry_id": "e"}}})

    completed = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), str(config_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    migrated = json.loads(config_path.read_text(encoding="utf-8"))
    assert migrated["schema"] == 2
    assert migrated["collections"]["ISBN"]["classification"] == "isbn"
    assert migrated["collections"]["ISBN"]["kind"] == "book"

    completed = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), str(config_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode != 0
    assert "already schema 2" in completed.stderr
