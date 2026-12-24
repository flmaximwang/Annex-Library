"""Tests for hierarchical tag normalisation, validation, search and listing."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from annex_library import cli
from annex_library.index import SCHEMA_VERSION, Index, list_tags
from annex_library.normalize import (
    clean_tag,
    clean_tags,
    normalize_tag,
    validate_tag_syntax,
)
from annex_library.refresh import IndexManager
from annex_library.spec import parse_spec
from annex_library.tools import (
    ToolError,
    annex_lib_check,
    annex_lib_edit,
    annex_lib_save,
    annex_lib_search,
    annex_lib_tags,
)
from annex_library.validation import validate_metadata
from tests.fixtures import _run, _write, _write_json, clone_fixture

_CONFIG_EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.json"
_SCHEMA2_SPEC = parse_spec(
    _CONFIG_EXAMPLE.read_text(encoding="utf-8"),
    source="file",
    path=_CONFIG_EXAMPLE,
)


# --------------------------------------------------------------------------- #
# Tag syntax, cleaning and normalisation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "tag",
    [
        "Projects/4N课题",
        "  Projects / 4N课题  ",
        "a",
        "A/B/C",
        "Topics/Bio/Protein",
    ],
)
def test_validate_tag_syntax_accepts_valid_tags(tag: str) -> None:
    assert validate_tag_syntax(tag) is None


@pytest.mark.parametrize(
    "tag",
    [
        None,
        123,
        "",
        "   ",
        "a\\b",
        "a\x00b",
        "a\x7fb",
        "/a",
        "a/",
        "a//b",
        "a/ /b",
        " /a",
        "a/ ",
    ],
)
def test_validate_tag_syntax_rejects_invalid_tags(tag: object) -> None:
    reason = validate_tag_syntax(tag)
    assert isinstance(reason, str) and reason


def test_clean_tag_preserves_display_casing_and_collapses_whitespace() -> None:
    assert clean_tag("  Projects / 4N课题  ") == "Projects/4N课题"
    assert clean_tag("Topics /  Bio  /Protein") == "Topics/Bio/Protein"
    with pytest.raises(ValueError):
        clean_tag("a//b")
    with pytest.raises(ValueError):
        clean_tag("  ")


def test_normalize_tag_is_hierarchical_and_case_insensitive() -> None:
    assert normalize_tag(None) == ""
    assert normalize_tag("Projects / 4N课题") == "projects/4n课题"
    assert normalize_tag("  Topics /  Bio  /PROTEIN ") == "topics/bio/protein"
    assert normalize_tag("ＡＢＣ/Ｄ") == "abc/d"


def test_clean_tags_deduplicates_by_normalized_form_keeping_first_seen_casing() -> None:
    assert clean_tags(
        [
            "Projects/A",
            "projects / a",
            "Projects/B",
            "  Projects / A ",
            "项目 / 子项",
            "项目/子项",
        ]
    ) == ["Projects/A", "Projects/B", "项目/子项"]
    with pytest.raises(ValueError):
        clean_tags(["Projects/A", "a//b"])


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def _misc_fields(tags: object) -> dict:
    return {
        "id": "20261201T000000.000001Z",
        "title": "Validation note",
        "source": "test",
        "url": "https://example.test/validation",
        "captured": "2026-12-01",
        "stage": "library",
        "tags": tags,
    }


def _diagnostics(tags: object) -> list[dict]:
    return validate_metadata(
        "Misc/20261201T000000.000001Z",
        "Misc",
        _misc_fields(tags),
        spec=_SCHEMA2_SPEC,
        metadata_path="Misc/20261201T000000.000001Z/metadata.json",
    )


@pytest.mark.parametrize(
    "tags",
    [
        ["a//b"],
        ["/a"],
        ["a/"],
        ["a\\b"],
        ["a\x00b"],
        ["a/ /b"],
    ],
)
def test_validate_metadata_reports_invalid_tag_syntax_as_error(tags: list[str]) -> None:
    diagnostics = _diagnostics(tags)
    hits = [d for d in diagnostics if d["rule"] == "metadata.tags.invalid"]
    assert len(hits) == 1
    assert hits[0]["severity"] == "error"
    assert not [d for d in diagnostics if d["rule"] == "metadata.type.tags"]


@pytest.mark.parametrize("tags", [[""], ["   "], [123], "not-a-list"])
def test_validate_metadata_keeps_metadata_type_tags_for_blank_or_nonstring(tags: object) -> None:
    diagnostics = _diagnostics(tags)
    type_hits = [d for d in diagnostics if d["rule"] == "metadata.type.tags"]
    assert len(type_hits) == 1
    assert type_hits[0]["severity"] == "error"
    assert not [d for d in diagnostics if d["rule"] == "metadata.tags.invalid"]


def test_validate_metadata_reports_noncanonical_and_duplicate_tags_as_warnings() -> None:
    noncanonical = _diagnostics(["Projects / A"])
    assert {d["rule"]: d["severity"] for d in noncanonical} == {
        "metadata.tags.noncanonical": "warning"
    }

    duplicate = _diagnostics(["Projects/A", "projects / a"])
    rules = {d["rule"]: d["severity"] for d in duplicate}
    assert rules == {
        "metadata.tags.noncanonical": "warning",
        "metadata.tags.duplicate": "warning",
    }

    duplicate_canonical = _diagnostics(["Projects/A", "PROJECTS/a"])
    assert {d["rule"]: d["severity"] for d in duplicate_canonical} == {
        "metadata.tags.duplicate": "warning"
    }


def test_annex_lib_check_ok_reflects_tag_error_and_warning_severity(
    fixture_library: Path, tmp_path: Path
) -> None:
    root = clone_fixture(fixture_library, tmp_path / "Library")
    warning_id = "20261201T000000.000001Z"
    error_id = "20261201T000000.000002Z"
    _add_misc(root, warning_id, "Warnings only", ["Projects / A", "projects/a"])
    _add_misc(root, error_id, "Invalid tag", ["a//b"])
    manager = IndexManager(Index(tmp_path / "check.sqlite3", root), watch=False)
    try:
        warning = annex_lib_check(manager, path=f"Misc/{warning_id}")
        assert warning["ok"] is True
        assert {d["severity"] for d in warning["diagnostics"]} == {"warning"}
        assert {d["rule"] for d in warning["diagnostics"]} == {
            "metadata.tags.noncanonical",
            "metadata.tags.duplicate",
        }

        error = annex_lib_check(manager, path=f"Misc/{error_id}")
        assert error["ok"] is False
        assert {
            d["rule"] for d in error["diagnostics"] if d["severity"] == "error"
        } == {"metadata.tags.invalid"}
    finally:
        manager.stop()


# --------------------------------------------------------------------------- #
# Write-time cleaning and severity filtering
# --------------------------------------------------------------------------- #


def _misc_metadata(tags: object, title: str = "Tag write note") -> dict:
    return {
        "collection": "Misc",
        "title": title,
        "source": "test",
        "url": "https://example.test/tag-write",
        "captured": "2026-12-01",
        "tags": tags,
        "body": "# Tag write note\n",
    }


@pytest.fixture()
def writer(fixture_library: Path, tmp_path: Path):
    root = clone_fixture(fixture_library, tmp_path / "WriterLibrary")
    manager = IndexManager(Index(tmp_path / "writer.sqlite3", root), watch=False)
    manager.start()
    yield manager
    manager.stop()


def test_save_record_cleans_and_deduplicates_tags_before_storing(writer) -> None:
    saved = annex_lib_save(
        writer,
        metadata=_misc_metadata([" Projects / A ", "projects/a", "项目 / 子项"]),
        request_id="tag-save-clean",
    )
    assert saved["status"] == "committed"
    stored = json.loads(
        (writer.index.library_root / saved["metadata_path"]).read_text(encoding="utf-8")
    )
    assert stored["tags"] == ["Projects/A", "项目/子项"]


@pytest.mark.parametrize("tags", [["a//b"], ["/leading"], ["trailing/"], ["a\\b"], ["a\x00b"]])
def test_save_record_rejects_invalid_tags_with_validation_failed(writer, tags: list[str]) -> None:
    with pytest.raises(ToolError) as failure:
        annex_lib_save(
            writer,
            metadata=_misc_metadata(tags),
            request_id=f"tag-save-invalid-{tags[0]}",
        )
    assert failure.value.code == "validation_failed"
    diagnostics = failure.value.detail["diagnostics"]
    assert any(
        d["rule"] == "metadata.tags.invalid" and d["severity"] == "error"
        for d in diagnostics
    )


def test_edit_record_cleans_deduplicates_and_rejects_invalid_tags(writer) -> None:
    saved = annex_lib_save(
        writer,
        metadata=_misc_metadata(["initial"]),
        request_id="tag-edit-seed",
    )
    found = annex_lib_search(writer, text="Tag write note")
    version = found["works"][0]["versions"][0]
    revision = version["revision"]

    edited = annex_lib_edit(
        writer,
        path=version["entry_id"],
        revision=revision,
        field_updates={"tags": [" Projects / A ", "projects/a", " 项目 / 子项 "]},
        request_id="tag-edit-clean",
    )
    assert edited["status"] == "committed"
    stored = json.loads(
        (writer.index.library_root / saved["metadata_path"]).read_text(encoding="utf-8")
    )
    assert stored["tags"] == ["Projects/A", "项目/子项"]

    found = annex_lib_search(writer, text="Tag write note")
    version = found["works"][0]["versions"][0]
    with pytest.raises(ToolError) as failure:
        annex_lib_edit(
            writer,
            path=version["entry_id"],
            revision=version["revision"],
            field_updates={"tags": ["a//b"]},
            request_id="tag-edit-invalid",
        )
    assert failure.value.code == "validation_failed"
    assert any(
        d["rule"] == "metadata.tags.invalid" for d in failure.value.detail["diagnostics"]
    )


def test_edit_record_succeeds_with_pre_existing_tag_warnings(writer) -> None:
    root = writer.index.library_root
    entry_id = "20261201T000000.000003Z"
    _add_misc(root, entry_id, "Pre-existing warnings", ["Projects / A", "projects/a"])
    writer.refresh_now()
    found = annex_lib_search(writer, text="Pre-existing warnings")
    version = found["works"][0]["versions"][0]
    edited = annex_lib_edit(
        writer,
        path=version["entry_id"],
        revision=version["revision"],
        field_updates={"title": "Updated with warnings present"},
        request_id="tag-edit-warning-present",
    )
    assert edited["status"] == "committed"
    stored = json.loads(
        (root / f"Misc/{entry_id}/metadata.json").read_text(encoding="utf-8")
    )
    assert stored["title"] == "Updated with warnings present"
    assert stored["tags"] == ["Projects / A", "projects/a"]


# --------------------------------------------------------------------------- #
# Hierarchical search
# --------------------------------------------------------------------------- #


def _add_misc(root: Path, entry_id: str, title: str, tags: list[str]) -> str:
    bundle = f"Misc/{entry_id}"
    _write_json(
        root,
        f"{bundle}/metadata.json",
        {
            "id": entry_id,
            "title": title,
            "source": "test",
            "url": f"https://example.test/{entry_id}",
            "captured": "2026-12-01",
            "stage": "library",
            "tags": tags,
        },
    )
    _write(root, f"{bundle}/summary.md", f"# {title}\n")
    _run(root, "add", f"{bundle}/metadata.json", f"{bundle}/summary.md")
    _run(root, "commit", "-qm", f"test: add {entry_id}")
    return bundle


TAG_ENTRIES = {
    "20261201T000000.000001Z": ["Projects", "Topics/Bio"],
    "20261201T000000.000002Z": ["Projects/4N课题", "Projects/A", "Topics/Bio/Protein"],
    "20261201T000000.000003Z": ["Projects/4N课题", "Projects/A"],
    "20261201T000000.000004Z": ["Projects/4N课题/Sub", "Projects/B/Deep"],
}


@pytest.fixture()
def tag_library(tmp_path: Path) -> Path:
    root = tmp_path / "TagLibrary"
    root.mkdir(parents=True, exist_ok=True)
    _run(root, "init", "-q", ".")
    _write(root, "config.json", _CONFIG_EXAMPLE.read_text(encoding="utf-8"))
    _run(root, "add", "config.json")
    _run(root, "commit", "-qm", "fixture: schema 2 config.json")
    for entry_id, tags in TAG_ENTRIES.items():
        _add_misc(root, entry_id, f"Tagged entry {entry_id[-2:]}", tags)
    return root


@pytest.fixture()
def tag_manager(tag_library: Path, tmp_path: Path):
    manager = IndexManager(Index(tmp_path / "tags.sqlite3", tag_library), watch=False)
    manager.start()
    yield manager
    manager.stop()


def _matched_ids(payload: dict) -> set[str]:
    return {
        version["entry_id"]
        for work in payload["works"]
        for version in work["versions"]
    }


def test_search_matches_tag_subtrees_by_default_and_exact_when_requested(tag_manager) -> None:
    subtree = annex_lib_search(tag_manager, tags=["Projects"])
    assert subtree["query"]["exact_tags"] is False
    assert _matched_ids(subtree) == set(TAG_ENTRIES)

    exact = annex_lib_search(tag_manager, tags=["Projects"], exact_tags=True)
    assert exact["query"]["exact_tags"] is True
    assert _matched_ids(exact) == {"20261201T000000.000001Z"}

    deeper_subtree = annex_lib_search(tag_manager, tags=["Projects/4N课题"])
    assert _matched_ids(deeper_subtree) == {
        "20261201T000000.000002Z",
        "20261201T000000.000003Z",
        "20261201T000000.000004Z",
    }
    deeper_exact = annex_lib_search(
        tag_manager, tags=["Projects/4N课题"], exact_tags=True
    )
    assert _matched_ids(deeper_exact) == {
        "20261201T000000.000002Z",
        "20261201T000000.000003Z",
    }

    c_subtree = annex_lib_search(tag_manager, tags=["Projects/B"])
    assert _matched_ids(c_subtree) == {"20261201T000000.000004Z"}
    c_exact = annex_lib_search(tag_manager, tags=["Projects/B"], exact_tags=True)
    assert c_exact["total_works"] == 0


def test_search_subtree_does_not_match_prefix_collisions(tag_manager) -> None:
    for tag in ("Pro", "Projects/4", "Projects/4N"):
        assert annex_lib_search(tag_manager, tags=[tag])["total_works"] == 0
        assert annex_lib_search(tag_manager, tags=[tag], exact_tags=True)["total_works"] == 0


def test_search_multiple_tags_are_anded_with_subtree_matching(tag_manager) -> None:
    both = annex_lib_search(tag_manager, tags=["Projects", "Topics/Bio"])
    assert _matched_ids(both) == {
        "20261201T000000.000001Z",
        "20261201T000000.000002Z",
    }
    both_exact = annex_lib_search(
        tag_manager, tags=["Projects", "Topics/Bio"], exact_tags=True
    )
    assert _matched_ids(both_exact) == {"20261201T000000.000001Z"}

    impossible = annex_lib_search(tag_manager, tags=["Projects", "pricing"])
    assert impossible["total_works"] == 0


@pytest.mark.parametrize(
    "tag",
    ["", "   ", "/leading", "trailing/", "a//b", "a/ /b", "a\\b", "a\x00b", "a\x7fb"],
)
def test_search_rejects_invalid_query_tags(tag_manager, tag: str) -> None:
    with pytest.raises(ToolError) as failure:
        annex_lib_search(tag_manager, tags=[tag])
    assert failure.value.code == "invalid_argument"
    assert "invalid tag" in str(failure.value)


def test_schema_version_is_3_and_v2_cache_is_rebuilt(tag_library: Path, tmp_path: Path) -> None:
    assert SCHEMA_VERSION == 6
    index_path = tmp_path / "v2.sqlite3"
    index = Index(index_path, tag_library)
    index.build()
    assert index.meta("schema_version") == "6"
    index.close()

    with sqlite3.connect(index_path) as conn:
        conn.execute("UPDATE meta SET value = '5' WHERE key = 'schema_version'")
        conn.commit()

    manager = IndexManager(Index(index_path, tag_library), watch=False)
    manager.start()
    try:
        assert manager.index.meta("schema_version") == "6"
        payload = annex_lib_search(manager, tags=["Projects/4N课题"])
        assert payload["total_works"] == 3
    finally:
        manager.stop()


# --------------------------------------------------------------------------- #
# list_tags / annex-lib-tags
# --------------------------------------------------------------------------- #


def test_list_tags_builds_tree_with_direct_and_subtree_counts(tag_manager) -> None:
    with tag_manager.index.reading():
        payload = list_tags(tag_manager.index)

    assert payload["prefix"] is None
    assert payload["collection"] is None
    assert payload["total_unique_tags"] == 9
    assert payload["total_tagged_entries"] == 4

    roots = {node["name"]: node for node in payload["tree"]}
    assert [node["name"] for node in payload["tree"]] == ["Projects", "Topics"]

    projects = roots["Projects"]
    assert projects["path"] == "Projects"
    assert projects["direct_count"] == 1
    assert projects["total_count"] == 4
    assert [child["name"] for child in projects["children"]] == ["4N课题", "A", "B"]

    n4n = projects["children"][0]
    assert n4n["path"] == "Projects/4N课题"
    assert n4n["direct_count"] == 2
    assert n4n["total_count"] == 3
    assert n4n["children"][0]["name"] == "Sub"
    assert n4n["children"][0]["path"] == "Projects/4N课题/Sub"

    child_a = projects["children"][1]
    assert child_a["direct_count"] == 2
    assert child_a["total_count"] == 2

    child_b = projects["children"][2]
    assert child_b["direct_count"] == 0
    assert child_b["total_count"] == 1
    assert child_b["children"][0]["name"] == "Deep"

    topics = roots["Topics"]
    assert topics["direct_count"] == 0
    assert topics["total_count"] == 2
    bio = topics["children"][0]
    assert bio["direct_count"] == 1
    assert bio["total_count"] == 2
    assert bio["children"][0]["name"] == "Protein"
    assert bio["children"][0]["total_count"] == 1

    flat = payload["tags"]
    assert [item["tag"] for item in flat] == sorted(
        [item["tag"] for item in flat], key=str.casefold
    )
    by_tag = {item["tag"]: item for item in flat}
    assert by_tag["Projects"] == {
        "tag": "Projects",
        "direct_count": 1,
        "total_count": 4,
        "depth": 1,
    }
    assert by_tag["Projects/4N课题/Sub"] == {
        "tag": "Projects/4N课题/Sub",
        "direct_count": 1,
        "total_count": 1,
        "depth": 3,
    }
    assert by_tag["Projects/B"]["direct_count"] == 0
    assert by_tag["Projects/B"]["total_count"] == 1


def test_list_tags_prefix_filters_to_subtree_and_handles_missing_prefix(tag_manager) -> None:
    with tag_manager.index.reading():
        subtree = list_tags(tag_manager.index, prefix="projects / 4n课题")
        missing = list_tags(tag_manager.index, prefix="No/Such/Tag")

    assert subtree["prefix"] == "projects/4n课题"
    assert subtree["total_unique_tags"] == 2
    assert subtree["total_tagged_entries"] == 3
    assert [node["path"] for node in subtree["tree"]] == ["Projects/4N课题"]
    assert subtree["tree"][0]["name"] == "4N课题"
    assert {item["tag"] for item in subtree["tags"]} == {
        "Projects/4N课题",
        "Projects/4N课题/Sub",
    }

    assert missing["prefix"] == "No/Such/Tag"
    assert missing["tree"] == []
    assert missing["tags"] == []
    assert missing["total_unique_tags"] == 0
    assert missing["total_tagged_entries"] == 0


def test_list_tags_collection_filter(manager) -> None:
    with manager.index.reading():
        misc = list_tags(manager.index, collection="Misc")
        doi = list_tags(manager.index, collection="DOI")
        both = list_tags(manager.index, collection="DOI,ISBN")
        absent = list_tags(manager.index, prefix="Projects", collection="DOI")

    assert misc["collection"] == "Misc"
    assert "proximity-labeling" in {item["tag"] for item in misc["tags"]}
    assert "gamma-prefoldin" not in {item["tag"] for item in misc["tags"]}

    assert doi["collection"] == "DOI"
    doi_tags = {item["tag"] for item in doi["tags"]}
    assert "gamma-prefoldin" in doi_tags
    assert "proximity-labeling" not in doi_tags

    both_tags = {item["tag"] for item in both["tags"]}
    assert {"gamma-prefoldin", "chemistry"} <= both_tags

    assert absent["tree"] == []
    assert absent["tags"] == []
    assert absent["total_unique_tags"] == 0
    assert absent["total_tagged_entries"] == 0


def test_annex_lib_tags_returns_payload_and_rejects_invalid_prefix(tag_manager) -> None:
    payload = annex_lib_tags(tag_manager)
    assert payload["prefix"] is None
    assert payload["total_unique_tags"] == 9
    assert payload["total_tagged_entries"] == 4
    assert set(payload["index"]) == {"generation", "library_revision", "built_at"}
    assert isinstance(payload["took_ms"], (int, float))

    filtered = annex_lib_tags(tag_manager, prefix="  Projects / 4N课题  ")
    assert filtered["prefix"] == "Projects/4N课题"
    assert filtered["total_unique_tags"] == 2
    assert filtered["total_tagged_entries"] == 3

    collection = annex_lib_tags(tag_manager, collection="DOI")
    assert collection["collection"] == "DOI"
    assert "Projects" not in {item["tag"] for item in collection["tags"]}

    for bad in (
        "",
        "   ",
        "/",
        "/leading",
        "trailing//",
        "a//b",
        "a/ /b",
        "a\\b",
        "a\x00b",
    ):
        with pytest.raises(ToolError) as failure:
            annex_lib_tags(tag_manager, prefix=bad)
        assert failure.value.code == "invalid_argument"


def test_annex_lib_tags_accepts_single_trailing_slash_prefix(tag_manager) -> None:
    plain = annex_lib_tags(tag_manager, prefix="Projects")
    trailing = annex_lib_tags(tag_manager, prefix="Projects/")

    assert trailing["prefix"] == "Projects"
    for field in ("tree", "tags", "total_unique_tags", "total_tagged_entries"):
        assert trailing[field] == plain[field]

    nested = annex_lib_tags(tag_manager, prefix="Projects/4N课题")
    for prefix in ("Projects/4N课题/", "  Projects / 4N课题 /  "):
        payload = annex_lib_tags(tag_manager, prefix=prefix)
        assert payload["prefix"] == "Projects/4N课题"
        for field in ("tree", "tags", "total_unique_tags", "total_tagged_entries"):
            assert payload[field] == nested[field]


def test_list_tags_accepts_single_trailing_slash_prefix(tag_manager) -> None:
    with tag_manager.index.reading():
        plain = list_tags(tag_manager.index, prefix="projects / 4n课题")
        trailing = list_tags(tag_manager.index, prefix="projects / 4n课题/")

    assert trailing["prefix"] == "projects/4n课题"
    for field in ("tree", "tags", "total_unique_tags", "total_tagged_entries"):
        assert trailing[field] == plain[field]


def test_cli_tags_accepts_trailing_slash_prefix(
    tag_library: Path, tmp_path: Path, capsys
) -> None:
    index_path = tmp_path / "cli-tags-slash.sqlite3"

    code = cli.main(
        [
            "tags",
            "--prefix",
            "Projects/",
            "--library",
            str(tag_library),
            "--index",
            str(index_path),
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["prefix"] == "Projects"
    assert payload["total_unique_tags"] == 6
    assert payload["total_tagged_entries"] == 4
    assert [node["path"] for node in payload["tree"]] == ["Projects"]

    code = cli.main(
        [
            "tags",
            "--prefix",
            "Projects/",
            "--fmt",
            "tree",
            "--library",
            str(tag_library),
            "--index",
            str(index_path),
        ]
    )
    assert code == 0
    assert capsys.readouterr().out.splitlines() == [
        "Projects (total: 4, direct: 1)",
        "  4N课题 (total: 3, direct: 2)",
        "    Sub (total: 1, direct: 1)",
        "  A (total: 2, direct: 2)",
        "  B (total: 1, direct: 0)",
        "    Deep (total: 1, direct: 1)",
    ]


def test_malformed_prefixes_still_rejected(tag_manager) -> None:
    for prefix in ("/", "/Projects", "Projects//", "Projects/ /"):
        with pytest.raises(ToolError) as failure:
            annex_lib_tags(tag_manager, prefix=prefix)
        assert failure.value.code == "invalid_argument"


def test_validate_tag_syntax_still_rejects_trailing_slash() -> None:
    assert validate_tag_syntax("trailing/") is not None
    assert validate_tag_syntax("Projects/") is not None


def test_cli_tags_json_and_tree_formats(tag_library: Path, tmp_path: Path, capsys) -> None:
    index_path = tmp_path / "cli-tags.sqlite3"

    code = cli.main(
        ["tags", "--library", str(tag_library), "--index", str(index_path)]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total_unique_tags"] == 9
    assert payload["total_tagged_entries"] == 4
    assert [node["name"] for node in payload["tree"]] == ["Projects", "Topics"]

    code = cli.main(
        [
            "tags",
            "--fmt",
            "tree",
            "--library",
            str(tag_library),
            "--index",
            str(index_path),
        ]
    )
    assert code == 0
    assert capsys.readouterr().out.splitlines() == [
        "Projects (total: 4, direct: 1)",
        "  4N课题 (total: 3, direct: 2)",
        "    Sub (total: 1, direct: 1)",
        "  A (total: 2, direct: 2)",
        "  B (total: 1, direct: 0)",
        "    Deep (total: 1, direct: 1)",
        "Topics (total: 2, direct: 0)",
        "  Bio (total: 2, direct: 1)",
        "    Protein (total: 1, direct: 1)",
    ]

    code = cli.main(
        [
            "tags",
            "--prefix",
            "Projects/4N课题",
            "--fmt",
            "tree",
            "--library",
            str(tag_library),
            "--index",
            str(index_path),
        ]
    )
    assert code == 0
    assert capsys.readouterr().out.splitlines() == [
        "4N课题 (total: 3, direct: 2)",
        "  Sub (total: 1, direct: 1)",
    ]

    code = cli.main(
        [
            "tags",
            "--prefix",
            "No/Such",
            "--fmt",
            "tree",
            "--library",
            str(tag_library),
            "--index",
            str(index_path),
        ]
    )
    assert code == 0
    assert capsys.readouterr().out.strip() == ""


def test_render_tag_tree_empty() -> None:
    assert cli.render_tag_tree({"tree": []}) == ""


def test_cli_tags_rejects_invalid_prefix_with_json_error(
    tag_library: Path, tmp_path: Path, capsys
) -> None:
    code = cli.main(
        [
            "tags",
            "--prefix",
            "a//b",
            "--library",
            str(tag_library),
            "--index",
            str(tmp_path / "cli-tags-error.sqlite3"),
        ]
    )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "invalid_argument"
