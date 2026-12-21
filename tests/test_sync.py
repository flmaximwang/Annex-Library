"""Tests for explicit ``annex-lib-sync`` and optional auto-push after writes."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from annex_library import cli
from annex_library.config import ENV_AUTO_PUSH, Config
from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.tools import (
    ToolError,
    annex_lib_save,
    annex_lib_search,
    annex_lib_sync,
)
from tests.fixtures import build_fixture

HAS_ANNEX = shutil.which("git-annex") is not None
requires_annex = pytest.mark.skipif(not HAS_ANNEX, reason="git-annex is not installed")


@pytest.fixture(autouse=True)
def _clear_auto_push_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_AUTO_PUSH, raising=False)


@pytest.fixture
def make_manager(tmp_path: Path):
    started: list[IndexManager] = []

    def make(root: Path, name: str = "index.sqlite3", *, auto_push: bool = False) -> IndexManager:
        manager = IndexManager(
            Index(tmp_path / name, root),
            watch=False,
            auto_push=auto_push,
        )
        manager.start()
        started.append(manager)
        return manager

    yield make
    while started:
        started.pop().stop()


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "sync-test")
    env.setdefault("GIT_AUTHOR_EMAIL", "sync-test@example.test")
    env.setdefault("GIT_COMMITTER_NAME", "sync-test")
    env.setdefault("GIT_COMMITTER_EMAIL", "sync-test@example.test")
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    if check and result.returncode:
        raise AssertionError(
            f"git {' '.join(args)} failed in {cwd}: {result.stderr}\n{result.stdout}"
        )
    return result


def _git_out(cwd: Path, *args: str, check: bool = True) -> str:
    return _git(cwd, *args, check=check).stdout.strip()


def _configure_identity(root: Path) -> None:
    _git(root, "config", "user.name", "sync-test")
    _git(root, "config", "user.email", "sync-test@example.test")


def _plain_library(source: Path, dest: Path) -> Path:
    """Copy the fixture catalog without git-annex into a plain Git checkout."""
    shutil.copytree(
        source,
        dest,
        symlinks=False,
        ignore=shutil.ignore_patterns(".git"),
    )
    _git(dest, "init", "-q", "--initial-branch=main")
    _configure_identity(dest)
    _git(dest, "add", "-A")
    _git(dest, "commit", "-qm", "plain library")
    assert not (dest / ".git" / "annex").exists()
    return dest


def _bare_remote(path: Path, *, annex: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "--bare", "-q", "--initial-branch=main")
    if annex:
        _git(path, "annex", "init", "-q")
    return path


def _metadata(title: str, url: str, **extra: object) -> dict:
    return {
        "collection": "Misc",
        "title": title,
        "body": f"# {title}\n",
        "source": "sync-test",
        "url": url,
        "published": "2026-12-09",
        "captured": "2026-12-09",
        "tags": ["sync"],
        **extra,
    }


def test_plain_git_push_pull_and_index_refresh(fixture_library, tmp_path, make_manager):
    root = _plain_library(fixture_library, tmp_path / "PlainLibrary")
    remote = _bare_remote(tmp_path / "plain-remote.git")
    _git(root, "remote", "add", "origin", str(remote))
    manager = make_manager(root, "one.sqlite3")

    saved_a = annex_lib_save(
        manager,
        metadata=_metadata("Plain A", "https://example.test/plain-a"),
        request_id="plain-a",
    )
    assert saved_a["status"] == "committed"
    assert "push" not in saved_a
    assert _git_out(remote, "rev-parse", "--verify", "refs/heads/main", check=False) == ""

    pushed_a = annex_lib_sync(manager, direction="push")
    assert pushed_a["status"] == "synced"
    assert pushed_a["direction"] == "push"
    assert pushed_a["remote"] == "origin"
    assert pushed_a["annex"] is False
    assert pushed_a["content"] is True
    assert pushed_a["head_before"] == pushed_a["head_after"] == saved_a["commit_sha"]
    assert pushed_a["updated"] is False
    assert _git_out(remote, "rev-parse", "refs/heads/main") == saved_a["commit_sha"]

    clone = tmp_path / "Clone"
    _git(tmp_path, "clone", "-q", str(remote), str(clone))
    _configure_identity(clone)
    other = make_manager(clone, "two.sqlite3")
    saved_b = annex_lib_save(
        other,
        metadata=_metadata("Plain B", "https://example.test/plain-b"),
        request_id="plain-b",
    )
    assert saved_b["status"] == "committed"
    pushed_b = annex_lib_sync(other, direction="push")
    assert pushed_b["status"] == "synced"
    assert pushed_b["annex"] is False
    assert _git_out(remote, "rev-parse", "refs/heads/main") == saved_b["commit_sha"]

    pulled = annex_lib_sync(manager, direction="pull")
    assert pulled["status"] == "synced"
    assert pulled["direction"] == "pull"
    assert pulled["updated"] is True
    assert pulled["head_before"] == saved_a["commit_sha"]
    assert pulled["head_after"] == saved_b["commit_sha"]
    assert _git_out(root, "rev-parse", "HEAD") == saved_b["commit_sha"]

    found = annex_lib_search(manager, title="Plain B")
    assert found["total_works"] == 1
    assert found["works"][0]["versions"][0]["entry_id"] == saved_b["entry_id"]


def test_plain_git_sync_both_pulls_and_pushes(fixture_library, tmp_path, make_manager):
    root = _plain_library(fixture_library, tmp_path / "PlainLibrary")
    remote = _bare_remote(tmp_path / "plain-remote.git")
    _git(root, "remote", "add", "origin", str(remote))
    manager = make_manager(root, "both.sqlite3")

    # Initial push establishes the remote branch.
    initial = annex_lib_sync(manager, direction="push")
    assert initial["status"] == "synced"
    assert _git_out(remote, "rev-parse", "refs/heads/main") == _git_out(
        root, "rev-parse", "HEAD"
    )

    saved = annex_lib_save(
        manager,
        metadata=_metadata("Both Entry", "https://example.test/both"),
        request_id="both-entry",
    )
    both = annex_lib_sync(manager, direction="both")
    assert both["status"] == "synced"
    assert both["direction"] == "both"
    assert both["head_before"] == both["head_after"] == saved["commit_sha"]
    assert _git_out(remote, "rev-parse", "refs/heads/main") == saved["commit_sha"]

    # A remote-ahead update is pulled by direction=both as well.
    clone = tmp_path / "CloneBoth"
    _git(tmp_path, "clone", "-q", str(remote), str(clone))
    _configure_identity(clone)
    other = make_manager(clone, "clone.sqlite3")
    remote_save = annex_lib_save(
        other,
        metadata=_metadata("Remote Update", "https://example.test/remote-update"),
        request_id="remote-update",
    )
    assert annex_lib_sync(other, direction="push")["status"] == "synced"

    pulled = annex_lib_sync(manager, direction="both")
    assert pulled["status"] == "synced"
    assert pulled["updated"] is True
    assert pulled["head_before"] == saved["commit_sha"]
    assert pulled["head_after"] == remote_save["commit_sha"]
    found = annex_lib_search(manager, title="Remote Update")
    assert found["total_works"] == 1


def test_sync_validation_errors(fixture_library, tmp_path, make_manager):
    root = _plain_library(fixture_library, tmp_path / "PlainLibrary")
    remote = _bare_remote(tmp_path / "plain-remote.git")
    _git(root, "remote", "add", "origin", str(remote))
    manager = make_manager(root, "errors.sqlite3")

    for direction in ("sideways", "", None):
        with pytest.raises(ToolError) as failure:
            annex_lib_sync(manager, direction=direction)  # type: ignore[arg-type]
        assert failure.value.code == "invalid_argument"

    with pytest.raises(ToolError) as failure:
        annex_lib_sync(manager, content="yes")  # type: ignore[arg-type]
    assert failure.value.code == "invalid_argument"

    for remote_name in ("", "  ", "bad remote", "bad\tremote", "--all", "-o"):
        with pytest.raises(ToolError) as failure:
            annex_lib_sync(manager, remote=remote_name)
        assert failure.value.code == "invalid_argument"

    with pytest.raises(ToolError) as failure:
        annex_lib_sync(manager, remote="missing")
    assert failure.value.code == "not_found"

    no_remotes_root = _plain_library(fixture_library, tmp_path / "NoRemotes")
    no_remotes = make_manager(no_remotes_root, "no-remotes.sqlite3")
    with pytest.raises(ToolError) as failure:
        annex_lib_sync(no_remotes)
    assert failure.value.code == "no_remote"
    assert failure.value.detail == {}
    assert "No Git remotes are configured" in str(failure.value)

    git_dir = Path(_git_out(root, "rev-parse", "--absolute-git-dir"))
    (git_dir / "MERGE_HEAD").write_text("deadbeef\n", encoding="utf-8")
    with pytest.raises(ToolError) as failure:
        annex_lib_sync(manager)
    assert failure.value.code == "conflict"


def test_auto_push_succeeds_and_skips_replay_and_unchanged(fixture_library, tmp_path, make_manager):
    root = _plain_library(fixture_library, tmp_path / "PlainLibrary")
    remote = _bare_remote(tmp_path / "plain-remote.git")
    _git(root, "remote", "add", "origin", str(remote))
    manager = make_manager(root, "auto.sqlite3", auto_push=True)

    metadata = _metadata(
        "Auto Push Entry",
        "https://example.test/auto-push",
        id="20261209T000000.000000Z",
    )
    saved = annex_lib_save(manager, metadata=metadata, request_id="auto-push-1")
    assert saved["status"] == "committed"
    assert saved["push"]["status"] == "pushed"
    assert saved["push"]["annex"] is False
    assert saved["push"]["remote"] == "origin"
    assert _git_out(remote, "rev-parse", "refs/heads/main") == saved["commit_sha"]
    found = annex_lib_search(manager, title="Auto Push Entry")
    assert found["total_works"] == 1

    # Break the remote so any attempted push would fail; replay and no-op must
    # not try to push at all.
    _git(root, "remote", "set-url", "origin", str(tmp_path / "missing.git"))

    replay = annex_lib_save(manager, metadata=metadata, request_id="auto-push-1")
    assert replay["status"] == "committed"
    assert replay["replayed"] is True
    assert replay["commit_sha"] == saved["commit_sha"]
    assert "push" not in replay

    unchanged = annex_lib_save(manager, metadata=metadata, request_id="auto-push-2")
    assert unchanged["status"] == "unchanged"
    assert unchanged["commit_sha"] is None
    assert "push" not in unchanged
    assert _git_out(root, "rev-parse", "HEAD") == saved["commit_sha"]


def test_auto_push_failure_keeps_local_commit(fixture_library, tmp_path, make_manager):
    root = _plain_library(fixture_library, tmp_path / "PlainLibrary")
    remote = _bare_remote(tmp_path / "plain-remote.git")
    _git(root, "remote", "add", "origin", str(remote))
    manager = make_manager(root, "auto-fail.sqlite3", auto_push=True)

    first = annex_lib_save(
        manager,
        metadata=_metadata("Auto First", "https://example.test/auto-first"),
        request_id="auto-first",
    )
    assert first["push"]["status"] == "pushed"

    _git(root, "remote", "set-url", "origin", str(tmp_path / "broken.git"))
    second = annex_lib_save(
        manager,
        metadata=_metadata("Auto Second", "https://example.test/auto-second"),
        request_id="auto-second",
    )
    assert second["status"] == "committed"
    assert len(second["commit_sha"]) == 40
    assert second["push"]["status"] == "failed"
    assert second["push"]["error"]
    assert _git_out(root, "rev-parse", "HEAD") == second["commit_sha"]
    assert _git_out(root, "rev-parse", "HEAD^") == first["commit_sha"]
    assert _git_out(root, "status", "--porcelain") == ""
    found = annex_lib_search(manager, title="Auto Second")
    assert found["total_works"] == 1


@requires_annex
def test_annex_sync_pushes_commit_and_content_without_committing_dirty_files(
    tmp_path, make_manager
):
    root = build_fixture(tmp_path / "AnnexLibrary")
    _configure_identity(root)
    remote = _bare_remote(tmp_path / "annex-remote.git", annex=True)
    _git(root, "remote", "add", "origin", str(remote))
    manager = make_manager(root, "annex.sqlite3")

    pdf = tmp_path / "sync-payload.pdf"
    pdf.write_bytes(b"%PDF-1.4\n% sync annex binary\n" + bytes(range(256)))
    saved = annex_lib_save(
        manager,
        metadata=_metadata("Annex Sync Entry", "https://example.test/annex-sync"),
        staged_files=[str(pdf)],
        request_id="annex-sync-1",
        local=True,
    )
    assert saved["status"] == "committed"
    attachment = f"{saved['bundle']}/assets/{pdf.name}"
    key = _git_out(root, "annex", "lookupkey", "--", attachment)
    assert key
    assert (root / attachment).is_symlink()

    dirty = root / "unrelated-dirty.txt"
    dirty.write_text("must stay untracked\n", encoding="utf-8")

    no_content = annex_lib_sync(manager, direction="push", content=False)
    assert no_content["status"] == "synced"
    assert no_content["annex"] is True
    assert no_content["content"] is False
    assert no_content["remote"] == ["origin"]
    assert _git_out(remote, "rev-parse", "refs/heads/main") == saved["commit_sha"]
    assert not any(
        path.name == key
        for path in (remote / "annex" / "objects").rglob("*")
        if path.is_file()
    )

    result = annex_lib_sync(manager, direction="push", content=True)
    assert result["status"] == "synced"
    assert result["annex"] is True
    assert result["direction"] == "push"
    assert result["content"] is True
    assert result["remote"] == ["origin"]
    assert result["head_before"] == result["head_after"] == saved["commit_sha"]
    assert result["updated"] is False
    assert _git_out(remote, "rev-parse", "refs/heads/main") == saved["commit_sha"]

    remote_uuid = _git_out(remote, "config", "--get", "annex.uuid")
    assert remote_uuid
    whereis = _git_out(root, "annex", "whereis", "--", attachment)
    assert remote_uuid in whereis
    assert any(
        path.is_file() and path.name == key
        for path in (remote / "annex" / "objects").rglob("*")
    )

    assert "?? unrelated-dirty.txt" in _git_out(root, "status", "--porcelain")
    assert (
        _git(root, "cat-file", "-e", "HEAD:unrelated-dirty.txt", check=False).returncode
        != 0
    )
    remote_files = set(
        _git_out(remote, "ls-tree", "-r", "--name-only", "refs/heads/main").splitlines()
    )
    assert "unrelated-dirty.txt" not in remote_files
    assert dirty.read_text(encoding="utf-8") == "must stay untracked\n"


def test_config_auto_push_env_parsing(fixture_library, tmp_path, monkeypatch):
    root = _plain_library(fixture_library, tmp_path / "PlainLibrary")
    index = tmp_path / "config.sqlite3"
    monkeypatch.delenv(ENV_AUTO_PUSH, raising=False)
    assert Config.from_env(library_root=root, index_path=index).auto_push is False

    for value in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv(ENV_AUTO_PUSH, value)
        assert Config.from_env(library_root=root, index_path=index).auto_push is True
    for value in ("0", "false", "no", "off", ""):
        monkeypatch.setenv(ENV_AUTO_PUSH, value)
        assert Config.from_env(library_root=root, index_path=index).auto_push is False

    monkeypatch.setenv(ENV_AUTO_PUSH, "sometimes")
    with pytest.raises(ValueError, match=ENV_AUTO_PUSH):
        Config.from_env(library_root=root, index_path=index)


def test_cli_sync_push_end_to_end(fixture_library, tmp_path, capsys):
    root = _plain_library(fixture_library, tmp_path / "PlainLibrary")
    remote = _bare_remote(tmp_path / "plain-remote.git")
    _git(root, "remote", "add", "origin", str(remote))

    manager = IndexManager(Index(tmp_path / "setup.sqlite3", root), watch=False)
    manager.start()
    try:
        saved = annex_lib_save(
            manager,
            metadata=_metadata("CLI Sync Entry", "https://example.test/cli-sync"),
            request_id="cli-sync",
        )
    finally:
        manager.stop()

    code = cli.main(
        [
            "sync",
            "--direction",
            "push",
            "--library",
            str(root),
            "--index",
            str(tmp_path / "cli-sync.sqlite3"),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["status"] == "synced"
    assert payload["direction"] == "push"
    assert payload["annex"] is False
    assert payload["remote"] == "origin"
    assert payload["head_after"] == saved["commit_sha"]
    assert _git_out(remote, "rev-parse", "refs/heads/main") == saved["commit_sha"]


def test_cli_auto_push_env_propagates(
    fixture_library, tmp_path, capsys, monkeypatch
):
    root = _plain_library(fixture_library, tmp_path / "PlainLibrary")
    remote = _bare_remote(tmp_path / "plain-remote.git")
    _git(root, "remote", "add", "origin", str(remote))
    monkeypatch.setenv(ENV_AUTO_PUSH, "1")
    code = cli.main(
        [
            "save",
            "--metadata",
            json.dumps(_metadata("CLI Auto Push", "https://example.test/cli-auto")),
            "--request-id",
            "cli-auto",
            "--library",
            str(root),
            "--index",
            str(tmp_path / "cli-auto.sqlite3"),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["status"] == "committed"
    assert payload["push"]["status"] == "pushed"
    assert _git_out(remote, "rev-parse", "refs/heads/main") == payload["commit_sha"]
