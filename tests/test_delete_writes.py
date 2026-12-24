"""Dedicated ``annex-lib-delete`` write tool: single and batch bundle deletion.

Covers single/batch deletion across path forms and multi-level bundles,
mandatory per-entry revision checks, ``git rm`` preservation of git-annex
objects (present and dropped/dangling symlinks) and recoverability via
``git revert``, dirty-bundle protection, unrelated worktree isolation,
idempotent replay (including after entries leave the index), rollback on
commit failure, and CLI/MCP parity.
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
from annex_library.tools import (
    ToolError,
    annex_lib_delete,
    annex_lib_locate_attachments,
    annex_lib_save,
    annex_lib_search,
    annex_lib_tags,
)
from annex_library.writes import WriteError, delete_records
from tests.fixtures import _run, _write, _write_json, clone_fixture
from tests.test_search import (
    ARXIV_DOI,
    ARXIV_ENTRY_ID,
    ARXIV_GLANCE,
    WILEY_BUNDLE,
    WILEY_DOI,
    WILEY_ENTRY_ID,
    WILEY_GLANCE,
)

WILEY_META_PATH = f"{WILEY_BUNDLE}/metadata.json"
ARXIV_BUNDLE = f"DOI/{ARXIV_ENTRY_ID}"
ARXIV_META_PATH = f"{ARXIV_BUNDLE}/metadata.json"
_CONFIG_EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.json"


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), *args], text=True, encoding="utf-8"
    ).strip()


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def rev_of(root: Path, meta_path: str) -> str:
    return blob_sha((root / meta_path).read_bytes())


def add_misc(root: Path, entry_id: str, title: str, tags: list[str] | None = None) -> tuple[str, str]:
    bundle = f"Misc/{entry_id}"
    meta_path = f"{bundle}/metadata.json"
    _write_json(
        root,
        meta_path,
        {
            "id": entry_id,
            "title": title,
            "source": "test",
            "url": f"https://example.test/{entry_id}",
            "captured": "2026-12-01",
            "stage": "library",
            "tags": tags if tags is not None else ["misc-tag"],
        },
    )
    _write(root, f"{bundle}/summary.md", f"# {title}\n")
    _run(root, "add", meta_path, f"{bundle}/summary.md")
    _run(root, "commit", "-qm", f"test: add {entry_id}")
    return bundle, meta_path


def add_bilibili(root: Path, video_id: str, title: str = "Demo") -> tuple[str, str]:
    bundle = f"Bilibili/{video_id}/Uploader_2026-12-01_{title}"
    meta_path = f"{bundle}/metadata.json"
    _write_json(
        root,
        meta_path,
        {
            "video_id": video_id,
            "title": title,
            "authors": ["Uploader"],
            "source": "bilibili",
            "url": f"https://www.bilibili.com/video/{video_id}",
            "published": "2026-12-01",
            "captured": "2026-12-02",
            "stage": "library",
            "tags": ["video-delete-test"],
        },
    )
    _write(root, f"{bundle}/summary.md", f"# {title}\n")
    _write(root, f"{bundle}/assets/transcript.md", "hello\n")
    _run(root, "add", meta_path, f"{bundle}/summary.md", f"{bundle}/assets/transcript.md")
    _run(root, "commit", "-qm", f"test: add {video_id}")
    return bundle, meta_path


def write_config_without(root: Path, collection: str) -> None:
    payload = json.loads(_CONFIG_EXAMPLE.read_text(encoding="utf-8"))
    payload["collections"].pop(collection)
    (root / "config.json").write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )


@pytest.fixture()
def writer(fixture_library: Path, tmp_path: Path):
    root = clone_fixture(fixture_library, tmp_path / "DeleteWriteLibrary")
    manager = IndexManager(Index(tmp_path / "delete-writes.sqlite3", root), watch=False)
    manager.start()
    yield manager
    manager.stop()


def test_single_delete_accepts_all_path_forms_and_updates_index(writer):
    root = writer.index.library_root
    b1, m1 = add_misc(root, "20261201T000001.000001Z", "By short id", ["only-del-1"])
    b2, m2 = add_misc(root, "20261201T000002.000002Z", "By bundle path", ["only-del-2"])
    b3, m3 = add_misc(root, "20261201T000003.000003Z", "By summary path", ["only-del-3"])
    b4, m4 = add_misc(root, "20261201T000004.000004Z", "By metadata path", ["only-del-4"])
    writer.refresh_now()

    cases = [
        ("del-id", "20261201T000001.000001Z", b1, m1, "only-del-1"),
        ("del-bundle", b2, b2, m2, "only-del-2"),
        ("del-summary", f"{b3}/summary.md", b3, m3, "only-del-3"),
        ("del-meta", m4, b4, m4, "only-del-4"),
    ]
    for request_id, selector, bundle, meta_path, unique_tag in cases:
        rev = rev_of(root, meta_path)
        result = annex_lib_delete(
            writer,
            paths=[selector],
            revisions=[rev],
            request_id=request_id,
        )
        assert result["status"] == "committed"
        assert result["replayed"] is False
        assert result["request_id"] == request_id
        assert result["summary"] == {"deleted": 1, "removed_files": 2}
        assert len(result["deleted"]) == 1
        item = result["deleted"][0]
        assert item["collection"] == "Misc"
        assert item["bundle"] == bundle
        assert item["metadata_path"] == meta_path
        assert item["record_path"] == f"{bundle}/summary.md"
        assert item["revision"] == rev
        assert item["removed_files"] == sorted([meta_path, f"{bundle}/summary.md"])
        assert not (root / bundle).exists()
        assert annex_lib_search(writer, tags=[unique_tag])["total_works"] == 0
        with pytest.raises(ToolError) as missing:
            annex_lib_locate_attachments(writer, path=bundle)
        assert missing.value.code == "not_found"


def test_batch_delete_atomic_commit_multi_level_and_empty_dir_cleanup(writer):
    root = writer.index.library_root
    b_misc, m_misc = add_misc(root, "20261201T000010.000010Z", "Batch misc", ["batch-del"])
    b_vid, m_vid = add_bilibili(root, "BV1DELTEST001", "VideoToDelete")
    # Create an empty untracked subdirectory inside the bundle to verify pruning after commit.
    (root / b_misc / "empty-assets").mkdir()
    writer.refresh_now()

    rev_misc = rev_of(root, m_misc)
    rev_vid = rev_of(root, m_vid)
    before = git(root, "rev-parse", "HEAD")

    result = annex_lib_delete(
        writer,
        paths=["20261201T000010.000010Z", "BV1DELTEST001"],
        revisions=[rev_misc, rev_vid],
        request_id="del-batch-1",
    )
    assert result["status"] == "committed"
    assert result["summary"] == {"deleted": 2, "removed_files": 5}
    assert {item["entry_id"] for item in result["deleted"]} == {
        "20261201T000010.000010Z",
        "BV1DELTEST001",
    }
    assert git(root, "rev-list", "--count", f"{before}..HEAD") == "1"
    assert not (root / b_misc).exists()
    assert not (root / b_vid).exists()
    assert not (root / "Bilibili/BV1DELTEST001").exists()
    assert annex_lib_search(writer, tags=["batch-del"])["total_works"] == 0
    assert annex_lib_search(writer, tags=["video-delete-test"])["total_works"] == 0
    assert all(
        tag["tag"] != "video-delete-test"
        for tag in annex_lib_tags(writer)["tags"]
    )


def test_delete_preserves_annex_objects_handles_dropped_symlinks_and_scopes_commit(
    writer, tmp_path: Path
):
    root = writer.index.library_root
    pdf_present = tmp_path / "present.pdf"
    pdf_present.write_bytes(b"%PDF-1.4 present content")
    pdf_dropped = tmp_path / "dropped.pdf"
    pdf_dropped.write_bytes(b"%PDF-1.4 dropped content")

    saved = annex_lib_save(
        writer,
        metadata={
            "collection": "DOI",
            "doi": "10.5555/delete-annex-test",
            "title": "Delete annex test",
            "source": "publisher",
            "url": "https://doi.org/10.5555/delete-annex-test",
            "published": "2026-01-01",
            "captured": "2026-12-01",
            "tags": ["annex-del"],
            "authors": ["A. Tester"],
            "version_type": "journal-article",
            "body": "# Annex delete test\n",
        },
        staged_files=[str(pdf_present), str(pdf_dropped)],
        request_id="save-for-del",
    )
    bundle = saved["bundle"]
    meta_path = saved["metadata_path"]
    present_rel = f"{bundle}/present.pdf"
    dropped_rel = f"{bundle}/dropped.pdf"

    present_key = git(root, "annex", "lookupkey", present_rel)
    assert present_key
    # Drop one attachment so it becomes a dangling symlink / missing local content.
    git(root, "annex", "drop", "--force", dropped_rel)

    # Create unrelated staged, unstaged, and untracked changes outside the bundle.
    readme = root / "README.md"
    readme.write_text("staged unrelated\n", encoding="utf-8")
    git(root, "add", "README.md")
    readme.write_text("unstaged unrelated\n", encoding="utf-8")
    (root / "untracked-note.txt").write_text("untouched", encoding="utf-8")
    status_before = git(root, "status", "--porcelain")
    staged_blob_before = git(root, "ls-files", "-s", "README.md")

    rev = rev_of(root, meta_path)
    deleted = annex_lib_delete(
        writer,
        paths=[saved["entry_id"]],
        revisions=[rev],
        request_id="del-annex-1",
    )
    assert deleted["status"] == "committed"
    assert deleted["summary"] == {"deleted": 1, "removed_files": 4}
    assert set(deleted["deleted"][0]["removed_files"]) == {
        meta_path,
        saved["record_path"],
        present_rel,
        dropped_rel,
    }
    assert not (root / bundle).exists()
    # Unrelated worktree/index state is completely untouched.
    assert git(root, "status", "--porcelain") == status_before
    assert git(root, "ls-files", "-s", "README.md") == staged_blob_before
    assert readme.read_text(encoding="utf-8") == "unstaged unrelated\n"
    assert (root / "untracked-note.txt").read_text(encoding="utf-8") == "untouched"

    # git-annex object for present.pdf is still in .git/annex/objects and recoverable via git revert.
    objects_dir = root / ".git" / "annex" / "objects"
    assert any(p.name == present_key for p in objects_dir.rglob(present_key))
    git(root, "reset", "--quiet", "HEAD", "--", "README.md")
    git(root, "checkout", "HEAD", "--", "README.md")
    git(root, "revert", "--no-edit", deleted["commit_sha"])
    assert (root / meta_path).is_file()
    assert (root / present_rel).read_bytes() == b"%PDF-1.4 present content"


def test_delete_replay_after_removal_and_payload_conflict(writer, monkeypatch, tmp_path: Path):
    root = writer.index.library_root
    rev = rev_of(root, WILEY_META_PATH)

    # First test normal replay after the entry is already removed from disk and SQLite index.
    deleted = annex_lib_delete(
        writer,
        paths=[WILEY_ENTRY_ID],
        revisions=[rev],
        request_id="del-replay-1",
    )
    assert deleted["status"] == "committed"
    assert deleted["replayed"] is False
    assert annex_lib_search(writer, doi=WILEY_DOI)["total_works"] == 0

    replay = annex_lib_delete(
        writer,
        paths=[WILEY_ENTRY_ID],
        revisions=[rev],
        request_id="del-replay-1",
    )
    assert replay["status"] == "committed"
    assert replay["replayed"] is True
    assert replay["commit_sha"] == deleted["commit_sha"]
    assert replay["deleted"] == deleted["deleted"]
    assert replay["summary"] == deleted["summary"]

    # Same request_id with different payload must fail with conflict.
    with pytest.raises(ToolError) as conflict:
        annex_lib_delete(
            writer,
            paths=[ARXIV_ENTRY_ID],
            revisions=[rev_of(root, ARXIV_META_PATH)],
            request_id="del-replay-1",
        )
    assert conflict.value.code == "conflict"

    # committed_index_pending recovery on a restarted IndexManager.
    arxiv_rev = rev_of(root, ARXIV_META_PATH)

    def broken_refresh(*args, **kwargs):
        raise OSError("index unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(writer, "refresh_now", broken_refresh)
        pending = annex_lib_delete(
            writer,
            paths=[ARXIV_ENTRY_ID],
            revisions=[arxiv_rev],
            request_id="del-pending-1",
        )
    assert pending["status"] == "committed_index_pending"
    assert not (root / ARXIV_BUNDLE).exists()

    restarted = IndexManager(Index(tmp_path / "restarted.sqlite3", root), watch=False)
    try:
        restarted.start()
        recovered = annex_lib_delete(
            restarted,
            paths=[ARXIV_ENTRY_ID],
            revisions=[arxiv_rev],
            request_id="del-pending-1",
        )
        assert recovered["status"] == "committed"
        assert recovered["replayed"] is True
        assert recovered["commit_sha"] == pending["commit_sha"]
        assert annex_lib_search(restarted, doi=ARXIV_DOI)["total_works"] == 0
    finally:
        restarted.stop()


def test_delete_rollback_restores_regular_and_annex_files_on_commit_failure(writer, tmp_path: Path):
    root = writer.index.library_root
    pdf = tmp_path / "rollback.pdf"
    pdf.write_bytes(b"%PDF-1.4 rollback annex")
    saved = annex_lib_save(
        writer,
        metadata={
            "collection": "DOI",
            "doi": "10.5555/rollback-del",
            "title": "Rollback delete",
            "source": "publisher",
            "url": "https://doi.org/10.5555/rollback-del",
            "published": "2026-01-01",
            "captured": "2026-12-01",
            "tags": ["rollback-del"],
            "authors": ["A. Tester"],
            "version_type": "journal-article",
            "body": "# Rollback\n",
        },
        staged_files=[str(pdf)],
        request_id="save-rollback-del",
    )
    bundle = saved["bundle"]
    meta_path = saved["metadata_path"]
    pdf_rel = f"{bundle}/rollback.pdf"
    rev = rev_of(root, meta_path)

    (root / "README.md").write_text("staged before rollback\n", encoding="utf-8")
    git(root, "add", "README.md")
    status_before = git(root, "status", "--porcelain")
    head_before = git(root, "rev-parse", "HEAD")

    git(root, "config", "user.name", "")
    with pytest.raises(ToolError) as failure:
        annex_lib_delete(
            writer,
            paths=[saved["entry_id"]],
            revisions=[rev],
            request_id="del-fail-rollback",
        )
    assert failure.value.code == "git_failed"
    assert git(root, "rev-parse", "HEAD") == head_before
    assert git(root, "status", "--porcelain") == status_before
    assert (root / meta_path).is_file()
    assert (root / saved["record_path"]).is_file()
    assert (root / pdf_rel).read_bytes() == b"%PDF-1.4 rollback annex"
    git(root, "config", "user.name", "Fixture")


def test_delete_revision_mismatch_and_dirty_bundle_are_atomic(writer):
    root = writer.index.library_root
    wiley_rev = rev_of(root, WILEY_META_PATH)
    head_before = git(root, "rev-parse", "HEAD")

    # Batch where entry 1 has a valid revision and entry 2 has a stale revision: neither is deleted.
    with pytest.raises(ToolError) as stale:
        annex_lib_delete(
            writer,
            paths=[WILEY_ENTRY_ID, ARXIV_ENTRY_ID],
            revisions=[wiley_rev, "0" * 40],
            request_id="del-stale-batch",
        )
    assert stale.value.code == "conflict"
    assert stale.value.detail["revision"] == rev_of(root, ARXIV_META_PATH)
    assert (root / WILEY_BUNDLE).is_dir()
    assert (root / ARXIV_BUNDLE).is_dir()
    assert git(root, "rev-parse", "HEAD") == head_before

    # Unstaged edit inside bundle -> conflict.
    summary = root / WILEY_GLANCE
    original_summary = summary.read_bytes()
    summary.write_text("dirty edit\n", encoding="utf-8")
    with pytest.raises(ToolError) as dirty:
        annex_lib_delete(
            writer,
            paths=[WILEY_ENTRY_ID],
            revisions=[wiley_rev],
            request_id="del-dirty-edit",
        )
    assert dirty.value.code == "conflict"
    summary.write_bytes(original_summary)

    # Untracked file inside bundle -> conflict.
    scratch = root / WILEY_BUNDLE / "scratch.txt"
    scratch.write_text("untracked\n", encoding="utf-8")
    with pytest.raises(ToolError) as untracked:
        annex_lib_delete(
            writer,
            paths=[WILEY_ENTRY_ID],
            revisions=[wiley_rev],
            request_id="del-dirty-untracked",
        )
    assert untracked.value.code == "conflict"
    scratch.unlink()
    assert git(root, "rev-parse", "HEAD") == head_before


def test_delete_validation_dedup_disabled_and_broken_metadata(writer):
    root = writer.index.library_root
    head_before = git(root, "rev-parse", "HEAD")
    wiley_rev = rev_of(root, WILEY_META_PATH)

    invalid_cases = [
        ("empty-paths", [], [wiley_rev]),
        ("empty-revs", [WILEY_ENTRY_ID], []),
        ("len-mismatch", [WILEY_ENTRY_ID, ARXIV_ENTRY_ID], [wiley_rev]),
        ("bad-sha", [WILEY_ENTRY_ID], ["not-a-sha"]),
        ("traversal", ["../outside"], [wiley_rev]),
        ("collection-root", ["DOI"], [wiley_rev]),
        ("partial-video-path", ["Bilibili/BV1ABC"], [wiley_rev]),
        ("subfile-path", [f"{WILEY_BUNDLE}/assets/other.pdf"], [wiley_rev]),
        (
            "conflicting-dup-revs",
            [WILEY_ENTRY_ID, WILEY_BUNDLE],
            [wiley_rev, "f" * 40],
        ),
    ]
    for label, paths, revisions in invalid_cases:
        with pytest.raises(ToolError) as err:
            annex_lib_delete(writer, paths=paths, revisions=revisions, request_id=f"bad-{label}")
        assert err.value.code == "invalid_argument", label
        assert git(root, "rev-parse", "HEAD") == head_before, label

    with pytest.raises(WriteError) as direct:
        delete_records(writer, paths=[], revisions=[], request_id="direct-bad")
    assert direct.value.code == "invalid_argument"

    # Nonexistent short ID and nonexistent path-with-slash -> not_found.
    for selector in ("DOI-10.9999_missing", "DOI/DOI-10.9999_missing"):
        with pytest.raises(ToolError) as nf:
            annex_lib_delete(
                writer,
                paths=[selector],
                revisions=["0" * 40],
                request_id=f"nf-{selector}",
            )
        assert nf.value.code == "not_found"

    # Duplicate path resolving to the same bundle with matching revision deduplicates cleanly.
    dedup = annex_lib_delete(
        writer,
        paths=[WILEY_ENTRY_ID, WILEY_BUNDLE, WILEY_META_PATH],
        revisions=[wiley_rev, wiley_rev, wiley_rev],
    )
    assert dedup["status"] == "committed"
    assert dedup["summary"]["deleted"] == 1
    assert isinstance(dedup["request_id"], str) and dedup["request_id"]

    # An entry with invalid/incomplete metadata (fails schema validation) can still be deleted.
    bad_bundle = "Misc/20261201T999999.000001Z"
    bad_meta = f"{bad_bundle}/metadata.json"
    _write(root, bad_meta, '{"id": "20261201T999999.000001Z"}\n')
    _write(root, f"{bad_bundle}/summary.md", "")
    _run(root, "add", bad_meta, f"{bad_bundle}/summary.md")
    _run(root, "commit", "-qm", "test: add broken metadata entry")
    writer.refresh_now()
    deleted_broken = annex_lib_delete(
        writer,
        paths=[bad_bundle],
        revisions=[rev_of(root, bad_meta)],
        request_id="del-broken",
    )
    assert deleted_broken["status"] == "committed"
    assert not (root / bad_bundle).exists()

    # Disabled collection -> collection_disabled.
    write_config_without(root, "DOI")
    with pytest.raises(ToolError) as disabled:
        annex_lib_delete(
            writer,
            paths=[ARXIV_BUNDLE],
            revisions=[rev_of(root, ARXIV_META_PATH)],
            request_id="del-disabled",
        )
    assert disabled.value.code == "collection_disabled"


def test_cli_and_mcp_parity(writer, capsys):
    root = writer.index.library_root
    b1, m1 = add_misc(root, "20261201T000020.000020Z", "CLI delete 1")
    b2, m2 = add_misc(root, "20261201T000021.000021Z", "CLI delete 2")
    b3, m3 = add_misc(root, "20261201T000022.000022Z", "MCP delete 3")
    writer.refresh_now()

    code = cli.main(
        [
            "delete",
            "--library",
            str(root),
            "--index",
            str(writer.index.path),
            "--paths",
            "20261201T000020.000020Z",
            "--revisions",
            rev_of(root, m1),
            "--paths",
            b2,
            "--revisions",
            rev_of(root, m2),
            "--request-id",
            "cli-del-batch",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "committed"
    assert payload["summary"] == {"deleted": 2, "removed_files": 4}
    assert not (root / b1).exists()
    assert not (root / b2).exists()

    # MCP callable parity (success and structured error).
    mcp_delete = make_tool_callable(TOOL_BY_NAME["annex-lib-delete"], writer)
    err = mcp_delete(paths=[b3], revisions=["0" * 40], request_id="mcp-del-bad")
    assert err["error"]["code"] == "conflict"
    ok = mcp_delete(paths=[b3], revisions=[rev_of(root, m3)], request_id="mcp-del-ok")
    assert ok["status"] == "committed"
    assert ok["summary"] == {"deleted": 1, "removed_files": 2}
    assert not (root / b3).exists()
