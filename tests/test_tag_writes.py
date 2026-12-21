"""Dedicated ``annex-lib-tag`` write tool: entry updates and global rename.

Covers per-entry ``add``/``remove``/``set_tags``/``clear`` mutations,
revision guards, validation errors, single-commit batch updates, global
subtree rename (including case-only names, collisions, disabled collections
and replay), rollback/dirty-worktree conflicts, idempotent request replay,
and CLI/MCP parity through the shared tool table.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from annex_library import cli
from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.tool_table import TOOL_BY_NAME, make_tool_callable
from annex_library.tools import ToolError, annex_lib_search, annex_lib_tag
from annex_library.writes import WriteError, tag_records
from tests.fixtures import _run, _write, _write_json, clone_fixture
from tests.test_search import (
    ARXIV_ENTRY_ID,
    ARXIV_GLANCE,
    WILEY_BUNDLE,
    WILEY_ENTRY_ID,
    WILEY_GLANCE,
)

WILEY_META_PATH = f"{WILEY_BUNDLE}/metadata.json"
ARXIV_BUNDLE = f"DOI/{ARXIV_ENTRY_ID}"
ARXIV_META_PATH = f"{ARXIV_BUNDLE}/metadata.json"
WILEY_INITIAL_TAGS = [
    "gamma-prefoldin",
    "protein-heme",
    "nanowire",
    "conductive-AFM",
    "bioelectronics",
]
_CONFIG_EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.json"


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), *args], text=True, encoding="utf-8"
    ).strip()


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def read_metadata(root: Path, meta_path: str) -> dict:
    return json.loads((root / meta_path).read_text(encoding="utf-8"))


def add_misc(root: Path, entry_id: str, title: str, tags: list[str]) -> str:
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
    return f"{bundle}/metadata.json"


def write_config_without(root: Path, collection: str) -> None:
    payload = json.loads(_CONFIG_EXAMPLE.read_text(encoding="utf-8"))
    payload["collections"].pop(collection)
    (root / "config.json").write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )


@pytest.fixture()
def writer(fixture_library: Path, tmp_path: Path):
    root = clone_fixture(fixture_library, tmp_path / "TagWriteLibrary")
    manager = IndexManager(Index(tmp_path / "tag-writes.sqlite3", root), watch=False)
    manager.start()
    yield manager
    manager.stop()


def test_single_entry_mutations_accept_short_id_and_paths(writer):
    root = writer.index.library_root
    summary_before = (root / WILEY_GLANCE).read_bytes()
    initial = read_metadata(root, WILEY_META_PATH)["tags"]
    assert initial == WILEY_INITIAL_TAGS

    for request_id, path, kwargs, expected in [
        ("tag-add", WILEY_ENTRY_ID, {"add": ["added"]}, [*initial, "added"]),
        ("tag-remove", WILEY_BUNDLE, {"remove": ["added"]}, initial),
        (
            "tag-set",
            WILEY_GLANCE,
            {"set_tags": ["Projects/A", "Topics/Bio"]},
            ["Projects/A", "Topics/Bio"],
        ),
        ("tag-clear", WILEY_META_PATH, {"clear": True}, []),
    ]:
        before_tags = read_metadata(root, WILEY_META_PATH)["tags"]
        result = annex_lib_tag(
            writer, paths=[path], request_id=request_id, **kwargs
        )
        assert result["status"] == "committed"
        assert result["operation"] == "update"
        assert result["summary"] == {
            "matched": 1,
            "updated": 1,
            "unchanged": 0,
        }
        assert result["unchanged"] == []
        assert len(result["updated"]) == 1
        item = result["updated"][0]
        assert item["entry_id"] == WILEY_ENTRY_ID
        assert item["metadata_path"] == WILEY_META_PATH
        assert item["tags_before"] == before_tags
        assert item["tags_after"] == expected
        assert item["tags_after"] == read_metadata(root, WILEY_META_PATH)["tags"]
        data = (root / WILEY_META_PATH).read_bytes()
        assert item["revision"] == blob_sha(data)
        assert git(
            root, "show", "--format=", "--name-only", result["commit_sha"]
        ) == WILEY_META_PATH
        assert (root / WILEY_GLANCE).read_bytes() == summary_before


def test_add_and_set_tags_clean_whitespace_and_dedup_preserving_existing_case(writer):
    root = writer.index.library_root
    meta_path = add_misc(
        root,
        "20261201T000000.000101Z",
        "Casing note",
        ["Projects/A", "Beta/Gamma"],
    )
    writer.refresh_now()

    added = annex_lib_tag(
        writer,
        paths=["Misc/20261201T000000.000101Z"],
        add=["  projects / a  ", " New / Tag ", "beta / gamma"],
        request_id="tag-clean-add",
    )
    assert added["status"] == "committed"
    assert added["updated"][0]["tags_before"] == ["Projects/A", "Beta/Gamma"]
    assert added["updated"][0]["tags_after"] == [
        "Projects/A",
        "Beta/Gamma",
        "New/Tag",
    ]
    assert read_metadata(root, meta_path)["tags"] == [
        "Projects/A",
        "Beta/Gamma",
        "New/Tag",
    ]

    replaced = annex_lib_tag(
        writer,
        paths=["Misc/20261201T000000.000101Z"],
        set_tags=["  Alpha / One  ", "alpha/one", " B "],
        request_id="tag-clean-set",
    )
    assert replaced["status"] == "committed"
    assert replaced["updated"][0]["tags_after"] == ["Alpha/One", "B"]
    assert read_metadata(root, meta_path)["tags"] == ["Alpha/One", "B"]


def test_batch_update_creates_exactly_one_commit_touching_only_metadata(writer):
    root = writer.index.library_root
    before = git(root, "rev-parse", "HEAD")
    summaries = {
        path: (root / path).read_bytes() for path in (WILEY_GLANCE, ARXIV_GLANCE)
    }

    result = annex_lib_tag(
        writer,
        paths=[WILEY_BUNDLE, ARXIV_ENTRY_ID],
        add=["batch-tag"],
        request_id="tag-batch",
    )
    assert result["status"] == "committed"
    assert result["operation"] == "update"
    assert result["summary"] == {"matched": 2, "updated": 2, "unchanged": 0}
    assert {item["entry_id"] for item in result["updated"]} == {
        WILEY_ENTRY_ID,
        ARXIV_ENTRY_ID,
    }
    assert result["commit_sha"] == git(root, "rev-parse", "HEAD")
    assert git(root, "rev-list", "--count", f"{before}..HEAD") == "1"
    changed = set(
        git(root, "show", "--format=", "--name-only", result["commit_sha"]).splitlines()
    )
    assert changed == {WILEY_META_PATH, ARXIV_META_PATH}
    assert "batch-tag" in read_metadata(root, WILEY_META_PATH)["tags"]
    assert "batch-tag" in read_metadata(root, ARXIV_META_PATH)["tags"]
    for path, data in summaries.items():
        assert (root / path).read_bytes() == data


def test_revision_checked_on_single_entry_update(writer):
    root = writer.index.library_root
    original = (root / WILEY_META_PATH).read_bytes()
    old_revision = blob_sha(original)

    updated = annex_lib_tag(
        writer,
        paths=[WILEY_ENTRY_ID],
        add=["revised"],
        revision=old_revision,
        request_id="tag-rev-ok",
    )
    assert updated["status"] == "committed"
    new_bytes = (root / WILEY_META_PATH).read_bytes()
    new_revision = blob_sha(new_bytes)
    assert new_revision != old_revision
    assert updated["updated"][0]["revision"] == new_revision

    head_after = git(root, "rev-parse", "HEAD")
    tags_after = read_metadata(root, WILEY_META_PATH)["tags"]
    with pytest.raises(ToolError) as stale:
        annex_lib_tag(
            writer,
            paths=[WILEY_ENTRY_ID],
            add=["stale"],
            revision=old_revision,
            request_id="tag-rev-stale",
        )
    assert stale.value.code == "conflict"
    assert git(root, "rev-parse", "HEAD") == head_after
    assert read_metadata(root, WILEY_META_PATH)["tags"] == tags_after

    with pytest.raises(ToolError) as multiple:
        annex_lib_tag(
            writer,
            paths=[WILEY_BUNDLE, ARXIV_ENTRY_ID],
            add=["multi"],
            revision=new_revision,
            request_id="tag-rev-multi",
        )
    assert multiple.value.code == "invalid_argument"
    assert git(root, "rev-parse", "HEAD") == head_after


def test_validation_errors_reject_without_committing(writer):
    root = writer.index.library_root
    before = git(root, "rev-parse", "HEAD")

    cases = [
        ("empty-paths", {"paths": [], "add": ["x"], "request_id": "bad-empty"}),
        ("non-list-paths", {"paths": "Misc/x", "add": ["x"], "request_id": "bad-paths"}),
        ("blank-path", {"paths": ["  "], "add": ["x"], "request_id": "bad-blank"}),
        ("no-mutation", {"paths": [WILEY_ENTRY_ID], "request_id": "bad-none"}),
        (
            "set-plus-add",
            {
                "paths": [WILEY_ENTRY_ID],
                "set_tags": ["x"],
                "add": ["y"],
                "request_id": "bad-set-add",
            },
        ),
        (
            "set-plus-clear",
            {
                "paths": [WILEY_ENTRY_ID],
                "set_tags": ["x"],
                "clear": True,
                "request_id": "bad-set-clear",
            },
        ),
        (
            "clear-plus-remove",
            {
                "paths": [WILEY_ENTRY_ID],
                "clear": True,
                "remove": ["x"],
                "request_id": "bad-clear-remove",
            },
        ),
        (
            "overlap",
            {
                "paths": [WILEY_ENTRY_ID],
                "add": ["Projects/A"],
                "remove": [" projects / a "],
                "request_id": "bad-overlap",
            },
        ),
        (
            "invalid-add",
            {"paths": [WILEY_ENTRY_ID], "add": ["a//b"], "request_id": "bad-add"},
        ),
        (
            "invalid-remove",
            {"paths": [WILEY_ENTRY_ID], "remove": ["/a"], "request_id": "bad-rm"},
        ),
        (
            "invalid-set",
            {"paths": [WILEY_ENTRY_ID], "set_tags": ["a\\b"], "request_id": "bad-set"},
        ),
        (
            "invalid-revision-format",
            {
                "paths": [WILEY_ENTRY_ID],
                "add": ["x"],
                "revision": "abc",
                "request_id": "bad-rev-format",
            },
        ),
        (
            "revision-multiple",
            {
                "paths": [WILEY_BUNDLE, ARXIV_ENTRY_ID],
                "add": ["x"],
                "revision": "0" * 40,
                "request_id": "bad-rev-multi",
            },
        ),
        (
            "rename-only-from",
            {"rename_from": "Projects/A", "request_id": "bad-ren-from"},
        ),
        (
            "rename-only-to",
            {"rename_to": "Projects/A", "request_id": "bad-ren-to"},
        ),
        (
            "rename-plus-paths",
            {
                "rename_from": "Projects/A",
                "rename_to": "Projects/B",
                "paths": [WILEY_ENTRY_ID],
                "request_id": "bad-ren-paths",
            },
        ),
        (
            "rename-plus-add",
            {
                "rename_from": "Projects/A",
                "rename_to": "Projects/B",
                "add": ["x"],
                "request_id": "bad-ren-add",
            },
        ),
        (
            "rename-plus-revision",
            {
                "rename_from": "Projects/A",
                "rename_to": "Projects/B",
                "revision": "0" * 40,
                "request_id": "bad-ren-rev",
            },
        ),
        (
            "rename-plus-clear",
            {
                "rename_from": "Projects/A",
                "rename_to": "Projects/B",
                "clear": True,
                "request_id": "bad-ren-clear",
            },
        ),
        (
            "rename-equal",
            {
                "rename_from": "Projects/A",
                "rename_to": " Projects / A ",
                "request_id": "bad-ren-equal",
            },
        ),
        (
            "rename-invalid-from",
            {"rename_from": "a//b", "rename_to": "x", "request_id": "bad-ren-bad1"},
        ),
        (
            "rename-invalid-to",
            {"rename_from": "x", "rename_to": "/a", "request_id": "bad-ren-bad2"},
        ),
    ]
    for label, kwargs in cases:
        with pytest.raises(ToolError) as failure:
            annex_lib_tag(writer, **kwargs)
        assert failure.value.code == "invalid_argument", label
        assert git(root, "rev-parse", "HEAD") == before, label

    with pytest.raises(WriteError) as direct:
        tag_records(writer, paths=[], add=["x"], request_id="direct-bad")
    assert direct.value.code == "invalid_argument"


def test_add_and_remove_combined_applies_both(writer):
    root = writer.index.library_root
    initial = read_metadata(root, WILEY_META_PATH)["tags"]
    result = annex_lib_tag(
        writer,
        paths=[WILEY_ENTRY_ID],
        add=["added-tag"],
        remove=["nanowire"],
        request_id="tag-add-remove",
    )
    assert result["status"] == "committed"
    expected = [tag for tag in initial if tag != "nanowire"] + ["added-tag"]
    assert result["updated"][0]["tags_before"] == initial
    assert result["updated"][0]["tags_after"] == expected
    assert read_metadata(root, WILEY_META_PATH)["tags"] == expected


def test_global_subtree_rename_cascades_dedups_and_replays(writer):
    root = writer.index.library_root
    a = add_misc(root, "20261201T000000.000201Z", "Rename A", ["Projects/4N", "Other"])
    b = add_misc(
        root,
        "20261201T000000.000202Z",
        "Rename B",
        ["Projects/4N/Sub", "Projects/4N/Sub/Deep"],
    )
    c = add_misc(
        root,
        "20261201T000000.000203Z",
        "Rename C",
        ["projects/4n", "projects/4n/Sub", "Projects/40"],
    )
    d = add_misc(
        root,
        "20261201T000000.000204Z",
        "Rename D",
        ["Archive/4N", "Projects/4N"],
    )
    e = add_misc(root, "20261201T000000.000205Z", "Rename E", ["Other"])
    writer.refresh_now()
    e_before = (root / e).read_bytes()
    head_before = git(root, "rev-parse", "HEAD")

    result = annex_lib_tag(
        writer,
        rename_from="Projects/4N",
        rename_to="Archive/4N",
        request_id="rename-subtree",
    )
    assert result["status"] == "committed"
    assert result["operation"] == "rename"
    assert result["summary"] == {"matched": 4, "updated": 4, "unchanged": 0}
    assert {item["entry_id"] for item in result["updated"]} == {
        "20261201T000000.000201Z",
        "20261201T000000.000202Z",
        "20261201T000000.000203Z",
        "20261201T000000.000204Z",
    }
    assert read_metadata(root, a)["tags"] == ["Archive/4N", "Other"]
    assert read_metadata(root, b)["tags"] == [
        "Archive/4N/Sub",
        "Archive/4N/Sub/Deep",
    ]
    assert read_metadata(root, c)["tags"] == [
        "Archive/4N",
        "Archive/4N/Sub",
        "Projects/40",
    ]
    assert read_metadata(root, d)["tags"] == ["Archive/4N"]
    assert (root / e).read_bytes() == e_before
    assert result["commit_sha"] == git(root, "rev-parse", "HEAD")
    assert git(root, "rev-list", "--count", f"{head_before}..HEAD") == "1"
    changed = set(
        git(root, "show", "--format=", "--name-only", result["commit_sha"]).splitlines()
    )
    assert changed == {a, b, c, d}
    assert annex_lib_search(writer, tags=["Projects/4N"])["total_works"] == 0
    assert annex_lib_search(writer, tags=["Archive/4N"])["total_works"] >= 4

    replay = annex_lib_tag(
        writer,
        rename_from="Projects/4N",
        rename_to="Archive/4N",
        request_id="rename-subtree",
    )
    assert replay["status"] == "committed"
    assert replay["replayed"] is True
    assert replay["commit_sha"] == result["commit_sha"]
    assert replay["updated"] == result["updated"]
    assert git(root, "rev-parse", "HEAD") == result["commit_sha"]


def test_global_rename_case_only_preserves_remaining_casing(writer):
    root = writer.index.library_root
    lower = add_misc(
        root,
        "20261201T000000.000301Z",
        "Case lower",
        ["projects/4n", "projects/4n/Sub/Deep", "Other"],
    )
    canonical = add_misc(
        root, "20261201T000000.000302Z", "Case canonical", ["Projects/4N"]
    )
    collision = add_misc(
        root, "20261201T000000.000303Z", "Case prefix collision", ["projects/4n2"]
    )
    writer.refresh_now()
    canonical_before = (root / canonical).read_bytes()
    collision_before = (root / collision).read_bytes()

    result = annex_lib_tag(
        writer,
        rename_from="projects/4n",
        rename_to="Projects/4N",
        request_id="rename-case",
    )
    assert result["status"] == "committed"
    assert result["operation"] == "rename"
    assert result["summary"] == {"matched": 2, "updated": 1, "unchanged": 1}
    assert [item["entry_id"] for item in result["updated"]] == [
        "20261201T000000.000301Z"
    ]
    assert result["unchanged"] == ["20261201T000000.000302Z"]
    assert read_metadata(root, lower)["tags"] == [
        "Projects/4N",
        "Projects/4N/Sub/Deep",
        "Other",
    ]
    assert (root / canonical).read_bytes() == canonical_before
    assert (root / collision).read_bytes() == collision_before


def test_global_rename_zero_matches_is_unchanged(writer):
    root = writer.index.library_root
    before = git(root, "rev-parse", "HEAD")
    status = git(root, "status", "--porcelain")
    result = annex_lib_tag(
        writer,
        rename_from="No/Such",
        rename_to="Other/Path",
        request_id="rename-none",
    )
    assert result == {
        "status": "unchanged",
        "commit_sha": None,
        "request_id": "rename-none",
        "operation": "rename",
        "updated": [],
        "unchanged": [],
        "summary": {"matched": 0, "updated": 0, "unchanged": 0},
    }
    assert git(root, "rev-parse", "HEAD") == before
    assert git(root, "status", "--porcelain") == status


def test_global_rename_skips_unconfigured_collection_and_path_target_is_disabled(writer):
    root = writer.index.library_root
    meta_path = add_misc(
        root, "20261201T000000.000401Z", "Disabled rename", ["Projects/4N"]
    )
    writer.refresh_now()
    write_config_without(root, "Misc")
    writer.refresh_now()
    assert annex_lib_search(writer, title="Disabled rename")["total_works"] == 0
    assert read_metadata(root, meta_path)["tags"] == ["Projects/4N"]

    before = git(root, "rev-parse", "HEAD")
    result = annex_lib_tag(
        writer,
        rename_from="Projects/4N",
        rename_to="Archive/4N",
        request_id="rename-disabled",
    )
    assert result["status"] == "unchanged"
    assert result["commit_sha"] is None
    assert result["summary"] == {"matched": 0, "updated": 0, "unchanged": 0}
    assert git(root, "rev-parse", "HEAD") == before
    assert read_metadata(root, meta_path)["tags"] == ["Projects/4N"]

    with pytest.raises(ToolError) as failure:
        annex_lib_tag(
            writer,
            paths=[meta_path],
            add=["Archive/4N"],
            request_id="tag-disabled-path",
        )
    assert failure.value.code == "collection_disabled"
    assert "Misc" in str(failure.value)
    assert "config.json" in str(failure.value)
    assert git(root, "rev-parse", "HEAD") == before


def test_dirty_worktree_conflict_and_rollback_on_commit_failure(writer):
    root = writer.index.library_root
    metadata = root / WILEY_META_PATH
    original = metadata.read_bytes()
    metadata.write_bytes(original + b"\n")
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as dirty:
        annex_lib_tag(
            writer,
            paths=[WILEY_ENTRY_ID],
            add=["dirty"],
            request_id="tag-dirty",
        )
    assert dirty.value.code == "conflict"
    assert git(root, "rev-parse", "HEAD") == before
    assert metadata.read_bytes() == original + b"\n"
    git(root, "checkout", "--", WILEY_META_PATH)

    wiley_before = (root / WILEY_META_PATH).read_bytes()
    arxiv_before = (root / ARXIV_META_PATH).read_bytes()
    status_before = git(root, "status", "--porcelain")
    git(root, "config", "user.name", "")
    try:
        with pytest.raises(ToolError) as failure:
            annex_lib_tag(
                writer,
                paths=[WILEY_ENTRY_ID, ARXIV_ENTRY_ID],
                add=["rollback"],
                request_id="tag-rollback",
            )
        assert failure.value.code == "git_failed"
        assert git(root, "rev-parse", "HEAD") == before
        assert (root / WILEY_META_PATH).read_bytes() == wiley_before
        assert (root / ARXIV_META_PATH).read_bytes() == arxiv_before
        assert git(root, "status", "--porcelain") == status_before
    finally:
        git(root, "config", "user.name", "Fixture")


def test_request_id_replay_is_idempotent_and_mismatch_conflicts(writer):
    root = writer.index.library_root
    args = dict(paths=[WILEY_ENTRY_ID], add=["replay-tag"], request_id="tag-replay")
    first = annex_lib_tag(writer, **args)
    assert first["status"] == "committed"
    assert first["request_id"] == "tag-replay"
    assert first["replayed"] is False
    assert git(root, "rev-parse", "HEAD") == first["commit_sha"]

    replay = annex_lib_tag(writer, **args)
    assert replay["status"] == "committed"
    assert replay["request_id"] == "tag-replay"
    assert replay["replayed"] is True
    assert replay["commit_sha"] == first["commit_sha"]
    assert replay["updated"] == first["updated"]
    assert replay["summary"] == first["summary"]

    with pytest.raises(ToolError) as mismatch:
        annex_lib_tag(
            writer,
            paths=[WILEY_ENTRY_ID],
            add=["different-tag"],
            request_id="tag-replay",
        )
    assert mismatch.value.code == "conflict"
    assert git(root, "rev-parse", "HEAD") == first["commit_sha"]


def test_omitted_request_id_is_auto_generated(writer):
    root = writer.index.library_root
    result = annex_lib_tag(writer, paths=[WILEY_ENTRY_ID], add=["auto-tag"])
    assert result["status"] == "committed"
    assert result["replayed"] is False
    assert result["commit_sha"] == git(root, "rev-parse", "HEAD")
    request_id = result["request_id"]
    assert isinstance(request_id, str) and request_id
    assert request_id.isascii() and len(request_id) <= 256
    assert "auto-tag" in read_metadata(root, WILEY_META_PATH)["tags"]

    unchanged = annex_lib_tag(writer, paths=[WILEY_ENTRY_ID], add=["auto-tag"])
    assert unchanged["status"] == "unchanged"
    assert unchanged["commit_sha"] is None
    assert isinstance(unchanged["request_id"], str) and unchanged["request_id"]
    assert unchanged["request_id"] != request_id
    assert git(root, "rev-parse", "HEAD") == result["commit_sha"]


@pytest.mark.parametrize("bad", ["", "   ", "x" * 257])
def test_invalid_explicit_request_id_is_rejected(writer, bad):
    root = writer.index.library_root
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as failure:
        annex_lib_tag(
            writer,
            paths=[WILEY_ENTRY_ID],
            add=["bad-request-id"],
            request_id=bad,
        )
    assert failure.value.code == "invalid_argument"
    assert git(root, "rev-parse", "HEAD") == before
    assert "bad-request-id" not in read_metadata(root, WILEY_META_PATH)["tags"]


def test_noop_update_creates_no_commit(writer):
    root = writer.index.library_root
    before = git(root, "rev-parse", "HEAD")
    meta_before = (root / WILEY_META_PATH).read_bytes()
    for kwargs, expected_matched in [
        ({"add": ["gamma-prefoldin"]}, 1),
        ({"remove": ["no-such-tag"]}, 1),
        ({"set_tags": list(WILEY_INITIAL_TAGS)}, 1),
    ]:
        result = annex_lib_tag(
            writer,
            paths=[WILEY_ENTRY_ID],
            request_id=f"noop-{next(iter(kwargs))}",
            **kwargs,
        )
        assert result == {
            "status": "unchanged",
            "commit_sha": None,
            "request_id": f"noop-{next(iter(kwargs))}",
            "operation": "update",
            "updated": [],
            "unchanged": [WILEY_ENTRY_ID],
            "summary": {
                "matched": expected_matched,
                "updated": 0,
                "unchanged": expected_matched,
            },
        }
        assert git(root, "rev-parse", "HEAD") == before
        assert (root / WILEY_META_PATH).read_bytes() == meta_before


def test_cli_and_mcp_tag_parity(fixture_library: Path, tmp_path: Path, capsys):
    cli_root = clone_fixture(fixture_library, tmp_path / "CliLibrary")
    mcp_root = clone_fixture(fixture_library, tmp_path / "McpLibrary")

    code = cli.main(
        [
            "tag",
            "--paths",
            WILEY_ENTRY_ID,
            "--add",
            "cli-mcp",
            "--request-id",
            "tag-parity",
            "--library",
            str(cli_root),
            "--index",
            str(tmp_path / "cli-tag.sqlite3"),
        ]
    )
    assert code == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["status"] == "committed"
    assert "cli-mcp" in read_metadata(cli_root, WILEY_META_PATH)["tags"]

    manager = IndexManager(Index(tmp_path / "mcp-tag.sqlite3", mcp_root), watch=False)
    manager.start()
    try:
        tool = make_tool_callable(TOOL_BY_NAME["annex-lib-tag"], manager)
        mcp_payload = tool(
            paths=[WILEY_ENTRY_ID], add=["cli-mcp"], request_id="tag-parity"
        )
        assert mcp_payload["status"] == "committed"
        assert "cli-mcp" in read_metadata(mcp_root, WILEY_META_PATH)["tags"]

        assert len(cli_payload["commit_sha"]) == 40
        assert len(mcp_payload["commit_sha"]) == 40
        assert {
            key: value
            for key, value in cli_payload.items()
            if key != "commit_sha"
        } == {
            key: value
            for key, value in mcp_payload.items()
            if key != "commit_sha"
        }

        code = cli.main(
            [
                "tag",
                "--rename-from",
                "gamma-prefoldin",
                "--rename-to",
                "refs/gamma-prefoldin",
                "--request-id",
                "tag-cli-rename",
                "--library",
                str(cli_root),
                "--index",
                str(tmp_path / "cli-tag.sqlite3"),
            ]
        )
        assert code == 0
        renamed = json.loads(capsys.readouterr().out)
        assert renamed["status"] == "committed"
        assert renamed["operation"] == "rename"
        assert renamed["summary"]["matched"] == 2
        assert "refs/gamma-prefoldin" in read_metadata(
            cli_root, WILEY_META_PATH
        )["tags"]

        error = tool(paths=[WILEY_ENTRY_ID], request_id="tag-mismatch")
        assert error["error"]["code"] == "invalid_argument"
    finally:
        manager.stop()
